"""Open HTML reports in a browser, independently of the text/html association."""

import os
from pathlib import Path
import shutil
import subprocess
import sys

from PySide6.QtCore import QProcess, QProcessEnvironment, QUrl
from PySide6.QtWidgets import QMessageBox

from hardwaretest.ui.i18n import language_manager
import contextlib


FILE_MANAGERS = ("xdg-open", "nautilus", "dolphin", "thunar", "pcmanfm-qt", "pcmanfm", "nemo", "caja")
BROWSERS = ("firefox", "google-chrome", "chromium", "chromium-browser", "brave-browser", "microsoft-edge", "vivaldi")


def browser_candidates():
    preferred = ""
    try:
        result = subprocess.run(["xdg-settings", "get", "default-web-browser"],
                                capture_output=True, text=True, timeout=2)
        desktop = result.stdout.strip().lower()
        preferred = next((name for name in BROWSERS if desktop in {
            name + ".desktop", "org.mozilla.firefox.desktop" if name == "firefox" else name + ".desktop",
            "org.chromium.chromium.desktop" if name == "chromium" else name + ".desktop",
        }), "")
    except (OSError, subprocess.SubprocessError):
        pass
    return tuple(dict.fromkeys(([preferred] if preferred else []) + list(BROWSERS)))


def browser_environment():
    # PyInstaller's bundled Qt libraries must not be injected into host browsers.
    env = os.environ.copy()
    if "LD_LIBRARY_PATH_ORIG" in env:
        env["LD_LIBRARY_PATH"] = env.pop("LD_LIBRARY_PATH_ORIG")
    elif getattr(sys, "frozen", False):
        env.pop("LD_LIBRARY_PATH", None)
    for name in ("QT_PLUGIN_PATH", "QT_QPA_PLATFORM_PLUGIN_PATH", "QML2_IMPORT_PATH"):
        env.pop(name, None)
    return env


def start_browser(executable, url, directory):
    process = QProcess()
    process.setProgram(executable)
    process.setArguments([url])
    process.setWorkingDirectory(str(directory))
    env = QProcessEnvironment()
    for key, value in browser_environment().items():
        env.insert(key, value)
    process.setProcessEnvironment(env)
    result = process.startDetached()
    return bool(result[0]) if isinstance(result, tuple) else bool(result)


def open_in_browser(path):
    """Öffnet eine lokale Datei (HTML, JSON, …) im Browser; True bei Erfolg, ohne Dialog."""
    path = Path(path).expanduser().resolve()
    if not path.is_file():
        return False
    url = QUrl.fromLocalFile(str(path)).toString()
    for browser in browser_candidates():
        executable = shutil.which(browser)
        if executable and start_browser(executable, url, path.parent):
            return True
    return False


def open_html_report(path, parent=None):
    path = Path(path).expanduser().resolve()
    if open_in_browser(path):
        return True
    title = "HTML-Protokoll konnte nicht geöffnet werden"
    message = ("Bitte die Datei manuell in einem Browser öffnen:\n{path}" if path.is_file()
               else "HTML-Protokoll nicht gefunden")
    QMessageBox.warning(parent, language_manager.tr(title), language_manager.tr(message, path=path))
    return False


def open_folder(path, parent=None):
    """Öffnet einen Ordner im Dateimanager (bereinigte Umgebung), notfalls als Verzeichnisliste im Browser."""
    path = Path(path).expanduser()
    with contextlib.suppress(OSError):
        path.mkdir(parents=True, exist_ok=True)
    for name in FILE_MANAGERS:
        executable = shutil.which(name)
        if executable and start_browser(executable, str(path), path):
            return True
    url = QUrl.fromLocalFile(str(path)).toString()
    for browser in browser_candidates():
        executable = shutil.which(browser)
        if executable and start_browser(executable, url, path):
            return True
    QMessageBox.information(parent, language_manager.tr("Berichtsordner"),
                            language_manager.tr("Berichtsordner: {path}", path=path))
    return False
