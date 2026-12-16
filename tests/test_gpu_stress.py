from unittest import mock

import pytest

from hardwaretest.core.test_runner import TestParameters
from hardwaretest.tests import gpu_stress_script, nvidia_runner
from hardwaretest.tests.nvidia_runner import GpuStressRunner


def test_command_contains_gpus_duration_and_memory():
    runner = GpuStressRunner(TestParameters(duration_seconds=600), [1, 0, 1], memory_percent=70)
    with mock.patch.object(nvidia_runner, "cuda_driver_available", return_value=True):
        cmd = runner.build_command()
    assert cmd[-6:] == ["--gpus", "0,1", "--duration", "595", "--memory-percent", "70"]


def test_error_lines_are_collected():
    runner = GpuStressRunner(TestParameters(duration_seconds=60), [0])
    runner._check_line_for_errors("GPU 0: 1200 MB VRAM geprüft")
    runner._check_line_for_errors("GPU 0: FEHLER: 3 Speicherfehler")
    assert runner._collected_errors == ["GPU 0: FEHLER: 3 Speicherfehler"]


def test_zero_error_output_passes_when_process_succeeds():
    from types import SimpleNamespace
    runner = GpuStressRunner(TestParameters(duration_seconds=60), [0])
    for line in [
        "GPU 0: Zyklus 10, 40 GiB geprüft, Fehler 0",
        "GPU 0: Ende nach 10 Zyklen, 40 GiB geprüft, Fehler 0",
        "GPU 0: Rechenergebnis gegen CPU-Referenz geprüft: 10 von 10 Zyklen",
        "ERGEBNIS: BESTANDEN",
    ]:
        runner._check_line_for_errors(line)
    runner._process = SimpleNamespace(returncode=0, poll=lambda: 0)
    runner._build_result()
    assert runner.get_result().passed and runner.get_result().errors == []


def test_gpu_test_can_finish_after_slow_startup(monkeypatch):
    import sys
    import time

    runner = GpuStressRunner(TestParameters(duration_seconds=1), [0])
    runner.check_ras = False
    monkeypatch.setattr(runner, "build_command", lambda: [
        sys.executable, "-u", "-c",
        "import time; print('GPU 0: Fehler 0', flush=True); time.sleep(1.4); print('ERGEBNIS: BESTANDEN')",
    ])
    try:
        runner.start()
        deadline = time.monotonic() + 3
        while runner.is_running() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not runner.is_running()
        assert runner.get_result().passed
        assert runner.get_result().exit_code == 0
    finally:
        runner.stop()


@pytest.mark.parametrize("handled", [False, True])
def test_gpu_watchdog_signal_is_incomplete_not_a_gpu_error(monkeypatch, handled):
    import sys
    import time

    runner = GpuStressRunner(TestParameters(duration_seconds=1), [0])
    runner.check_ras = False
    runner.watchdog_slack_seconds = 0.2
    handler = "import signal,sys; signal.signal(signal.SIGTERM, lambda *_: sys.exit(143)); " if handled else ""
    monkeypatch.setattr(runner, "build_command", lambda: [
        sys.executable, "-u", "-c",
        handler + "import time; print('GPU 0: Fehler 0', flush=True); time.sleep(5)",
    ])
    try:
        runner.start()
        deadline = time.monotonic() + 4
        while runner.is_running() and time.monotonic() < deadline:
            time.sleep(0.01)
        assert not runner.is_running()
        result = runner.get_result()
        assert not result.passed
        assert result.exit_code == (143 if handled else -15)
        assert result.errors == []
        assert result.incomplete
        assert result.status_text == "NICHT VOLLSTÄNDIG GEPRÜFT"
        assert result.warnings
    finally:
        runner.stop()


def test_gpu_watchdog_keeps_real_errors_and_external_sigterm_is_failure():
    from types import SimpleNamespace

    for code in (-15, 143):
        runner = GpuStressRunner(TestParameters(60), [0])
        runner._process = SimpleNamespace(returncode=code, poll=lambda code=code: code)
        runner._build_result()
        assert not runner.get_result().passed
        assert runner.get_result().errors == [f"Prozess beendet mit Exit-Code {code}"]
        runner = GpuStressRunner(TestParameters(60), [0])
        runner._process = SimpleNamespace(returncode=code, poll=lambda code=code: code)
        runner._watchdog_terminated = True
        runner._collected_errors = ["GPU 0: FEHLER: Speicherfehler"]
        runner._ras_errors = ["rasdaemon UE"]
        runner._build_result()
        result = runner.get_result()
        assert result.incomplete and not result.passed
        assert result.errors == ["GPU 0: FEHLER: Speicherfehler", "rasdaemon UE"]


@pytest.mark.worker_process
def test_missing_libcuda_fails(capsys):
    with mock.patch.object(gpu_stress_script, "run_gpu", return_value=1):
        rc = gpu_stress_script.main(["--gpus", "0", "--duration", "1"])
    assert rc == 1


def test_ptx_is_pure_ascii():
    # ptxas bricht bei Nicht-ASCII-Zeichen (auch in Kommentaren) mit
    # "Unexpected non-ASCII character" ab -> CUDA_ERROR_INVALID_PTX (218).
    bad = [(i, line) for i, line in enumerate(gpu_stress_script.PTX.splitlines(), 1)
           if not line.isascii()]
    assert bad == []


def test_ptx_assembles_with_ptxas(tmp_path):
    import shutil
    import subprocess

    import pytest

    ptxas = shutil.which("ptxas")
    if ptxas is None:
        pytest.skip("ptxas nicht installiert")
    src = tmp_path / "ht.ptx"
    src.write_text(gpu_stress_script.PTX)
    proc = subprocess.run([ptxas, "-arch=sm_52", "-o", str(tmp_path / "ht.cubin"), str(src)],
                          capture_output=True, text=True)
    assert proc.returncode == 0, proc.stderr


def test_load_ptx_reports_jit_log():
    import ctypes

    class Lib:
        def cuModuleLoadDataEx(self, module, ptx, count, options, values):
            buf = ctypes.cast(values[0], ctypes.c_char_p)
            ctypes.memmove(buf, b"ptxas fatal : Zeile 7", 22)
            return 218

        def cuGetErrorString(self, code, out):
            return 0

    cuda = gpu_stress_script.Cuda(lib=Lib())
    with mock.patch.object(gpu_stress_script, "CudaError", gpu_stress_script.CudaError):
        try:
            cuda.load_ptx(".version 6.4")
        except gpu_stress_script.CudaError as exc:
            assert "218" in str(exc) and "ptxas fatal" in str(exc)
        else:
            raise AssertionError("CudaError erwartet")
