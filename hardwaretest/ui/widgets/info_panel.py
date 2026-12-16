"""Information tab to show system stats and run lshw commands."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
import os
import shlex
import re
import shutil
import tempfile
from typing import Callable, Optional

from PySide6.QtCore import QProcess, QTimer
from PySide6.QtWidgets import (
    QFormLayout,
    QMessageBox,
    QPushButton,
    QSizePolicy,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from hardwaretest.core import distro
from hardwaretest.core.paths import resource_path
from hardwaretest.core.system_info import SystemInfo, read_system_info, is_running_as_root
from hardwaretest.ui.report_browser import open_in_browser
from hardwaretest.ui.report_html import json_to_html_report
from hardwaretest.ui.utils import launch_command_in_terminal, launch_host_program
from hardwaretest.ui.i18n import language_manager
from hardwaretest.ui.system_events import system_events


SystemInfoProvider = Callable[[], SystemInfo]


class InfoPanel(QWidget):
    def __init__(
        self,
        system_info_provider: SystemInfoProvider = read_system_info,
        parent: Optional[QWidget] = None,
        compact_mode: bool = False,
    ) -> None:
        super().__init__(parent)
        self.system_info_provider = system_info_provider

        self.summary = QTextEdit()
        self.summary.setReadOnly(True)
        summary_min_height = 70 if not compact_mode else 55
        summary_max_height = 120 if not compact_mode else 95
        self.summary.setMinimumHeight(summary_min_height)
        self.summary.setMaximumHeight(summary_max_height)

        self._fastfetch_process: Optional[QProcess] = None
        self._fastfetch_attempt = 0
        self.fastfetch_view = QTextEdit()
        self.fastfetch_view.setReadOnly(True)
        fastfetch_min_height = 260 if not compact_mode else 190
        self.fastfetch_view.setMinimumHeight(fastfetch_min_height)
        self.fastfetch_view.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)

        self.refresh_btn = QPushButton("Systemdaten aktualisieren")
        self.refresh_btn.clicked.connect(self._update_summary)

        self.export_btn = QPushButton("Systemreport (JSON)")
        self.export_btn.clicked.connect(self._export_info)

        self.open_report_btn = QPushButton("Report öffnen")
        self.open_report_btn.clicked.connect(self._open_report_in_viewer)

        self.open_html_report_btn = QPushButton("Report als Webseite")
        self.open_html_report_btn.clicked.connect(self._open_html_report)
        self.last_report_path: Optional[Path] = None

        # Auf Puppy Linux / Root-Systemen kein sudo noetig
        _root = is_running_as_root()
        _pfx = [] if _root else ["sudo"]
        _pfx_label = "" if _root else "sudo "

        self.button_defs = [
            (f"{_pfx_label}lshw -class cpu", [*_pfx, "lshw", "-class", "cpu"], True),
            (f"{_pfx_label}lshw -class memory", [*_pfx, "lshw", "-class", "memory"], True),
            (f"{_pfx_label}lshw -class storage", [*_pfx, "lshw", "-class", "storage"], True),
            (f"{_pfx_label}lshw -class disk", [*_pfx, "lshw", "-class", "disk"], True),
            (f"{_pfx_label}lshw -class raid", [*_pfx, "lshw", "-class", "raid"], True),
            (f"{_pfx_label}lshw -class scsi", [*_pfx, "lshw", "-class", "scsi"], True),
            (f"{_pfx_label}lshw -class display", [*_pfx, "lshw", "-class", "display"], True),
            (f"{_pfx_label}lshw -class network", [*_pfx, "lshw", "-class", "network"], True),
            (f"{_pfx_label}lspci -vvv", [*_pfx, "lspci", "-vvv"], True),
            (f"{_pfx_label}dmesg", [*_pfx, "dmesg"], True),
        ]

        layout = QVBoxLayout()
        info_form = QFormLayout()
        info_form.addRow("Systemstatus", self.summary)
        info_form.addRow("fastfetch", self.fastfetch_view)
        layout.addLayout(info_form)
        layout.addSpacing(12)
        layout.addStretch(2)
        layout.addWidget(self.refresh_btn)
        layout.addWidget(self.export_btn)
        layout.addWidget(self.open_report_btn)
        layout.addWidget(self.open_html_report_btn)
        for label, command, hold in self.button_defs:
            btn = QPushButton(label)
            btn.clicked.connect(lambda _, cmd=command, h=hold: self._run_command(cmd, h))
            layout.addWidget(btn)
        layout.addStretch(1)
        self.setLayout(layout)
        system_events.swap_changed.connect(self._update_summary)

        self._update_summary()

    def _update_summary(self) -> None:
        info = self.system_info_provider()
        lines = [
            language_manager.tr("RAM gesamt: {memory} MB", memory=info.total_memory_bytes // (1024 * 1024)),
            language_manager.tr("RAM verfuegbar: {memory} MB", memory=info.available_memory_mb),
            language_manager.tr("Swap aktiv: {state}", state=language_manager.tr("ja" if info.swap_enabled else "nein")),
            language_manager.tr("Kerne logisch: {cores}", cores=info.cpu_cores),
        ]
        if info.physical_cpu_cores:
            lines.append(language_manager.tr("Kerne physisch: {cores}", cores=info.physical_cpu_cores))
        self.summary.setPlainText("\n".join(lines))
        self._update_fastfetch_output()

    def _run_command(self, command: list[str], hold: bool) -> None:
        if not launch_command_in_terminal(command, hold=hold):
            self.summary.append(f"Konnte {' '.join(command)} nicht starten.")

    def _export_info(self) -> None:
        timestamp = datetime.now().strftime("%Y%m%d-%H%M%S")
        target = Path.home() / "Downloads" / f"hwtest-systemreport-{timestamp}.json"
        self.last_report_path = target
        self._launch_report_script(target)

    def _launch_report_script(self, target: Path) -> None:
        script_path = resource_path("scripts", "collect_system_report.sh")
        if not script_path.exists():
            QMessageBox.critical(
                self,
                "Script fehlt",
                f"{script_path} wurde nicht gefunden. Bitte Installation prüfen.",
            )
            return
        if is_running_as_root():
            command = ["bash", str(script_path), str(target)]
        else:
            # root kann nicht in den FUSE-Mount des AppImage sehen: Skript vorher
            # in eine normale Temp-Datei kopieren und danach wieder löschen.
            # Ein Wrapper-Skript vermeidet Quoting-Probleme der Terminal-Aufrufe.
            fd, copy_path = tempfile.mkstemp(prefix="hardwaretest-report-", suffix=".sh")
            with os.fdopen(fd, "wb") as handle:
                handle.write(script_path.read_bytes())
            fd, wrapper_path = tempfile.mkstemp(prefix="hardwaretest-report-run-", suffix=".sh")
            with os.fdopen(fd, "w", encoding="utf-8") as handle:
                handle.write(
                    "#!/bin/bash\n"
                    f"sudo bash {shlex.quote(copy_path)} {shlex.quote(str(target))}\n"
                    "rc=$?\n"
                    f"rm -f {shlex.quote(copy_path)} {shlex.quote(wrapper_path)}\n"
                    "exit $rc\n"
                )
            command = ["bash", wrapper_path]
        if not launch_command_in_terminal(command, hold=True):
            QMessageBox.critical(
                self,
                "Export fehlgeschlagen",
                "Terminal konnte nicht gestartet werden.",
            )
            return

    def _open_report_in_viewer(self) -> None:
        path = self._resolve_latest_report()
        if not path:
            QMessageBox.information(
                self,
                "Kein Report",
                "Es wurde noch kein Systemreport erzeugt.",
            )
            return
        viewer = self._find_json_viewer()
        # Ohne grafischen JSON-Viewer den Browser nutzen (Firefox hat eine JSON-Baumansicht),
        # bevor auf Terminalwerkzeuge oder Texteditoren ausgewichen wird.
        if (viewer is None or Path(viewer).name != "app") and open_in_browser(path):
            return
        if viewer is None:
            QMessageBox.critical(
                self,
                "Kein JSON-Reader",
                "Es wurde kein geeigneter JSON-Reader gefunden.",
            )
            return
        viewer_name = Path(viewer).name
        if viewer_name == "app":
            # JSON Viewer (Tauri-App) – bevorzugter grafischer JSON-Viewer
            if not launch_host_program(viewer, [str(path)]) and not open_in_browser(path):
                QMessageBox.critical(
                    self,
                    "Fehler",
                    "JSON Viewer konnte nicht gestartet werden.",
                )
            return
        if viewer_name == "jless":
            if not launch_command_in_terminal([viewer, str(path)], hold=False):
                QMessageBox.critical(
                    self,
                    "Fehler",
                    "jless konnte nicht gestartet werden.",
                )
            return
        if viewer_name == "fx":
            if not launch_command_in_terminal([viewer, str(path)], hold=True):
                QMessageBox.critical(
                    self,
                    "Fehler",
                    "fx konnte nicht gestartet werden.",
                )
            return
        if viewer_name == "jq":
            quoted = shlex.quote(str(path))
            command = [
                "bash",
                "-lc",
                f"jq . {quoted} | less -R",
            ]
            if not launch_command_in_terminal(command, hold=False):
                QMessageBox.critical(
                    self,
                    "Fehler",
                    "jq konnte nicht gestartet werden.",
                )
            return
        if not launch_host_program(viewer, [str(path)]):
            QMessageBox.critical(
                self,
                "Fehler",
                f"Report konnte nicht geöffnet werden:\n{path}",
            )

    def _open_html_report(self) -> None:
        """Generate an HTML report from the latest JSON report and open it in the browser."""
        json_path = self._resolve_latest_report()
        if not json_path:
            QMessageBox.information(
                self,
                "Kein Report",
                "Es wurde noch kein Systemreport erzeugt.\n"
                "Bitte zuerst einen Report über 'Systemreport (JSON)' erstellen.",
            )
            return
        try:
            html_path = json_to_html_report(json_path)
        except Exception as exc:
            QMessageBox.critical(
                self,
                "Fehler",
                f"HTML-Report konnte nicht generiert werden:\n{exc}",
            )
            return
        if not open_in_browser(html_path):
            import webbrowser
            webbrowser.open(html_path.as_uri())

    def _resolve_latest_report(self) -> Optional[Path]:
        downloads = Path.home() / "Downloads"
        candidates = []
        if self.last_report_path:
            candidates.append(self.last_report_path)
        candidates.extend(sorted(downloads.glob("hwtest-systemreport-*.json"), reverse=True))
        candidates.extend(sorted(downloads.glob("hardwaretest_system_report_*.json"), reverse=True))
        for entry in candidates:
            if entry.exists():
                return entry
        fallback = downloads / "hardwaretest_system_report.json"
        return fallback if fallback.exists() else None

    @staticmethod
    def _find_json_viewer() -> Optional[str]:
        candidates = [
            "app",
            "jless",
            "fx",
            "jq",
            "gnome-text-editor",
            "gedit",
            "xed",
            "kate",
            "code",
            "xdg-open",
        ]
        for binary in candidates:
            resolved = shutil.which(binary)
            if resolved:
                return resolved
        return None

    # fastfetch läuft asynchron per QProcess; länger als diese Zeit wird abgebrochen.
    FASTFETCH_TIMEOUT_MS = 15000
    _FASTFETCH_COMMANDS = (["--logo", "none", "--pipe"], ["--logo", "none"])

    def _update_fastfetch_output(self) -> None:
        if shutil.which("fastfetch") is None:
            self.fastfetch_view.setPlainText(
                f"fastfetch ist nicht installiert. {distro.install_command('fastfetch')}"
            )
            return
        if getattr(self, "_fastfetch_process", None) is not None:
            return
        self._fastfetch_attempt = 0
        self.fastfetch_view.setPlainText(language_manager.tr("Wird ermittelt…"))
        self._start_fastfetch()

    def _start_fastfetch(self) -> None:
        args = list(self._FASTFETCH_COMMANDS[self._fastfetch_attempt])
        process = QProcess(self)
        self._fastfetch_process = process
        process.finished.connect(lambda code, _status, p=process: self._fastfetch_finished(p, code))
        process.errorOccurred.connect(lambda error, p=process: self._fastfetch_error(p, error))
        QTimer.singleShot(self.FASTFETCH_TIMEOUT_MS, lambda p=process: self._fastfetch_timeout(p))
        process.start("fastfetch", args)

    def _fastfetch_timeout(self, process: QProcess) -> None:
        if self._fastfetch_process is process and process.state() != QProcess.ProcessState.NotRunning:
            process.kill()
            self._fastfetch_finish(process, "fastfetch antwortet nicht (Zeitüberschreitung).")

    def _fastfetch_error(self, process: QProcess, error) -> None:
        if error == QProcess.ProcessError.FailedToStart:
            self._fastfetch_finish(process, f"fastfetch konnte nicht gestartet werden: {error}")

    def _fastfetch_finished(self, process: QProcess, _code: int) -> None:
        if self._fastfetch_process is not process:
            return
        output = bytes(process.readAllStandardOutput()).decode("utf-8", "replace").strip()
        if not output:
            output = bytes(process.readAllStandardError()).decode("utf-8", "replace").strip()
        if not output and self._fastfetch_attempt + 1 < len(self._FASTFETCH_COMMANDS):
            # Ohne --pipe erneut versuchen (ältere fastfetch-Versionen).
            self._fastfetch_process = None
            process.deleteLater()
            self._fastfetch_attempt += 1
            self._start_fastfetch()
            return
        self._fastfetch_finish(process, self._strip_ansi(output) if output else "fastfetch lieferte keine Ausgabe.")

    def _fastfetch_finish(self, process: QProcess, text: str) -> None:
        # Idempotent: finished, errorOccurred und Timeout können sich überschneiden.
        if self._fastfetch_process is not process:
            return
        self._fastfetch_process = None
        process.deleteLater()
        self.fastfetch_view.setPlainText(text)

    @staticmethod
    def _strip_ansi(text: str) -> str:
        ansi_pattern = re.compile(r"\x1B\[[0-?]*[ -/]*[@-~]")
        return ansi_pattern.sub("", text)
