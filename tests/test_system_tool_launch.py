import sys
from unittest.mock import patch

import pytest

from hardwaretest.core import system_info
from hardwaretest.core.test_runner import TestParameters
from hardwaretest.tests.stress_ng import StressNgRunner


@pytest.mark.parametrize("directory", ["/usr/sbin", "/sbin", "/usr/bin", "/bin"])
def test_swap_commands_without_sbin_in_path(monkeypatch, tmp_path, directory):
    monkeypatch.setenv("PATH", "/usr/bin")
    monkeypatch.setattr(system_info, "is_running_as_root", lambda: True)
    paths = [tmp_path / d.lstrip("/") for d in system_info._ADMIN_PATH.split(":")]
    monkeypatch.setattr(system_info, "_ADMIN_PATH", ":".join(map(str, paths)))
    target = tmp_path / directory.lstrip("/")
    target.mkdir(parents=True)
    for name, build in (("swapoff", system_info._build_swapoff_cmd), ("swapon", system_info._build_swapon_cmd)):
        binary = target / name
        binary.touch(mode=0o755)
        assert build()[0] == [str(binary), "-a"]


def test_wrapped_stress_ng_uses_system_libraries(monkeypatch):
    runner = StressNgRunner(TestParameters(30))
    runner.check_ras = False
    monkeypatch.setattr(runner, "build_command", lambda: ["/usr/bin/nice", "-n", "19", "stress-ng"])
    monkeypatch.setattr(sys, "frozen", True, raising=False)
    monkeypatch.setenv("LD_LIBRARY_PATH", "/opt/hardwaretest/_internal")
    monkeypatch.delenv("LD_LIBRARY_PATH_ORIG", raising=False)
    with (
        patch("subprocess.Popen", side_effect=OSError("mock launch")) as launch,
        pytest.raises(OSError, match="mock launch"),
    ):
        runner._start_process()
    assert "LD_LIBRARY_PATH" not in launch.call_args.kwargs["env"]
