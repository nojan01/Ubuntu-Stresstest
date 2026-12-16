"""Tests fuer den Mount-Schutz im FioDestructiveRunner."""

from __future__ import annotations

import pytest

from hardwaretest.core.test_runner import TestExecutionError, TestParameters
from hardwaretest.tests import fio_runner


def test_mount_check_blocks_mounted_device(monkeypatch):
    monkeypatch.setattr(fio_runner, "_mounted_devices", lambda: {"/dev/sdz1"})
    with pytest.raises(TestExecutionError, match="eingehaengt"):
        fio_runner._check_devices_not_mounted(["/dev/sdz1"])


def test_mount_check_blocks_parent_when_partition_mounted(monkeypatch):
    monkeypatch.setattr(fio_runner, "_mounted_devices", lambda: {"/dev/sdz1"})
    with pytest.raises(TestExecutionError, match="Partition"):
        fio_runner._check_devices_not_mounted(["/dev/sdz"])


def test_mount_check_allows_unmounted_device(monkeypatch):
    monkeypatch.setattr(fio_runner, "_mounted_devices", lambda: {"/dev/sda1"})
    monkeypatch.setattr(fio_runner, "_device_busy_by_exclusive_open", lambda path: False)
    fio_runner._check_devices_not_mounted(["/dev/sdz"])


def test_destructive_runner_rejects_mounted(monkeypatch):
    monkeypatch.setattr(fio_runner, "_mounted_devices", lambda: {"/dev/sdz1"})
    params = TestParameters(duration_seconds=10)
    with pytest.raises(TestExecutionError):
        fio_runner.FioDestructiveRunner(
            params=params,
            devices=["/dev/sdz"],
            block_size="1m",
            io_depth=1,
        )


class Test_FioBusyDetection:
    def test_lsblk_member_fstype_marks_parent_busy(self, monkeypatch):
        payload = {
            "blockdevices": [
                {
                    "name": "sda",
                    "children": [{"name": "sda2", "fstype": "LVM2_member"}],
                }
            ]
        }

        class Result:
            stdout = __import__("json").dumps(payload)

        monkeypatch.setattr(fio_runner.subprocess, "run", lambda *a, **k: Result())
        busy = fio_runner._mounted_devices(proc_root="/does-not-exist", sys_root="/does-not-exist")
        assert "/dev/sda" in busy
        assert "/dev/sda2" in busy

    def test_exclusive_open_ebusy_blocks_device(self, monkeypatch):
        def fake_open(_path, _flags):
            raise OSError(__import__("errno").EBUSY, "busy")

        monkeypatch.setattr(fio_runner, "_mounted_devices", lambda: set())
        monkeypatch.setattr(fio_runner.os, "open", fake_open)
        with pytest.raises(TestExecutionError, match="busy"):
            fio_runner._check_devices_not_mounted(["/dev/sdz"])


def test_io_uring_disabled_sysctl(tmp_path):
    sysdir = tmp_path / "sys" / "kernel"
    sysdir.mkdir(parents=True)
    assert fio_runner._io_uring_enabled(str(tmp_path)) is True  # Datei fehlt
    (sysdir / "io_uring_disabled").write_text("2\n")
    assert fio_runner._io_uring_enabled(str(tmp_path)) is False
    (sysdir / "io_uring_disabled").write_text("0\n")
    assert fio_runner._io_uring_enabled(str(tmp_path)) is True
