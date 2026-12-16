"""Regression tests for Linux fork safety, with no GPU driver or hardware load."""

from pathlib import Path
import subprocess
import sys
import threading
from unittest.mock import patch

import pytest

from hardwaretest.tests import gpu_stress_script, memory_fill_script, vulkan_stress_script
from hardwaretest.tests import worker_process


def test_native_threads_and_missing_procfs_prevent_fork():
    # A native Qt thread need not appear in threading.enumerate().
    with patch.object(worker_process.os, "listdir", return_value=["100", "101"]):
        assert not worker_process.can_fork_workers()
    with patch.object(worker_process.os, "listdir", side_effect=PermissionError):
        assert not worker_process.can_fork_workers()


@pytest.mark.worker_process
def test_worker_with_background_thread_never_forks(capsys):
    assert worker_process.can_fork_workers()
    stop = threading.Event()
    thread = threading.Thread(target=stop.wait)
    thread.start()
    try:
        assert not worker_process.can_fork_workers()
        with patch.object(worker_process.os, "fork", side_effect=AssertionError("unsafe fork")):
            for gpu in (gpu_stress_script, vulkan_stress_script):
                assert gpu.main(["--gpus", "0,1"]) == gpu.EXIT_INCONCLUSIVE
                assert "NICHT AUSSAGEKRÄFTIG" in capsys.readouterr().out
            ram = memory_fill_script
            chunks = ram._allocate_chunks(2, 1)
            try:
                segments = ram._segments(chunks, None)
                builder = ram._const_byte_builder(0x55)
                written = ram._run_parallel("fill", chunks, builder, segments, workers=2)
                assert written == segments
                assert ram._run_parallel("verify", chunks, builder, written, workers=2) == []
                chunks[-1][0][0] = 0
                assert ram._run_parallel("verify", chunks, builder, written, workers=2)
            finally:
                ram._free_chunks(chunks)
    finally:
        stop.set()
        thread.join()


@pytest.mark.worker_process
@pytest.mark.parametrize("module", [gpu_stress_script, vulkan_stress_script])
def test_isolated_gpu_worker_runs_children(module, capsys):
    with patch.object(module, "worker_exit_code", return_value=module.EXIT_OK):
        assert module.main(["--gpus", "0,1", "--duration", "1"]) == module.EXIT_OK
    assert "ERGEBNIS: BESTANDEN" in capsys.readouterr().out


@pytest.mark.parametrize("module", [gpu_stress_script, vulkan_stress_script, memory_fill_script])
def test_standalone_worker_imports_without_package(module, tmp_path):
    subprocess.run([sys.executable, "-I", str(Path(module.__file__).resolve()), "--help"],
                   check=True, cwd=tmp_path, timeout=10, capture_output=True)
