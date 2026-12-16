import os
import subprocess
import sys

import pytest

from hardwaretest.core import test_plan


@pytest.hookimpl(tryfirst=True)
def pytest_pyfunc_call(pyfuncitem):
    """Keep actual fork tests separate from persistent Qt and driver threads."""
    if pyfuncitem.get_closest_marker("worker_process") is None:
        return None

    node = pyfuncitem.nodeid
    if "HARDWARETEST_TEST_NODE" in os.environ:
        assert os.environ["HARDWARETEST_TEST_NODE"] == node
        from hardwaretest.tests.worker_process import can_fork_workers

        assert can_fork_workers(), "Worker test did not start in a single-threaded process"
        return None

    env = dict(os.environ, HARDWARETEST_TEST_NODE=node, PYTEST_DISABLE_PLUGIN_AUTOLOAD="1")
    env.pop("PYTEST_ADDOPTS", None)
    completed = subprocess.run(
        [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
         "-W", "error::DeprecationWarning", node],
        cwd=pyfuncitem.config.rootpath, env=env, timeout=60,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    if completed.returncode:
        pytest.fail(completed.stdout, pytrace=False)
    return True


@pytest.fixture(scope="session", autouse=True)
def _isolated_qsettings(tmp_path_factory):
    """Tests dürfen die QSettings des Benutzers weder lesen noch verändern.

    Die Sprache wird fest auf Deutsch gesetzt, da die Tests deutsche Texte
    erwarten.
    """
    from PySide6.QtCore import QSettings
    QSettings.setPath(QSettings.NativeFormat, QSettings.UserScope,
                      str(tmp_path_factory.mktemp("qsettings")))
    from hardwaretest.ui.i18n import language_manager
    language_manager.set_language("de")
    yield


@pytest.fixture(autouse=True)
def _no_real_pkexec(monkeypatch):
    """Unit-Tests dürfen nie eine echte pkexec-Abfrage auslösen."""
    monkeypatch.setattr(test_plan.TestPlanExecutor, "_needs_root", lambda self: False)


@pytest.fixture(autouse=True)
def _no_real_rasdaemon(monkeypatch):
    """Runner-Tests dürfen nicht die rasdaemon-Datenbank des Rechners lesen."""
    from hardwaretest.core import ras
    monkeypatch.setattr(ras, "rasdaemon_installed", lambda: False)


@pytest.fixture(autouse=True)
def _isolated_ram_gate(tmp_path, monkeypatch):
    from hardwaretest.tests import memory_fill_guard
    monkeypatch.setattr(memory_fill_guard, "lock_path", lambda: tmp_path / "ram-test.lock")
