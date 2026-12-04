import subprocess

import pytest

from hardwaretest.core import dcgm_health
from hardwaretest.core.test_runner import BaseTestRunner, TestExecutionError, TestParameters
from hardwaretest.tests.nvidia_runner import DcgmDiagnosticRunner

UUID = "GPU-12345678-1234-1234-1234-123456789abc"
XML = f"<nvidia_smi_log><gpu><uuid>{UUID}</uuid><processes/><clocks/></gpu></nvidia_smi_log>"


def fake_run(fail=None, discovery=UUID):
    calls = []

    def run(command, **kwargs):
        calls.append(command)
        if command[0] == fail:
            return subprocess.CompletedProcess(command, 1, "", "connection failed")
        if command[0] == "dcgmi":
            output = discovery
        elif "-x" in command:
            output = XML
        else:
            output = f"0, {UUID}\n"
        return subprocess.CompletedProcess(command, 0, output, "")

    return calls, run


def test_health_checks_selected_gpu_and_reports_state(monkeypatch):
    calls, run = fake_run()
    monkeypatch.setattr(subprocess, "run", run)
    selected, details = dcgm_health.check([0])
    assert selected == [UUID]
    assert any("processes" in line for line in details)
    assert any(cmd[:2] == ["dcgmi", "discovery"] for cmd in calls)
    assert any("-x" in cmd for cmd in calls)


@pytest.mark.parametrize("fail", ["dcgmi", "nvidia-smi"])
def test_health_failure_blocks_diagnosis_but_still_checks_other_interface(monkeypatch, fail):
    calls, run = fake_run(fail=fail)
    monkeypatch.setattr(subprocess, "run", run)
    started = []
    monkeypatch.setattr(BaseTestRunner, "start", lambda self: started.append(True))
    runner = DcgmDiagnosticRunner(TestParameters(0), [0], 1, expected_uuids=[UUID])
    with pytest.raises(TestExecutionError, match="nicht gestartet"):
        runner.start()
    assert not started
    assert {cmd[0] for cmd in calls} == {"dcgmi", "nvidia-smi"}


def test_discovery_missing_gpu_and_changed_selection_block(monkeypatch):
    _, run = fake_run(discovery="")
    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(TestExecutionError, match="fehlen in DCGM"):
        dcgm_health.check([0])
    _, run = fake_run()
    monkeypatch.setattr(subprocess, "run", run)
    runner = DcgmDiagnosticRunner(TestParameters(0), [0], 1, expected_uuids=["GPU-other"])
    with pytest.raises(TestExecutionError, match="geändert"):
        runner.start()


def test_stop_runs_followup_check_without_claiming_cancellation(monkeypatch):
    calls, run = fake_run()
    monkeypatch.setattr(subprocess, "run", run)
    monkeypatch.setattr(BaseTestRunner, "stop", lambda self, aborted=False: None)
    runner = DcgmDiagnosticRunner(TestParameters(0), [0], 1)
    runner.gpu_uuids = [UUID]
    runner.stop(aborted=True)
    assert {cmd[0] for cmd in calls} == {"dcgmi", "nvidia-smi"}
    assert any("bestätigt nicht" in line for line in runner.post_check_lines)


def test_timeout_is_reported_and_other_interface_is_checked(monkeypatch):
    calls = []

    def run(command, **kwargs):
        calls.append(command[0])
        if command[0] == "dcgmi":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        if "-x" in command:
            return subprocess.CompletedProcess(command, 0, XML, "")
        return subprocess.CompletedProcess(command, 0, f"0, {UUID}\n", "")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(TestExecutionError, match="timed out") as exc:
        dcgm_health.check([0])
    assert "processes" in str(exc.value)
    assert "dcgmi" in calls and "nvidia-smi" in calls


def test_nvidia_timeout_reports_failure_after_discovery(monkeypatch):
    calls = []

    def run(command, **kwargs):
        calls.append(command[0])
        if command[0] == "nvidia-smi":
            raise subprocess.TimeoutExpired(command, kwargs["timeout"])
        return subprocess.CompletedProcess(command, 0, UUID, "")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(TestExecutionError, match="timed out") as exc:
        dcgm_health.check([0], "en")
    assert "DCGM discovery responded" in str(exc.value)
    assert calls == ["dcgmi", "nvidia-smi"]


@pytest.mark.parametrize("output", ["", "invalid", f"0, {UUID}\n1, {UUID}\n"])
def test_invalid_nvidia_inventory_is_rejected(monkeypatch, output):
    def run(command, **kwargs):
        value = UUID if command[0] == "dcgmi" else output
        return subprocess.CompletedProcess(command, 0, value, "")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(TestExecutionError):
        dcgm_health.check([0])


@pytest.mark.parametrize("output", [
    "<bad", "<nvidia_smi_log/>",
    f"<nvidia_smi_log><gpu><uuid>{UUID}</uuid></gpu><gpu><uuid>{UUID}</uuid></gpu></nvidia_smi_log>",
])
def test_invalid_or_missing_nvidia_xml_is_rejected(monkeypatch, output):
    def run(command, **kwargs):
        value = UUID if command[0] == "dcgmi" else output if "-x" in command else f"0, {UUID}\n"
        return subprocess.CompletedProcess(command, 0, value, "")

    monkeypatch.setattr(subprocess, "run", run)
    with pytest.raises(TestExecutionError):
        dcgm_health.check([0])


def test_cancel_during_preflight_prevents_diagnostic_start(monkeypatch):
    started = []
    runner = DcgmDiagnosticRunner(TestParameters(0), [0], 1)

    def check(indices, language):
        runner.cancel_start()
        return [UUID], []

    monkeypatch.setattr(dcgm_health, "check", check)
    monkeypatch.setattr(BaseTestRunner, "start", lambda self: started.append(True))
    with pytest.raises(TestExecutionError, match="abgebrochen"):
        runner.start()
    assert not started


def test_empty_expected_selection_does_not_disable_identity_check(monkeypatch):
    monkeypatch.setattr(dcgm_health, "check", lambda *args: ([UUID], []))
    runner = DcgmDiagnosticRunner(TestParameters(0), [0], 1, expected_uuids=[])
    with pytest.raises(TestExecutionError, match="geändert"):
        runner.start()


def test_stop_followup_failure_is_visible(monkeypatch):
    monkeypatch.setattr(BaseTestRunner, "stop", lambda self, aborted=False: None)
    monkeypatch.setattr(dcgm_health, "check", lambda *args: (_ for _ in ()).throw(TestExecutionError("offline")))
    runner = DcgmDiagnosticRunner(TestParameters(0), [0], 1, language="en")
    runner.gpu_uuids = [UUID]
    runner.stop(aborted=True)
    assert any("Follow-up check failed: offline" in line for line in runner.post_check_lines)
    assert any("does not confirm" in line for line in runner.post_check_lines)
