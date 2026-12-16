import csv
from dataclasses import replace
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication, QMessageBox

from hardwaretest.core import test_plan
from hardwaretest.core.nvme import NvmeDevice, NvmeHealth
from hardwaretest.core.test_runner import TestResult
from hardwaretest.tests.fio_runner import FioNvmeFullReadRunner
from hardwaretest.core.test_runner import TestParameters, TestExecutionError
from hardwaretest.ui.i18n import language_manager
from hardwaretest.ui.widgets.test_plan_panel import TestPlanPanel


_APP = QApplication.instance() or QApplication([])
DRIVE = NvmeDevice("/dev/nvme0n1", "/dev/nvme0", "Model", "SERIAL", "FW", 4096)


def executor(tmp_path, **overrides):
    config = dict(output_dir=tmp_path, cpu_enabled=False, ram_enabled=False,
                  nvme_enabled=True, nvidia_enabled=False)
    config.update(overrides)
    return test_plan.TestPlanExecutor(test_plan.TestPlanConfig(**config))


def test_repeated_plan_aggregates_and_streams_one_csv_row_per_step(tmp_path):
    plan = executor(tmp_path, rounds=50)
    call = []

    def step():
        call.append(1)
        return plan._instant_result("nvme", "failed" if len(call) == 2 else "passed",
                                    f"round-{len(call)}", [f"detail-{len(call)}"])

    plan._run_nvme = step
    result = plan.execute()
    assert result.status == "failed"
    assert result.completed_rounds == 50
    assert len(result.steps) == 1
    assert "FEHLGESCHLAGEN: 1" in result.steps[0].summary
    assert "BESTANDEN: 49" in result.steps[0].summary
    assert "detail-2" in result.steps[0].details
    assert "detail-50" in result.steps[0].details
    assert "detail-20" not in result.steps[0].details
    with result.csv_report.open() as stream:
        rows = list(csv.DictReader(stream))
    assert len(rows) == 50 and rows[-1]["round"] == "50"
    assert result.html_report.stat().st_size < 10_000


def test_first_failure_stops_all_remaining_rounds(tmp_path):
    plan = executor(tmp_path, rounds=100, stop_on_error=True)
    plan._run_nvme = lambda: plan._instant_result("nvme", "failed", "failed")
    result = plan.execute()
    assert result.status == "failed"
    assert result.completed_rounds == 1
    assert len(result.csv_report.read_text().splitlines()) == 2


def test_exception_stops_leftover_runner_before_next_round(tmp_path):
    plan = executor(tmp_path, rounds=2)
    stopped = []
    starts = []

    def step():
        starts.append(len(stopped))
        plan._active_runner = SimpleNamespace(is_running=lambda: True,
                                              stop=lambda **kw: stopped.append(kw))
        raise RuntimeError("unexpected")

    plan._run_nvme = step
    result = plan.execute()
    assert starts == [0, 1] and len(stopped) == 2
    assert result.status == "failed"


def test_failure_mid_round_is_not_a_completed_round(tmp_path):
    plan = executor(tmp_path, rounds=100, stop_on_error=True, ping_enabled=True)
    plan._run_nvme = lambda: plan._instant_result("nvme", "failed", "failed")
    result = plan.execute()
    assert result.completed_rounds == 0
    assert len(result.steps) == 1


def test_cancel_retains_partial_results_and_reports(tmp_path):
    plan = executor(tmp_path, rounds=100)

    def step():
        plan.cancel()
        return plan._instant_result("nvme", "cancelled", "cancelled")

    plan._run_nvme = step
    result = plan.execute()
    assert result.status == "cancelled" and result.completed_rounds == 0
    assert result.text_report.exists() and result.csv_report.exists()


@pytest.mark.parametrize("rounds", [0, -1, 10001])
def test_invalid_rounds_are_rejected(tmp_path, rounds):
    with pytest.raises(ValueError):
        executor(tmp_path, rounds=rounds).execute()


def test_full_read_step_order_and_explicit_drive_selection(tmp_path):
    plan = executor(tmp_path, nvme_read_enabled=True, ping_enabled=True)
    assert plan.selected_step_keys() == ["nvme", "nvme_read", "ping"]
    assert plan._run_nvme_read().status in ("failed", "skipped")


@pytest.mark.parametrize("change", [None, {"serial": "OTHER"}, {"size_bytes": 8192}, {"model": "OTHER"}])
def test_selected_identity_cannot_be_replaced(tmp_path, change):
    plan = executor(tmp_path, nvme_devices=(DRIVE,))
    detected = [] if change is None else [replace(DRIVE, **change)]
    with pytest.raises(RuntimeError):
        plan._validated_nvme_devices(detected)


def test_selected_health_only_checks_selected_controller(tmp_path, monkeypatch):
    plan = executor(tmp_path, nvme_devices=(DRIVE,))
    other = replace(DRIVE, namespace_path="/dev/nvme1n1", controller_path="/dev/nvme1", serial="OTHER")
    monkeypatch.setattr(test_plan.shutil, "which", lambda _: "/bin/fake")
    monkeypatch.setattr(test_plan, "list_nvme_devices", lambda: [DRIVE, other])
    reads = []
    monkeypatch.setattr(test_plan, "read_nvme_smart",
                        lambda controller, *_: reads.append(controller) or NvmeHealth(controller, critical_warning=0, media_errors=0))
    assert plan._run_nvme().status == "passed"
    assert reads == ["/dev/nvme0"]


@pytest.mark.parametrize("after,expected", [(0, "passed"), (1, "failed"), (None, "failed")])
def test_full_read_compares_smart_and_records_identity(tmp_path, monkeypatch, after, expected):
    plan = executor(tmp_path, nvme_devices=(DRIVE,), nvme_read_enabled=True, language="en")
    monkeypatch.setattr(test_plan.shutil, "which", lambda _: "/bin/fake")
    monkeypatch.setattr(test_plan, "list_nvme_devices", lambda: [DRIVE])
    samples = iter([NvmeHealth("/dev/nvme0", critical_warning=0, media_errors=0), NvmeHealth("/dev/nvme0", critical_warning=0, media_errors=after)])
    monkeypatch.setattr(test_plan, "read_nvme_smart", lambda *args: next(samples))
    commands = []
    monkeypatch.setattr(test_plan, "FioNvmeFullReadRunner", lambda *args, **kw: commands.append((args, kw)))
    plan._run_process_step = lambda *a, **kw: plan._instant_result("nvme_read", "passed", "passed")
    result = plan._run_nvme_read()
    assert result.status == expected
    assert any("SERIAL" in line and "FW" in line for line in result.details)
    assert any("media_errors: 0 ->" in line for line in result.details)
    assert commands[0][0][0].duration_seconds == 0
    assert commands[0][0][1] == ["/dev/nvme0n1"]


def test_cancelled_read_is_never_reported_as_passed(tmp_path, monkeypatch):
    plan = executor(tmp_path, nvme_devices=(DRIVE,), nvme_read_enabled=True)
    monkeypatch.setattr(test_plan.shutil, "which", lambda _: "/bin/fake")
    monkeypatch.setattr(test_plan, "list_nvme_devices", lambda: [DRIVE])
    reads = []
    monkeypatch.setattr(test_plan, "read_nvme_smart", lambda *a: reads.append(1) or NvmeHealth("/dev/nvme0", critical_warning=0, media_errors=0))
    monkeypatch.setattr(test_plan, "FioNvmeFullReadRunner", lambda *a, **kw: None)
    plan._run_process_step = lambda *a, **kw: plan._instant_result("nvme_read", "cancelled", "cancelled")
    result = plan._run_nvme_read()
    assert result.status == "cancelled" and len(reads) == 1


def test_full_read_rejects_job_injection_and_enforces_readonly():
    with pytest.raises(TestExecutionError):
        FioNvmeFullReadRunner(TestParameters(0), "/dev/nvme0n1\nrw=write", ioengine="libaio")
    runner = FioNvmeFullReadRunner(TestParameters(0), DRIVE.namespace_path, ioengine="libaio", total_bytes=1048576)
    try:
        assert "--readonly" in runner.build_command()
        assert "allow_file_create=0" in runner._job_lines()
        assert runner.output_lines.maxlen == 80
        for index in range(1000):
            runner._check_line_for_errors(f"I/O error {index}")
        assert len(runner._collected_errors) == 200
        assert runner._collected_errors[0] == "I/O error 0"
        assert runner._collected_errors[-1] == "I/O error 999"
    finally:
        runner._cleanup_job_file()


def test_process_step_builds_job_only_once_and_emits_progress(tmp_path):
    plan = executor(tmp_path)
    updates = []
    plan._step_progress = updates.append
    running = iter([True, False])
    runner = SimpleNamespace(start=lambda: None, is_running=lambda: next(running), progress=lambda: 0.7,
                             get_result=lambda: TestResult(True, [], 1, 0), output_lines=[])
    result = plan._run_process_step("nvme_read", runner)
    assert result.status == "passed" and updates == [70, 100]


def test_plan_panel_selection_config_and_cancel_confirmation(monkeypatch):
    panel = TestPlanPanel()
    panel._scanned_drives([DRIVE])
    assert panel._selected_drives() == ()
    panel._select_all_drives()
    panel.rounds.setValue(3)
    panel.nvme_read_check.setChecked(True)
    assert panel._config().nvme_devices == (DRIVE,)
    assert panel._config().rounds == 3
    monkeypatch.setattr(QMessageBox, "question", lambda *a, **kw: QMessageBox.StandardButton.Cancel)
    panel._start()
    assert panel._worker is None
    monkeypatch.setattr(language_manager, "_language", "en")
    language_manager.retranslate_widget_tree(panel)
    panel._retranslate_runtime()
    assert panel.nvme_read_check.text() == "Full NVMe read test (optional)"
    assert panel.step_progress.format() == "Current test step: %p%"
    assert panel.log_view.document().maximumBlockCount() == 1000
    panel.deleteLater()


def test_vulkan_step_skips_or_runs_all_gpus(tmp_path, monkeypatch):
    plan = executor(tmp_path, nvme_enabled=False, vulkan_enabled=True, vulkan_seconds=120)
    assert plan.selected_step_keys() == ["vulkan"]
    monkeypatch.setattr(test_plan, "vulkan_loader_available", lambda: False)
    assert plan._run_vulkan().status == "skipped"
    monkeypatch.setattr(test_plan, "vulkan_loader_available", lambda: True)
    monkeypatch.setattr(test_plan, "list_vulkan_gpus", lambda: [])
    assert "Keine Vulkan-GPU" in plan._run_vulkan().summary
    monkeypatch.setattr(test_plan, "list_vulkan_gpus",
                        lambda: [{"index": 0, "name": "Arc"}, {"index": 1, "name": "RX"}])
    seen = {}

    def fake_step(key, runner, summary_extra=""):
        seen.update(key=key, gpus=runner.gpu_indices, seconds=runner.params.duration_seconds, extra=summary_extra)
        return plan._instant_result(key, "passed", "ok")

    plan._run_process_step = fake_step
    assert plan._run_vulkan().name == "GPU-Lasttest (Vulkan)"
    assert seen == {"key": "vulkan", "gpus": [0, 1], "seconds": 120, "extra": "GPU 0: Arc, GPU 1: RX"}


def test_plan_panel_hides_dcgm_without_dcgmi_and_offers_vulkan(monkeypatch):
    from hardwaretest.ui.widgets import test_plan_panel

    monkeypatch.setattr(test_plan_panel, "dcgmi_available", lambda: False)
    monkeypatch.setattr(test_plan_panel, "vulkan_loader_available", lambda: True)
    panel = TestPlanPanel()
    panel.show()
    assert not panel.dcgm_check.isVisible() and not panel.dcgm_level.isVisible()
    panel.vulkan_check.setChecked(True)
    panel.vulkan_duration.setValue(90)
    config = panel._config()
    assert config.vulkan_enabled and config.vulkan_seconds == 90
    panel.deleteLater()


def _fake_run(calls, returncode=0):
    def run(command, **_kwargs):
        calls.append(list(command))
        return SimpleNamespace(returncode=returncode, stdout="", stderr="boom" if returncode else "")
    return run


def test_ram_fill_step_disables_swap_and_restores_it_at_the_end(tmp_path, monkeypatch):
    plan = executor(tmp_path, nvme_enabled=False, ram_fill_enabled=True, ram_fill_seconds=30)
    assert plan.selected_step_keys() == ["ram_fill"]
    calls = []
    states = iter([True, False])
    monkeypatch.setattr(test_plan, "read_system_info", lambda: SimpleNamespace(
        swap_enabled=next(states, False), swap_used_bytes=0,
        available_memory_bytes=8 * 1024 ** 3, logical_cpu_cores=4))
    snapshots = iter([{"/dev/sda2": -2}, {}, {"/dev/sda2": -2}])
    monkeypatch.setattr(test_plan, "_swap_state", lambda: next(snapshots))
    monkeypatch.setattr(plan, "_privileged_run", lambda: _fake_run(calls))
    monkeypatch.setattr(plan, "_authorize_root", lambda: None)
    monkeypatch.setattr(plan, "_collect_system_info", lambda: [])
    monkeypatch.setattr(plan, "_proliant_snapshot", lambda: None)
    captured = {}

    def run_step(key, runner, summary_extra=""):
        captured["runner"] = runner
        return plan._instant_result(key, "passed", "BESTANDEN | " + summary_extra)

    monkeypatch.setattr(plan, "_run_process_step", run_step)
    result = plan.execute()
    assert result.status == "passed"
    assert calls == [["swapoff", "-a"], ["swapon", "/dev/sda2"]]
    assert captured["runner"].reserve_mb == 2048
    assert captured["runner"].params.duration_seconds == 30
    assert result.steps[0].name.startswith("RAM-Fülltest")
    assert "Swap: aus" in result.steps[0].summary
    assert any("swapoff -a" in line for line in result.steps[0].details)
    assert plan._disabled_swaps == []


def test_ram_fill_step_is_skipped_when_swapoff_would_freeze_the_system(tmp_path, monkeypatch):
    plan = executor(tmp_path, nvme_enabled=False, ram_fill_enabled=True)
    monkeypatch.setattr(test_plan, "read_system_info", lambda: SimpleNamespace(
        swap_enabled=True, swap_used_bytes=16 * 1024 ** 3,
        available_memory_bytes=1024 ** 3, logical_cpu_cores=4))
    calls = []
    monkeypatch.setattr(plan, "_privileged_run", lambda: _fake_run(calls))
    result = plan._run_ram_fill()
    assert result.status == "skipped"
    assert calls == []
    plan._restore_swap()
    assert calls == []


def test_ram_fill_needs_root_only_while_swap_is_active():
    # conftest ersetzt _needs_root durch einen Stub; die Root-Regel steht im Quelltext.
    import inspect
    source = inspect.getsource(test_plan)
    assert '"ram_fill" in keys and read_system_info().swap_enabled' in source


def test_dcgm_cancellation_during_preflight_is_reported_as_cancelled(tmp_path, monkeypatch):
    from hardwaretest.core import dcgm_health
    from hardwaretest.core.test_runner import BaseTestRunner, TestParameters
    from hardwaretest.tests.nvidia_runner import DcgmDiagnosticRunner

    plan = executor(tmp_path, nvme_enabled=False)
    runner = DcgmDiagnosticRunner(TestParameters(0), [0], 1, cancel_check=plan._cancel.is_set)
    started = []

    def check(*args):
        plan.cancel()
        return ["GPU-12345678-1234-1234-1234-123456789abc"], []

    monkeypatch.setattr(dcgm_health, "check", check)
    monkeypatch.setattr(BaseTestRunner, "start", lambda self: started.append(True))
    result = plan._run_process_step("dcgm", runner)
    assert result.status == "cancelled"
    assert not started


def test_partial_swapoff_timeout_restores_only_missing_devices(tmp_path, monkeypatch):
    plan = executor(tmp_path, nvme_enabled=False, ram_fill_enabled=True)
    monkeypatch.setattr(test_plan, "read_system_info", lambda: SimpleNamespace(
        swap_enabled=True, swap_used_bytes=0, available_memory_bytes=8 * 1024**3))
    original = {"/swap.img": 17, "/dev/zram0": 100}
    snapshots = iter([original, {"/dev/zram0": 100}, original])
    monkeypatch.setattr(test_plan, "_swap_state", lambda: next(snapshots))
    calls = []

    def run(command, **_kwargs):
        calls.append(command)
        if command[0] == "swapoff":
            raise TimeoutError("partial")
        return SimpleNamespace(returncode=0)

    monkeypatch.setattr(plan, "_privileged_run", lambda: run)
    result = plan._run_ram_fill()
    assert result.status == "failed"
    assert calls == [["swapoff", "-a"], ["swapon", "-p", "17", "/swap.img"]]
