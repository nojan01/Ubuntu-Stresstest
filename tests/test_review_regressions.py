"""Small, isolated fixtures for the 0.3.25 review. Never write to real devices."""
from concurrent.futures import ThreadPoolExecutor
from dataclasses import replace
from datetime import datetime
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
from types import SimpleNamespace

import pytest
import yaml

from hardwaretest.core import privilege, test_plan
from hardwaretest.core.paths import system_tool_env
from hardwaretest.core.report import Report, write_report
from hardwaretest.core.test_runner import BaseTestRunner, TestParameters
from hardwaretest.tests import disk_write, memory_fill_guard
from hardwaretest.tests.fio_file import checked_bytes
from hardwaretest.tests.fio_runner import FioNvmeFullReadRunner, FioNvmeReadBenchmarkRunner, FioRunner
from hardwaretest.tests.opendcdiag import parse_report
from hardwaretest.tests.stress_ng import StressNgRunner


@pytest.mark.parametrize("workers", [1, 4, 8])
@pytest.mark.parametrize("mode", ["ram", "combined"])
def test_ram_budget_is_total(workers, mode):
    params = TestParameters(1, memory_bytes=64 * 1024**2)
    args = StressNgRunner(params, mode=mode, vm_workers=workers).build_command()
    assert args[args.index("--vm-bytes") + 1] == str(params.memory_bytes)
    assert "--vm-hang" not in args


def test_monitoring_is_not_a_completed_test():
    results = [SimpleNamespace(key=k, status="passed") for k in ("proliant", "monitoring")]
    results.append(SimpleNamespace(key="cpu", status="skipped"))
    assert test_plan._overall_status(results, False) == "skipped"
    results[-1].status = "failed"
    assert test_plan._overall_status(results, False) == "failed"


def test_runner_finishes_after_bad_output_and_restarts():
    class Script(BaseTestRunner):
        def build_command(self):
            return [sys.executable, "-c", r"import os; os.write(1,b'\xff\n')"]

    log = []
    runner = Script(TestParameters(600), log_fn=log.append)
    runner.check_ras = False
    runner.start()
    assert runner.wait_finished(5)
    assert any("\ufffd" in line for line in log)
    assert not runner.get_result().passed

    def fail(_line):
        raise ValueError("parser")

    runner._check_line_for_errors = fail
    runner.start()
    assert runner.wait_finished(5)
    assert not runner.is_running()
    assert not runner.get_result().passed
    assert "parser" in str(runner.get_result().errors)


def test_gate_blocks_both_start_orders(tmp_path, monkeypatch):
    guard = memory_fill_guard
    monkeypatch.setattr(guard, "lock_path", lambda: tmp_path / "lock")
    shared = guard.acquire_gate(exclusive=False)
    try:
        with pytest.raises(guard.RamFillBusy):
            guard.acquire_gate(exclusive=True)
    finally:
        os.close(shared)
    with guard.ram_fill_lock() as reserved, guard.ram_fill_lock(reserved), pytest.raises(guard.RamFillBusy):
        guard.acquire_gate(exclusive=False)
    assert not guard.ram_fill_active()


def test_askpass_does_not_export_on_error(monkeypatch, tmp_path):
    monkeypatch.setenv("XDG_RUNTIME_DIR", str(tmp_path))
    monkeypatch.setenv("SUDO_ASKPASS", "original")
    tmp_path.chmod(0o755)
    with pytest.raises(PermissionError):
        privilege.ensure_askpass_env()
    tmp_path.chmod(0o700)
    path = privilege.askpass_path()
    path.write_text("changed")
    with pytest.raises(PermissionError):
        privilege.ensure_askpass_env()
    assert os.environ["SUDO_ASKPASS"] == "original"


def test_report_names_are_exclusive(tmp_path):
    report = Report("cpu", "test", finished=datetime(2026, 1, 1))
    with ThreadPoolExecutor(4) as pool:
        paths = list(pool.map(lambda _: write_report(report, tmp_path), range(8)))
    assert len(set(paths)) == 8
    assert all(p.read_text() == paths[0].read_text() for p in paths)


def test_file_verification_rejects_missing_reads():
    job = {"error": 0, "write": {"io_bytes": 4096}, "read": {"io_bytes": 0}}
    with pytest.raises(ValueError):
        checked_bytes({"jobs": [job]}, 1, 4096, "write")


@pytest.mark.parametrize("original", [None, "/opt/system/lib"])
def test_system_tool_uses_host_libraries(monkeypatch, original):
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/bundle/_internal")
    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    if original:
        monkeypatch.setenv("LD_LIBRARY_PATH_ORIG", original)
    env = system_tool_env()
    assert env.get("LD_LIBRARY_PATH") == original
    assert "LD_LIBRARY_PATH_ORIG" not in env
    assert os.environ["LD_LIBRARY_PATH"] == "/bundle/_internal"


@pytest.mark.skipif(not shutil.which("fio"), reason="fio not installed")
def test_private_fio_directory(tmp_path):
    target = tmp_path / "test:dir"
    target.mkdir()
    existing = target / "hardwaretest.0.0"
    existing.write_text("keep")
    runner = FioRunner(TestParameters(1), str(target), "write", "4k", 2, 1, 2,
                       ioengine="psync", direct=False)
    runner.check_ras = False
    runner.start()
    assert runner.wait_finished(20)
    assert runner.get_result().passed and runner._verified
    assert list(target.iterdir()) == [existing] and existing.read_text() == "keep"


def test_full_read_requires_tail_and_real_metrics():
    runner = FioNvmeFullReadRunner(TestParameters(0), "/dev/nvme0n1", total_bytes=1052672, ioengine="libaio")
    lines = runner._job_lines()
    assert "offset=1048576" in lines and "size=4096" in lines
    runner.measured = {"nvme_full_read_1_nvme0n1": 1048576}
    runner._build_result()
    assert not runner.get_result().passed
    benchmark = FioNvmeReadBenchmarkRunner(TestParameters(1), "/dev/nvme0n1", ioengine="libaio")
    benchmark.output_lines = ['{"jobs":[]}']
    benchmark._build_result()
    assert not benchmark.get_result().passed


@pytest.mark.parametrize("tests", [[], [{"result": "skip"}], [{"result": "unknown"}]])
def test_opendcdiag_requires_executed_checks(tests):
    assert parse_report({"exit": "pass", "tests": tests}).failures


def test_inventory_one_scan_and_identity(tmp_path, monkeypatch):
    rows = []
    for i in range(24):
        name = "sd" + chr(ord("a") + i)
        (tmp_path / name).mkdir()
        (tmp_path / name / "diskseq").write_text(str(i + 1))
        rows.append({"name": name, "model": "Test", "size": 4096, "type": "disk",
                     "serial": name, "wwn": None, "maj:min": f"8:{i}", "ro": i == 0,
                     "rm": True, "mountpoints": [None], "fstype": None})
    rows[1]["children"] = [{"type": "part", "fstype": "ext4", "mountpoints": ["/"]}]
    calls = []

    def lsblk(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(stdout=json.dumps({"blockdevices": rows}))

    monkeypatch.setattr(disk_write.subprocess, "run", lsblk)
    devices = disk_write.scan_devices(tmp_path)
    assert len(calls) == 1 and len(devices) == 24 and all(d.removable for d in devices)
    assert devices[0].read_only and devices[1].busy
    d = devices[-1]
    disk_write.validate_targets([d], devices)
    for change in (dict(serial=""), dict(diskseq=0), dict(size_bytes=8192), dict(model="X"), dict(busy=True)):
        with pytest.raises(ValueError):
            disk_write.validate_targets([d], [replace(d, **change)])
    monkeypatch.setattr(disk_write, "scan_devices", lambda: [replace(d, diskseq=99)])
    monkeypatch.setattr(disk_write, "_open_target", lambda *_: pytest.fail("opened a changed disk"))
    with pytest.raises(ValueError):
        disk_write.run([d], 1048576, 1, 1, lambda: False)


def test_descriptor_verification_detects_corruption(tmp_path):
    with (tmp_path / "only-temp-data").open("w+b", buffering=0) as f:
        pattern = bytes(4096)
        disk_write._transfer(f.fileno(), 0, len(pattern), pattern, False)
        disk_write._transfer(f.fileno(), 0, len(pattern), pattern, True)
        os.pwrite(f.fileno(), b"X", 9)
        with pytest.raises(OSError):
            disk_write._transfer(f.fileno(), 0, len(pattern), pattern, True)


def test_installer_template_and_release_boundaries():
    config = yaml.safe_load(Path("autoinstall/user-data").read_text())["autoinstall"]
    assert config["identity"]["password"] == "!" and not config["ssh"]["allow-pw"]
    for command in config["late-commands"]:
        subprocess.run(["bash", "-n"], input=command, text=True, check=True)
        inner = command.split("bash -euc '", 1)[1].rsplit("'", 1)[0]
        subprocess.run(["bash", "-n"], input=inner, text=True, check=True)
    for kind in ("deb", "rpm"):
        script = Path(f"scripts/build_{kind}.sh").read_text()
        assert not any("NOPASSWD:" in line and "ODCD" in line for line in script.splitlines())
    jobs = yaml.safe_load(Path(".github/workflows/release.yml").read_text())["jobs"]
    assert jobs["publish"]["needs"] == "build"
    for job in jobs.values():
        for step in job["steps"]:
            if "run" in step:
                assert "{{" not in step["run"]
                subprocess.run(["bash", "-n"], input=step["run"], text=True, check=True)
