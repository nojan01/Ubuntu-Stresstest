"""Regression tests for swap activation verification and xterm hold behavior."""

import subprocess

import pytest

from hardwaretest.core import system_info
from hardwaretest.ui import utils


def test_enable_swap_rejects_success_without_active_swap(monkeypatch):
    monkeypatch.setattr(system_info, "_LAST_DISABLED_SWAPS", [])
    monkeypatch.setattr(system_info, "_build_swapon_cmd", lambda password=None: (["swapon", "-a"], None))
    monkeypatch.setattr(
        system_info.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, stdout="", stderr=""),
    )
    monkeypatch.setattr(system_info, "_active_swap_devices", lambda: [])

    with pytest.raises(RuntimeError, match="kein Swap aktiv"):
        system_info.enable_swap()


def test_enable_swap_accepts_active_swap_after_success(monkeypatch):
    monkeypatch.setattr(system_info, "_LAST_DISABLED_SWAPS", [])
    monkeypatch.setattr(system_info, "_build_swapon_cmd", lambda password=None: (["swapon", "-a"], None))
    monkeypatch.setattr(
        system_info.subprocess,
        "run",
        lambda *args, **kwargs: subprocess.CompletedProcess(args[0], 0, stdout="", stderr=""),
    )
    monkeypatch.setattr(system_info, "_active_swap_devices", lambda: ["/swap.img"])

    system_info.enable_swap()


def test_xterm_hold_wraps_command_in_shell(monkeypatch):
    started = []
    monkeypatch.setattr(
        utils.shutil,
        "which",
        lambda binary: "/usr/bin/xterm" if binary == "xterm" else None,
    )
    monkeypatch.setattr(
        utils,
        "_start_detached_clean",
        lambda executable, args: started.append((executable, list(args))) or True,
    )

    assert utils.launch_command_in_terminal(["long-running-test"], hold=True)
    assert started == [
        (
            "/usr/bin/xterm",
            [
                "-e",
                "bash",
                "-lc",
                "long-running-test; echo '--- Vorgang beendet, Fenster mit Enter schliessen ---'; read",
            ],
        )
    ]


def test_system_monitor_prefers_tmfmc_and_falls_back_to_btop(monkeypatch):
    available = {"tmfmc": "/usr/bin/tmfmc", "btop": "/usr/bin/btop"}
    calls = []
    monkeypatch.setattr(utils.shutil, "which", lambda binary: available.get(binary))
    monkeypatch.setattr(
        utils,
        "launch_command_in_terminal",
        lambda command, geometry=None: calls.append((command, geometry)) or command[0].endswith("btop"),
    )

    assert utils.system_monitor_button_text() == "TMFMC starten"
    assert utils.launch_system_monitor_in_terminal(geometry=(110, 44)) == "btop"
    assert calls == [
        (["/usr/bin/tmfmc"], (110, 44)),
        (["/usr/bin/btop"], (110, 44)),
    ]
