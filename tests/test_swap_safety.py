"""Reproduce the swapoff/stress-ng race without changing host swap or allocating memory."""
from types import SimpleNamespace
import subprocess
import sys
import threading
import time

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from hardwaretest.core import system_info as system
from hardwaretest.core.test_runner import BaseTestRunner, TestExecutionError, TestParameters
from hardwaretest.tests import memory_fill_guard as gate
from hardwaretest.tests.memory_fill_policy import stress_memory_limit_mb
from hardwaretest.tests.stress_ng import StressNgRunner
from hardwaretest.ui.widgets import memory_fill_panel, test_panel

_APP = QApplication.instance() or QApplication([])
MIB = 1 << 20


@pytest.fixture
def info(monkeypatch, tmp_path):
    snapshot = system.SystemInfo(32 << 30, 20 << 30, True, 16, 8, 1664 * MIB, 2 << 30)
    monkeypatch.setattr(gate, "lock_path", lambda: tmp_path / "ram.lock")
    monkeypatch.setattr(system, "read_system_info", lambda: snapshot)
    monkeypatch.setattr(system, "_build_swapoff_cmd", lambda **kw: pytest.fail("No real swap changes"))
    monkeypatch.setattr(BaseTestRunner, "_start_process", lambda self: pytest.fail("No real workload"))
    return snapshot


@pytest.mark.parametrize("panel_class", [test_panel.TestPanel, memory_fill_panel.MemoryFillPanel])
def test_manual_swap_excludes_local_and_other_tests_until_failure(info, panel_class, monkeypatch):
    entered = threading.Event()
    release = threading.Event()
    messages = []

    def paused(_password):
        entered.set()
        assert release.wait(5)
        raise RuntimeError(system.swapoff_error(-9))

    monkeypatch.setattr(system, "_disable_swap_locked", paused)
    monkeypatch.setattr(QMessageBox, "warning", lambda *args: messages.append(args[-1]))
    panel = panel_class(system_info_provider=lambda: info)
    try:
        panel._disable_swap()
        assert entered.wait(3)
        assert not panel.start_btn.isEnabled()
        panel.start_test()
        assert panel.runner is None
        with pytest.raises(TestExecutionError, match="exklusiven Zugriff"):
            StressNgRunner(TestParameters(1, memory_bytes=64 * MIB), mode="ram").start()
        child = """from hardwaretest.tests import memory_fill_guard as gate
from pathlib import Path
import sys
gate.lock_path = lambda: Path(sys.argv[1])
try:
    gate.acquire_gate(exclusive=False)
except gate.RamFillBusy:
    sys.exit(0)
sys.exit(1)
"""
        subprocess.run([sys.executable, "-c", child, str(gate.lock_path())], check=True, timeout=3)
    finally:
        release.set()
        assert panel._swap_worker.wait(5000)
        for _ in range(50):
            _APP.processEvents()
            if panel._swap_worker is None:
                break
            time.sleep(.01)
        panel.close()
    assert panel.start_btn.isEnabled()
    assert panel._swap_worker is None
    assert messages and "SIGKILL" in messages[0] and "sudo swapoff" not in messages[0]
    assert not gate.ram_fill_active()


@pytest.mark.parametrize("mode", ["ram", "combined", "cpu", "ram_bandwidth"])
def test_swap_refused_while_a_runner_holds_the_gate(info, mode, monkeypatch):
    monkeypatch.setattr(BaseTestRunner, "_start_process", lambda self: None)
    monkeypatch.setattr(system.psutil, "virtual_memory", lambda: SimpleNamespace(available=20 << 30))
    runner = StressNgRunner(TestParameters(1, memory_bytes=64 * MIB), mode=mode)
    runner.start()
    try:
        with pytest.raises(gate.RamFillBusy):
            system.disable_swap()
    finally:
        runner._release_gate()
    assert not gate.ram_fill_active()


def test_fill_reservation_survives_automatic_swapoff(info, monkeypatch):
    monkeypatch.setattr(system, "_disable_swap_locked", lambda password: None)
    with gate.ram_fill_lock() as reserved:
        system.disable_swap(reserved_gate=reserved)
        assert gate.ram_fill_active()
    assert not gate.ram_fill_active()


def test_recheck_memory_and_release_lock_on_refusal(info, monkeypatch):
    info.available_memory_bytes = 3 << 30
    with pytest.raises(RuntimeError, match="Zu wenig RAM"):
        system.disable_swap()
    assert not gate.ram_fill_active()
    monkeypatch.setattr(system.psutil, "virtual_memory", lambda: SimpleNamespace(available=3 << 30))
    with pytest.raises(TestExecutionError, match="Systemreserve"):
        StressNgRunner(TestParameters(1, memory_bytes=2 << 30), mode="combined").start()
    assert not gate.ram_fill_active()


def test_full_swap_is_still_active(monkeypatch):
    monkeypatch.setattr(system.psutil, "swap_memory", lambda: SimpleNamespace(total=MIB, used=MIB, percent=100))
    assert system.read_system_info().swap_enabled


def test_stress_panel_keeps_system_headroom(info):
    panel = test_panel.TestPanel(system_info_provider=lambda: info)
    try:
        assert panel.memory_mb.value() == 14 * 1024
        assert panel.memory_mb.maximum() == 16 * 1024
        assert stress_memory_limit_mb(3072) == 1024
        assert stress_memory_limit_mb(1536) == 0
    finally:
        panel.close()


def test_swapoff_killed_does_not_start_fill_or_offer_unsafe_retry(info, monkeypatch):
    def killed(_password):
        raise RuntimeError(system.swapoff_error(-9))

    monkeypatch.setattr(system, "_disable_swap_locked", killed)
    monkeypatch.setattr(QMessageBox, "question", lambda *args: pytest.fail("Unsafe retry"))
    panel = memory_fill_panel.MemoryFillPanel(system_info_provider=lambda: info)
    try:
        panel.start_test()
        assert panel._swap_worker.wait(5000)
        _APP.processEvents()
        assert panel.runner is None
        assert not panel._start_after_swap
        assert panel.start_btn.isEnabled()
        assert not gate.ram_fill_active()
        assert "SIGKILL" in panel.log_view.toPlainText()
    finally:
        panel.close()


def test_swapoff_success_requires_empty_swap_list(info, monkeypatch):
    monkeypatch.setattr(system, "_build_swapoff_cmd", lambda **kw: (["simulated"], None))
    monkeypatch.setattr(system, "_active_swap_devices", lambda: ["/simulated"])
    monkeypatch.setattr(system, "_LAST_DISABLED_SWAPS", [])
    monkeypatch.setattr(system.subprocess, "run", lambda *a, **kw: SimpleNamespace(returncode=0))
    with pytest.raises(RuntimeError, match="weiterhin aktiv"):
        system.disable_swap()
    assert not gate.ram_fill_active()
