"""Safe NVMe health and device self-test user interface."""

from __future__ import annotations

from datetime import datetime
import shutil
import subprocess
from typing import Callable, Optional

from PySide6.QtCore import QSignalBlocker, QThread, QTimer, Signal
from PySide6.QtWidgets import (
    QCheckBox,
    QComboBox,
    QFormLayout,
    QGroupBox,
    QHBoxLayout,
    QLabel,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QSpinBox,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from hardwaretest.core.nvme import (
    NvmeDevice,
    NvmeHealth,
    NvmeSelfTestStatus,
    NvmeSelfTestUnsupported,
    is_self_test_in_progress_error,
    list_nvme_devices,
    nvme_available,
    run_nvme_local,
    read_nvme_smart,
    read_nvme_self_test_status,
    start_nvme_self_test,
)
from hardwaretest.core import privilege
from hardwaretest.core.report import STATUS_FAILED, STATUS_PASSED, STATUS_WARNING, Report
from hardwaretest.core.root_broker import RootBroker
from hardwaretest.core.test_runner import BaseTestRunner, TestParameters
from hardwaretest.tests.fio_runner import FioNvmeFullReadRunner, FioNvmeReadBenchmarkRunner
from hardwaretest.ui.i18n import language_manager
from hardwaretest.ui.widgets.report_bar import ReportBar, runner_report
from hardwaretest.ui.widgets.worker_lifecycle import connect_finished, release_worker


class _NvmeWorker(QThread):
    completed = Signal(object)
    failed = Signal(object)

    def __init__(self, action: Callable[[], object], parent: QWidget) -> None:
        super().__init__(parent)
        self._action = action

    def run(self) -> None:
        try:
            self.completed.emit(self._action())
        except Exception as exc:  # pragma: no cover - system and polkit dependent
            self.failed.emit(exc)


class NvmePanel(QWidget):
    """Diagnose data and non-destructive self-tests for NVMe drives."""

    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._worker: Optional[_NvmeWorker] = None
        self._self_test_active = False
        self._batch_pending: list[NvmeDevice] = []
        self._batch_results: dict[NvmeDevice, NvmeSelfTestStatus | Exception] = {}
        self._devices: dict[str, NvmeDevice] = {}
        self._io_runner: Optional[BaseTestRunner] = None
        self._io_timed = False
        self._last_health: Optional[NvmeHealth] = None
        self._last_health_device = NvmeDevice("", "", "", "", "", 0)
        self._io_started_at: Optional[datetime] = None
        self._io_params: list[tuple[str, str]] = []
        self._self_test_started_at: Optional[datetime] = None
        self.report_bar = ReportBar()

        self.device_box = QComboBox()
        self.device_box.setProperty("hardwaretest_dynamic", True)
        self._io_drive_checks: dict[str, QCheckBox] = {}
        self.select_all_nvme = QCheckBox("Alle NVMe-Laufwerke auswählen")
        self.io_drive_container = QWidget()
        self.io_drive_layout = QVBoxLayout(self.io_drive_container)
        self.io_drive_layout.setContentsMargins(0, 0, 0, 0)
        self.scan_btn = QPushButton("NVMe-Laufwerke suchen")
        self.health_btn = QPushButton("SMART-/Gesundheitsdaten lesen")
        self.self_test_box = QComboBox()
        self.self_test_box.addItem("Kurzer NVMe-Selbsttest", userData="short")
        self.self_test_box.addItem("Erweiterter NVMe-Selbsttest", userData="extended")
        self.self_test_btn = QPushButton("NVMe-Selbsttest starten")
        self.self_test_log_btn = QPushButton("Selbsttest-Protokoll lesen")

        self.benchmark_mode = QComboBox()
        self.benchmark_mode.addItem("Sequenzielles Lesen", userData="read")
        self.benchmark_mode.addItem("Zufälliges Lesen", userData="randread")
        self.benchmark_duration = QSpinBox()
        self.benchmark_duration.setRange(5, 3600)
        self.benchmark_duration.setValue(30)
        self.benchmark_duration.setSuffix(" s")
        self.benchmark_btn = QPushButton("Lese-Benchmark starten")
        self.full_read_btn = QPushButton("Vollständigen Lese-Test starten")
        self.stop_io_btn = QPushButton("Lese-Test stoppen")
        self.stop_io_btn.setEnabled(False)

        self.status = QLabel("Bereit")
        self.status.setWordWrap(True)
        self.result = QLabel("")
        self.result.setWordWrap(True)
        self.self_test_progress = QProgressBar()
        self.self_test_progress.setVisible(False)
        self.io_result = QLabel("")
        self.io_result.setWordWrap(True)
        self.io_progress = QProgressBar()
        self.io_progress.setVisible(False)
        self.io_status = QLabel("")
        self.io_status.setWordWrap(True)
        self.details = QTextEdit()
        self.details.setReadOnly(True)
        self.details.setStyleSheet("font-family: monospace; font-size: 11px;")

        self.hint = QLabel(
            "Die Diagnose liest Controller- und SMART-Daten. NVMe-Selbsttests sind "
            "nicht destruktiv; sie können jedoch je nach Laufwerk einige Zeit dauern."
        )
        self.hint.setWordWrap(True)
        self.hint.setStyleSheet("color: #bbbbbb; font-style: italic;")

        form = QFormLayout()
        form.addRow("NVMe-Ziellaufwerke", self.io_drive_container)
        form.addRow("", self.select_all_nvme)
        form.addRow("NVMe-Laufwerk für Protokoll", self.device_box)
        form.addRow("Selbsttest", self.self_test_box)

        buttons = QHBoxLayout()
        buttons.addWidget(self.scan_btn)
        buttons.addWidget(self.health_btn)
        buttons.addWidget(self.self_test_btn)
        buttons.addWidget(self.self_test_log_btn)

        io_form = QFormLayout()
        io_form.addRow("Benchmark-Modus", self.benchmark_mode)
        io_form.addRow("Benchmark-Dauer", self.benchmark_duration)
        io_buttons = QHBoxLayout()
        io_buttons.addWidget(self.benchmark_btn)
        io_buttons.addWidget(self.full_read_btn)
        io_buttons.addWidget(self.stop_io_btn)
        io_group = QGroupBox("NVMe-Lesetests (nicht destruktiv)")
        io_layout = QVBoxLayout()
        io_layout.addWidget(QLabel(
            "Der Benchmark und der vollständige Lese-Test schreiben keine Daten. "
            "Der vollständige Test liest jeden Block und kann viele Stunden dauern."
        ))
        io_layout.itemAt(0).widget().setWordWrap(True)
        io_layout.addLayout(io_form)
        io_layout.addLayout(io_buttons)
        io_layout.addWidget(self.io_result)
        io_layout.addWidget(self.io_progress)
        io_layout.addWidget(self.io_status)
        io_group.setLayout(io_layout)

        layout = QVBoxLayout()
        layout.addWidget(self.hint)
        layout.addLayout(form)
        layout.addLayout(buttons)
        layout.addWidget(self.result)
        layout.addWidget(self.status)
        layout.addWidget(self.self_test_progress)
        layout.addWidget(io_group)
        layout.addWidget(self.report_bar)
        layout.addWidget(self.details)
        self.setLayout(layout)

        self.scan_btn.clicked.connect(self._scan)
        self.health_btn.clicked.connect(self._read_health)
        self.self_test_btn.clicked.connect(self._start_self_test)
        self.self_test_log_btn.clicked.connect(self._read_self_test_log)
        self.benchmark_btn.clicked.connect(self._start_benchmark)
        self.full_read_btn.clicked.connect(self._start_full_read)
        self.stop_io_btn.clicked.connect(self._stop_io_test)
        self.select_all_nvme.toggled.connect(self._select_all_io_devices)
        self._nvme_session: Optional[RootBroker] = None
        self._io_waiting_for_auth = False
        self._io_status_text = ""
        self._status_timer = QTimer(self)
        self._status_timer.setInterval(8_000)
        self._status_timer.timeout.connect(self._poll_self_test_status)
        self._io_timer = QTimer(self)
        self._io_timer.setInterval(500)
        self._io_timer.timeout.connect(self._poll_io_test)
        language_manager.language_changed.connect(self._retranslate_runtime_texts)
        self._scan()

    def _set_runtime_text(self, widget: QLabel, source: str, **values: object) -> None:
        widget._hardwaretest_runtime_text = (source, values)
        translated_values = {
            key: language_manager.tr(value) if isinstance(value, str) else value
            for key, value in values.items()
        }
        widget.setText(language_manager.tr(source, **translated_values))

    @staticmethod
    def _set_raw_text(widget: QLabel, text: str) -> None:
        widget._hardwaretest_runtime_text = None
        widget.setText(text)

    def _retranslate_runtime_texts(self, _language: str | None = None) -> None:
        for widget in (self.status, self.result, self.io_result, self.io_status):
            state = getattr(widget, "_hardwaretest_runtime_text", None)
            if state:
                source, values = state
                translated_values = {
                    key: language_manager.tr(value) if isinstance(value, str) else value
                    for key, value in values.items()
                }
                widget.setText(language_manager.tr(source, **translated_values))
        if self._last_health is not None:
            self._render_health_details(self._last_health, self._last_health_device)

    def _scan(self) -> None:
        self.device_box.clear()
        self._clear_io_device_checks()
        self._devices.clear()
        if not nvme_available():
            self._set_runtime_text(self.status, "nvme-cli ist nicht installiert. Bitte das Paket nvme-cli installieren.")
            self._set_device_actions_enabled(False)
            return
        devices = list_nvme_devices()
        for index, device in enumerate(devices):
            self._devices[device.namespace_path] = device
            label = self._device_label(device)
            self.device_box.addItem(label, userData=device.namespace_path)
            checkbox = QCheckBox(label)
            checkbox.setChecked(index == 0)
            checkbox.toggled.connect(self._update_select_all_checkbox)
            self._io_drive_checks[device.namespace_path] = checkbox
            self.io_drive_layout.addWidget(checkbox)
        self._update_select_all_checkbox()
        if devices:
            self._set_runtime_text(self.status, "{count} NVMe-Laufwerk(e) gefunden.", count=len(devices))
            self._set_device_actions_enabled(True)
        else:
            self._set_runtime_text(self.status, "Keine NVMe-Laufwerke gefunden.")
            self._set_device_actions_enabled(False)

    def _clear_io_device_checks(self) -> None:
        self._io_drive_checks.clear()
        while self.io_drive_layout.count():
            item = self.io_drive_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

    def _select_all_io_devices(self, checked: bool) -> None:
        for checkbox in self._io_drive_checks.values():
            blocker = QSignalBlocker(checkbox)
            checkbox.setChecked(checked)
            del blocker

    def _update_select_all_checkbox(self) -> None:
        checks = list(self._io_drive_checks.values())
        blocker = QSignalBlocker(self.select_all_nvme)
        self.select_all_nvme.setChecked(bool(checks) and all(item.isChecked() for item in checks))
        del blocker

    def _selected_io_devices(self) -> list[NvmeDevice]:
        return [
            self._devices[path]
            for path, checkbox in self._io_drive_checks.items()
            if checkbox.isChecked() and path in self._devices
        ]

    @staticmethod
    def _device_label(device: NvmeDevice) -> str:
        parts = [device.namespace_path]
        if device.model:
            parts.append(device.model)
            if "ns204i" in device.model.lower():
                parts.append("RAID 1 · Lesetest des logischen Volumes")
        if device.serial:
            parts.append(f"SN {device.serial}")
        if device.firmware:
            parts.append(f"FW {device.firmware}")
        return " – ".join(parts)

    def _selected_controllers(self) -> list[NvmeDevice]:
        controllers = {}
        for device in self._selected_io_devices():
            controllers.setdefault(device.controller_path or device.namespace_path, device)
        if not controllers:
            self._show_no_io_device_selected()
        return list(controllers.values())

    @staticmethod
    def _run_for_devices(devices, action):
        results = []
        for device in devices:
            try:
                value = action(device.namespace_path)
            except (RuntimeError, OSError, ValueError, subprocess.SubprocessError) as error:
                value = error
            results.append((device, value))
        return results

    def _read_health(self) -> None:
        devices = self._selected_controllers()
        if not devices:
            return
        self._set_runtime_text(self.status, "NVMe-Gesundheitsdaten werden gelesen …")
        self._set_device_actions_enabled(False)
        self._run_worker(
            lambda: self._run_for_devices(devices, lambda path: read_nvme_smart(path, run=self._nvme_run)),
            self._show_health_batch,
        )

    def _show_health_batch(self, results) -> None:
        self._last_health = None
        sections = []
        for device, value in results:
            if isinstance(value, NvmeHealth):
                if len(results) == 1:
                    self._last_health = value
                    self._last_health_device = device
                sections.append(self._health_text(value, device))
            else:
                sections.append(f"{self._device_label(device)}: {value}")
        self.details.setPlainText("\n\n".join(sections))
        if all(isinstance(value, NvmeHealth) for _, value in results):
            self._set_runtime_text(self.status, "NVMe-Gesundheitsdaten aktualisiert.")
        else:
            self._set_runtime_text(self.status, "NVMe-Gesundheitsdaten unvollständig. Details prüfen.")

    def _start_self_test(self) -> None:
        devices = self._selected_controllers()
        if not devices:
            return
        device = ", ".join(item.namespace_path for item in devices)
        test_type = self.self_test_box.currentData() or "short"
        test_name = language_manager.tr("kurzen" if test_type == "short" else "erweiterten")
        answer = QMessageBox.question(
            self,
            language_manager.tr("NVMe-Selbsttest starten"),
            language_manager.tr(
                "Soll der {test} NVMe-Selbsttest auf {device} gestartet werden? "
                "Der Test ist nicht destruktiv.", test=test_name, device=device
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._set_runtime_text(self.status, "NVMe-Selbsttest wird gestartet …")
        self._set_device_actions_enabled(False)
        self._run_worker(
            lambda: self._run_for_devices(
                devices, lambda path: start_nvme_self_test(path, test_type, run=self._nvme_run)
            ),
            self._self_test_batch_started,
        )

    def _read_self_test_log(self) -> None:
        """Read a previous or currently running test without starting another."""
        device = self._selected_device()
        if not device:
            return
        self._set_runtime_text(self.status, "NVMe-Selbsttest-Protokoll wird gelesen …")
        self._set_runtime_text(self.result, "⌛ NVMe-Selbsttest-Protokoll wird gelesen …")
        self.result.setStyleSheet("color: #ffb52e; font-size: 14px; font-weight: bold; padding: 4px;")
        self.self_test_progress.setRange(0, 0)
        self.self_test_progress.setVisible(True)
        self._set_device_actions_enabled(False)
        self._run_worker(
            lambda: read_nvme_self_test_status(device, run=self._nvme_run),
            self._show_self_test_status,
        )

    def _run_worker(
        self,
        action: Callable[[], object],
        on_success: Callable[[object], None],
        show_failure: bool = True,
    ) -> bool:
        # Nur ein Worker gleichzeitig: alle teilen sich die RootBroker-Sitzung.
        if self._worker is not None:
            return False
        worker = _NvmeWorker(action, self)
        self._worker = worker
        worker.completed.connect(on_success)
        worker.failed.connect(lambda message: self._worker_failed(message, show_failure))
        connect_finished(worker, self._worker_finished)
        worker.start()
        return True

    def _render_health_details(self, health: NvmeHealth, device: NvmeDevice) -> None:
        self.details.setPlainText(self._health_text(health, device))

    @staticmethod
    def _health_text(health: NvmeHealth, device: NvmeDevice) -> str:
        if health.critical_warning is None:
            warning = language_manager.tr("UNBEKANNT")
        elif health.critical_warning == 0:
            warning = language_manager.tr("Keine")
        else:
            warning = str(health.critical_warning)
        if health.healthy is None:
            status_text = language_manager.tr("UNBEKANNT")
        elif health.healthy:
            status_text = language_manager.tr("OK")
        else:
            status_text = language_manager.tr("WARNUNG")
        lines = [
            language_manager.tr("NVMe-Gerät: {device}", device=health.device),
            language_manager.tr("Modell: {value}", value=device.model or "–"),
            language_manager.tr("Seriennummer: {value}", value=device.serial or "–"),
            language_manager.tr("Firmware: {value}", value=device.firmware or "–"),
            language_manager.tr("Status: {status}", status=status_text),
            language_manager.tr("Kritische Warnungen: {value}", value=warning),
            language_manager.tr("Temperatur: {value}", value=_unit(health.temperature_c, "°C")),
            language_manager.tr("Verfügbarer Reserveplatz: {value}", value=_unit(health.available_spare, "%")),
            language_manager.tr("Verschleiß: {value}", value=_unit(health.percentage_used, "%")),
            language_manager.tr("Betriebsstunden: {value}", value=_number(health.power_on_hours)),
            language_manager.tr("Unsichere Abschaltungen: {value}", value=_number(health.unsafe_shutdowns)),
            language_manager.tr("Medienfehler: {value}", value=_number(health.media_errors)),
            language_manager.tr("Fehlerlog-Einträge: {value}", value=_number(health.error_log_entries)),
            language_manager.tr("Gelesene Dateneinheiten: {value}", value=_number(health.data_units_read)),
            language_manager.tr("Geschriebene Dateneinheiten: {value}", value=_number(health.data_units_written)),
        ]
        return "\n".join(lines)

    def _self_test_batch_started(self, results) -> None:
        self._self_test_started_at = datetime.now()
        self._batch_pending = []
        self._batch_results = {}
        for device, value in results:
            if value is None or is_self_test_in_progress_error(str(value)):
                self._batch_pending.append(device)
            else:
                self._batch_results[device] = value
        if self._batch_pending:
            self._set_self_test_active(None)
        else:
            self._finish_self_test_batch()

    def _poll_self_test_status(self) -> None:
        if self._worker is not None or not self._self_test_active:
            return
        if self._batch_pending:
            devices = list(self._batch_pending)
            self._run_worker(
                lambda: self._run_for_devices(
                    devices, lambda path: read_nvme_self_test_status(path, run=self._nvme_run)
                ),
                self._show_self_test_batch_status,
                show_failure=False,
            )
            return
        device = self._selected_device()
        if device:
            self._run_worker(
                lambda: read_nvme_self_test_status(device, run=self._nvme_run),
                self._show_self_test_status,
                show_failure=False,
            )

    def _show_self_test_batch_status(self, results) -> None:
        progress = []
        for device, value in results:
            if isinstance(value, NvmeSelfTestStatus) and value.active:
                progress.append(value.completion_percent)
            elif isinstance(value, Exception) and is_self_test_in_progress_error(str(value)):
                progress.append(None)
            else:
                self._batch_pending.remove(device)
                self._batch_results[device] = value
        if self._batch_pending:
            self._set_self_test_active(None if None in progress else min(progress))
        else:
            self._finish_self_test_batch()

    def _finish_self_test_batch(self) -> None:
        self._self_test_active = False
        self._status_timer.stop()
        self.self_test_progress.setVisible(False)
        tr = language_manager.tr
        rows = []
        failed = incomplete = False
        for device, value in self._batch_results.items():
            if isinstance(value, NvmeSelfTestUnsupported):
                label, detail = tr("Nicht unterstützt"), str(value)
                incomplete = True
            elif isinstance(value, Exception):
                label, detail = tr("Nicht auswertbar"), str(value)
                incomplete = True
            else:
                label = tr("BESTANDEN") if value.passed is True else (
                    tr("FEHLGESCHLAGEN") if value.passed is False else tr("Nicht auswertbar")
                )
                detail = value.raw_log
                failed |= value.passed is False
                incomplete |= value.passed is None
            rows.append((self._device_label(device), label, detail))
        state = STATUS_FAILED if failed else STATUS_WARNING if incomplete else STATUS_PASSED
        summary_key = "NVMe-Selbsttest fehlgeschlagen." if failed else (
            "NVMe-Selbsttest nicht vollständig auswertbar." if incomplete else "NVMe-Selbsttest bestanden."
        )
        self._set_runtime_text(self.result, summary_key)
        self._set_runtime_text(self.status, summary_key)
        self.result.setStyleSheet("color: " + {
            STATUS_FAILED: "#ff6257", STATUS_WARNING: "#ffb52e", STATUS_PASSED: "#39d353"
        }[state] + "; font-weight: bold;")
        self.details.setPlainText("\n\n".join(f"{device} — {label}\n{detail}" for device, label, detail in rows))
        report = Report(test="nvme-selbsttest", title=tr("NVMe – Geräteselbsttest"), status=state,
                        summary=tr(summary_key), started=self._self_test_started_at, finished=datetime.now())
        report.add_section(tr("Einzelergebnisse"), "table",
                           header=[tr("Gerät"), tr("Status"), tr("Details")], rows=rows)
        self.report_bar.publish(report)

    def _show_self_test_status(self, value: object) -> None:
        if not isinstance(value, NvmeSelfTestStatus):
            return
        self._render_self_test_log(value)
        if value.active:
            self._set_self_test_active(value.completion_percent)
        else:
            self._self_test_active = False
            self._status_timer.stop()
            self.self_test_progress.setVisible(False)
            self._show_self_test_result(value)
            self._write_self_test_report(value)

    def _render_self_test_log(self, status: NvmeSelfTestStatus) -> None:
        """Show a visible, durable result instead of only changing a label."""
        device = self._selected_device()
        lines = [
            language_manager.tr("NVMe-Selbsttest-Protokoll"),
            language_manager.tr("Gerät: {device}", device=device),
            language_manager.tr(
                "Gelesen: {timestamp}",
                timestamp=datetime.now().astimezone().strftime("%Y-%m-%d %H:%M:%S %Z"),
            ),
            "",
        ]
        if status.active:
            lines.append(language_manager.tr("Aktueller Selbsttest: läuft"))
            if status.completion_percent is None:
                lines.append(language_manager.tr("Fortschritt: vom Laufwerk nicht gemeldet"))
            else:
                lines.append(
                    language_manager.tr(
                        "Fortschritt: {progress}%", progress=status.completion_percent
                    )
                )
        else:
            lines.append(language_manager.tr("Aktueller Selbsttest: keiner"))

        if status.passed is True:
            lines.append(language_manager.tr("Letztes Ergebnis: BESTANDEN (Code 0)"))
        elif status.passed is False:
            lines.append(
                language_manager.tr(
                    "Letztes Ergebnis: FEHLGESCHLAGEN (Code {code})",
                    code=status.result_code,
                )
            )
        else:
            lines.append(language_manager.tr("Letztes Ergebnis: nicht vorhanden oder nicht auswertbar"))
        lines.extend(
            [
                "",
                language_manager.tr("Vollständige Protokolldaten (nvme-cli):"),
                status.raw_log or language_manager.tr("Keine Protokolldaten geliefert."),
            ]
        )
        self.details.setPlainText("\n".join(lines))

    def _start_benchmark(self) -> None:
        """Start a timed, raw-device NVMe read benchmark."""
        if self._self_test_active:
            QMessageBox.information(
                self,
                language_manager.tr("NVMe-Selbsttest läuft"),
                language_manager.tr(
                    "Während eines NVMe-Selbsttests kann kein zusätzlicher Lese-Test gestartet werden."
                ),
            )
            return
        devices = self._selected_io_devices()
        if not devices:
            self._show_no_io_device_selected()
            return
        if not self._fio_available():
            return
        rw = str(self.benchmark_mode.currentData() or "read")
        self._io_params = [(language_manager.tr("Test"), language_manager.tr("NVMe-Lese-Benchmark")),
                           (language_manager.tr("Modus"), self.benchmark_mode.currentText()),
                           (language_manager.tr("Dauer (geplant)"), f"{self.benchmark_duration.value()} s")]
        self._io_params += [(d.namespace_path, self._device_label(d)) for d in devices]
        self._start_io_runner(
            FioNvmeReadBenchmarkRunner(
                TestParameters(duration_seconds=self.benchmark_duration.value()),
                [device.namespace_path for device in devices],
                rw=rw,
                block_size="1m" if rw == "read" else "4k",
                io_depth=32,
                use_pkexec=True,
            ),
            "NVMe-Lese-Benchmark läuft …",
            timed=True,
        )

    def _start_full_read(self) -> None:
        """Read every namespace block once; the dedicated runner never writes."""
        if self._self_test_active:
            QMessageBox.information(
                self,
                language_manager.tr("NVMe-Selbsttest läuft"),
                language_manager.tr(
                    "Während eines NVMe-Selbsttests kann kein zusätzlicher Lese-Test gestartet werden."
                ),
            )
            return
        devices = self._selected_io_devices()
        if not devices:
            self._show_no_io_device_selected()
            return
        if not self._fio_available():
            return
        paths = ", ".join(device.namespace_path for device in devices)
        answer = QMessageBox.question(
            self,
            language_manager.tr("Vollständigen NVMe-Lese-Test starten"),
            language_manager.tr(
                "Der vollständige Lese-Test liest jeden Block der ausgewählten Laufwerke ({count}): {devices}. Er schreibt keine Daten, kann aber mehrere Stunden dauern. Fortfahren?",
                count=len(devices),
                devices=paths,
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        self._io_params = [(language_manager.tr("Test"), language_manager.tr("Vollständiger NVMe-Lese-Test"))]
        self._io_params += [(d.namespace_path, self._device_label(d)) for d in devices]
        self._start_io_runner(
            FioNvmeFullReadRunner(
                TestParameters(duration_seconds=0),
                [device.namespace_path for device in devices],
                block_size="1m",
                io_depth=32,
                use_pkexec=True,
                total_bytes=sum(device.size_bytes for device in devices),
                device_sizes={d.namespace_path: d.size_bytes for d in devices},
            ),
            "Vollständiger NVMe-Lese-Test läuft – alle Blöcke werden gelesen …",
            timed=True,
        )

    def _show_no_io_device_selected(self) -> None:
        QMessageBox.warning(
            self,
            language_manager.tr("Kein NVMe-Laufwerk ausgewählt"),
            language_manager.tr("Bitte mindestens ein NVMe-Ziellaufwerk auswählen."),
        )

    def _fio_available(self) -> bool:
        if shutil.which("fio"):
            return True
        QMessageBox.warning(
            self,
            language_manager.tr("Werkzeug nicht installiert"),
            language_manager.tr("Für NVMe-Lesetests wird das Paket fio benötigt."),
        )
        return False

    def _start_io_runner(self, runner: BaseTestRunner, status: str, timed: bool) -> None:
        try:
            runner.start()
        except Exception as exc:  # pragma: no cover - system and polkit dependent
            self._set_runtime_text(self.io_result, "✗ NVMe-Lese-Test konnte nicht gestartet werden")
            self.io_result.setStyleSheet("color: #ff6257; font-size: 14px; font-weight: bold; padding: 4px;")
            self._set_raw_text(self.io_status, str(exc))
            return
        self._io_runner = runner
        self._io_timed = timed
        self._io_started_at = datetime.now()
        self._io_status_text = status
        self._io_waiting_for_auth = not getattr(runner, "authorized", True)
        self._set_runtime_text(self.io_result, "⌛ NVMe-Lese-Test läuft")
        self.io_result.setStyleSheet("color: #ffb52e; font-size: 14px; font-weight: bold; padding: 4px;")
        self._set_runtime_text(self.io_status, status)
        self.io_progress.setVisible(True)
        if timed:
            self.io_progress.setRange(0, 100)
            self.io_progress.setValue(0)
        else:
            self.io_progress.setRange(0, 0)
        self._set_io_actions_enabled(False)
        self.stop_io_btn.setEnabled(True)
        self.scan_btn.setEnabled(False)
        self.device_box.setEnabled(False)
        self._io_timer.start()

    def _stop_io_test(self) -> None:
        if self._io_runner:
            self._io_runner.stop(aborted=True)
        self._finish_io_test(aborted=True)

    def _poll_io_test(self) -> None:
        runner = self._io_runner
        if runner is None:
            self._io_timer.stop()
            return
        if not getattr(runner, "authorized", True):
            if runner.is_running():
                self._set_runtime_text(self.io_result, "🔑 Warte auf Passwort-Eingabe …")
                self.io_result.setStyleSheet("color: #ffb52e; font-size: 14px; font-weight: bold; padding: 4px;")
                self._set_runtime_text(
                    self.io_status, "Der Lese-Test startet nach der Autorisierung."
                )
                self.io_progress.setRange(0, 0)
                return
        elif self._io_waiting_for_auth:
            self._io_waiting_for_auth = False
            self._set_runtime_text(self.io_result, "⌛ NVMe-Lese-Test läuft")
            self.io_result.setStyleSheet("color: #ffb52e; font-size: 14px; font-weight: bold; padding: 4px;")
            self._set_runtime_text(self.io_status, self._io_status_text)
            if self._io_timed:
                self.io_progress.setRange(0, 100)
                self.io_progress.setValue(0)
        if self._io_timed:
            progress = min(99, int(runner.progress() * 100)) if runner.is_running() else 100
            self.io_progress.setValue(progress)
            self._set_runtime_text(self.io_status, "Fortschritt: {progress}%", progress=progress)
        if not runner.is_running() and runner.get_result() is not None:
            self._finish_io_test()

    def _show_aborted_io_result(self, result) -> None:
        """Bewertet einen manuell beendeten Lese-Test anhand der bis dahin gesammelten Ausgabe."""
        if result is None:
            self._set_runtime_text(self.io_result, "? NVMe-Lese-Test abgebrochen")
            self.io_result.setStyleSheet("color: #ffb52e; font-size: 14px; font-weight: bold; padding: 4px;")
            self._set_runtime_text(self.io_status, "Lese-Test wurde manuell beendet.")
            return
        seconds = float(getattr(result, "duration_actual", 0.0) or 0.0)
        if result.passed:
            self._set_runtime_text(
                self.io_result,
                "✓ NVMe-Lese-Test ABGEBROCHEN – bis zum Abbruch keine Fehler erkannt ({seconds:.0f}s)",
                seconds=seconds,
            )
            self.io_result.setStyleSheet("color: #39d353; font-size: 14px; font-weight: bold; padding: 4px;")
            self._set_runtime_text(self.io_status, "Lese-Test wurde manuell beendet.")
            return
        self._set_runtime_text(
            self.io_result,
            "✗ NVMe-Lese-Test ABGEBROCHEN – {count} Problem(e) bis zum Abbruch erkannt",
            count=len(result.errors),
        )
        self.io_result.setStyleSheet("color: #ff6257; font-size: 14px; font-weight: bold; padding: 4px;")
        if result.errors:
            self._set_raw_text(self.io_status, "\n".join(result.errors))
        else:
            self._set_runtime_text(self.io_status, "Unbekannter Lese-Fehler.")

    def _finish_io_test(self, aborted: bool = False) -> None:
        runner = self._io_runner
        if runner is None:
            return
        self._io_timer.stop()
        result = runner.get_result()
        self._io_runner = None
        if aborted or getattr(runner, "authorized", True):
            self._write_io_report(runner, result, aborted)
        self.io_progress.setVisible(False)
        self._set_io_actions_enabled(self.device_box.count() > 0)
        self.stop_io_btn.setEnabled(False)
        self.scan_btn.setEnabled(True)
        self.device_box.setEnabled(True)
        if aborted:
            self._show_aborted_io_result(result)
            return
        if not getattr(runner, "authorized", True):
            self._set_runtime_text(self.io_result, "? NVMe-Lese-Test nicht gestartet")
            self.io_result.setStyleSheet("color: #ffb52e; font-size: 14px; font-weight: bold; padding: 4px;")
            self._set_runtime_text(self.io_status, "Die Passwort-Eingabe wurde abgebrochen oder abgelehnt.")
            return
        if result is None:
            self._set_runtime_text(self.io_result, "✗ NVMe-Lese-Test ohne Ergebnis beendet")
            self.io_result.setStyleSheet("color: #ff6257; font-size: 14px; font-weight: bold; padding: 4px;")
            return
        if not result.passed:
            self._set_runtime_text(self.io_result, "✗ NVMe-Lese-Test FEHLGESCHLAGEN")
            self.io_result.setStyleSheet("color: #ff6257; font-size: 14px; font-weight: bold; padding: 4px;")
            if result.errors:
                self._set_raw_text(self.io_status, "\n".join(result.errors))
            else:
                self._set_runtime_text(self.io_status, "Unbekannter Lese-Fehler.")
            return
        if isinstance(runner, FioNvmeReadBenchmarkRunner):
            summary = runner.summary()
            if summary:
                self._set_runtime_text(
                    self.io_result,
                    "✓ NVMe-Lese-Benchmark BESTANDEN – {throughput:.1f} MiB/s | {iops:.0f} IOPS | Ø-Latenz: {latency:.3f} ms",
                    throughput=summary["throughput_mib_s"],
                    iops=summary["iops"],
                    latency=summary["latency_ms"],
                )
                per_device = []
                for item in runner.device_summaries():
                    per_device.append(
                        f"{item['device']}: {float(item['throughput_mib_s']):.1f} MiB/s | "
                        f"{float(item['iops']):.0f} IOPS | "
                        f"{float(item['latency_ms']):.3f} ms"
                    )
                self._set_raw_text(self.io_status, "\n".join(per_device))
            else:
                self._set_runtime_text(self.io_result, "✓ NVMe-Lese-Benchmark BESTANDEN")
                self._set_runtime_text(self.io_status, "Keine Lese-Fehler erkannt.")
        else:
            self._set_runtime_text(self.io_result, "✓ Vollständiger NVMe-Lese-Test BESTANDEN")
            self._set_runtime_text(
                self.io_status,
                "Keine Lese-Fehler auf {count} Laufwerk(en) erkannt.",
                count=len(getattr(runner, "devices", [])),
            )
        self.io_result.setStyleSheet("color: #39d353; font-size: 14px; font-weight: bold; padding: 4px;")

    def _write_io_report(self, runner: BaseTestRunner, result, aborted: bool) -> None:
        tr = language_manager.tr
        report = runner_report("nvme-lesetest", tr("NVMe – Lesetest (fio)"), result, started=self._io_started_at,
                               parameters=self._io_params, log_text=self.details.toPlainText(), cancelled=aborted)
        if isinstance(runner, FioNvmeReadBenchmarkRunner) and result is not None:
            rows = [[item["device"], f"{float(item['throughput_mib_s']):.1f}", f"{float(item['iops']):.0f}",
                     f"{float(item['latency_ms']):.3f}"] for item in runner.device_summaries()]
            if rows:
                report.add_section(tr("Durchsatz je Laufwerk"), "table", rows,
                                   header=[tr("Laufwerk"), "MiB/s", "IOPS", tr("Ø-Latenz (ms)")])
        if self._last_health is not None:
            report.add_section(tr("Gesundheitsdaten ({device})", device=self._last_health.device), "text",
                               text=self._health_text(self._last_health, self._last_health_device))
        self.report_bar.publish(report)

    def _write_self_test_report(self, status: NvmeSelfTestStatus) -> None:
        tr = language_manager.tr
        device = self._selected_device_info()
        if status.passed is True:
            state, summary = STATUS_PASSED, tr("NVMe-Selbsttest bestanden.")
        elif status.passed is False:
            state, summary = STATUS_FAILED, tr("NVMe-Selbsttest fehlgeschlagen (Code {code}).", code=status.result_code)
        else:
            state, summary = STATUS_WARNING, tr("Selbsttest abgeschlossen, Ergebnis nicht auswertbar.")
        report = Report(test="nvme-selbsttest", title=tr("NVMe – Geräteselbsttest"), status=state, summary=summary,
                        started=self._self_test_started_at, finished=datetime.now(),
                        parameters=[(tr("Gerät"), device.namespace_path or self._selected_device()),
                                    (tr("Modell"), device.model or "–"), (tr("Seriennummer"), device.serial or "–"),
                                    (tr("Firmware"), device.firmware or "–")])
        if self._last_health is not None:
            report.add_section(tr("Gesundheitsdaten ({device})", device=self._last_health.device), "text",
                               text=self._health_text(self._last_health, self._last_health_device))
        report.raw_output = status.raw_log
        self.report_bar.publish(report)

    def _worker_finished(self, worker=None) -> None:
        # Einziger Ort für Referenzfreigabe und Re-Enable (Thread ist hier beendet).
        if release_worker(self, "_worker", worker):
            self._set_device_actions_enabled(self.device_box.count() > 0)

    def _worker_failed(self, error: Exception | str, show_failure: bool = True) -> None:
        message = str(error)
        if isinstance(error, NvmeSelfTestUnsupported) and not self._self_test_active:
            self.self_test_progress.setVisible(False)
            self._set_runtime_text(self.result, "NVMe-Selbsttestfunktion nicht unterstützt")
            self._set_runtime_text(self.status, "Der Controller unterstützt diesen Selbsttestbefehl nicht.")
            self.result.setStyleSheet("color: #ffb52e; font-size: 14px; font-weight: bold; padding: 4px;")
            return
        if not self._self_test_active:
            self.self_test_progress.setVisible(False)
        if is_self_test_in_progress_error(message):
            self._set_self_test_active(None)
            return
        if not show_failure and self._self_test_active:
            # Some bridge/controller combinations do not expose a readable
            # in-progress log.  The test itself remains active; never turn
            # that into a red failure result just because polling failed.
            self._status_timer.stop()
            self._set_runtime_text(
                self.status,
                "NVMe-Selbsttest läuft. Der Fortschritt kann von diesem Laufwerk derzeit nicht abgefragt werden.",
            )
            self._set_runtime_text(self.result, "⌛ NVMe-Selbsttest läuft")
            self.result.setStyleSheet("color: #ffb52e; font-size: 14px; font-weight: bold; padding: 4px;")
            return
        self._set_runtime_text(self.status, "NVMe-Aktion fehlgeschlagen.")
        self._set_runtime_text(self.result, "✗ NVMe-Aktion fehlgeschlagen")
        self.result.setStyleSheet("color: #ff6257; font-size: 14px; font-weight: bold; padding: 4px;")
        if show_failure:
            QMessageBox.warning(self, language_manager.tr("NVMe-Aktion fehlgeschlagen"), message)

    def _set_self_test_active(self, completion_percent: Optional[int]) -> None:
        self._self_test_active = True
        self.self_test_progress.setVisible(True)
        if completion_percent is None:
            self.self_test_progress.setRange(0, 0)
            self._set_runtime_text(
                self.status,
                "NVMe-Selbsttest läuft – Fortschritt wird vom Laufwerk nicht gemeldet. "
                "Start weiterer Selbsttests ist gesperrt.",
            )
        else:
            self.self_test_progress.setRange(0, 100)
            self.self_test_progress.setValue(completion_percent)
            self._set_runtime_text(
                self.status,
                "NVMe-Selbsttest läuft – Fortschritt: {progress}%. "
                "Start weiterer Selbsttests ist gesperrt.",
                progress=completion_percent,
            )
        self._set_runtime_text(self.result, "⌛ NVMe-Selbsttest läuft")
        self.result.setStyleSheet("color: #ffb52e; font-size: 14px; font-weight: bold; padding: 4px;")
        if not self._status_timer.isActive():
            self._status_timer.start()
        self._set_device_actions_enabled(self.device_box.count() > 0)

    def _selected_device(self) -> str:
        return str(self.device_box.currentData() or "")

    def _selected_device_info(self) -> NvmeDevice:
        device = self._devices.get(self._selected_device())
        return device or NvmeDevice("", "", "", "", "", 0)

    def _show_self_test_result(self, status: NvmeSelfTestStatus) -> None:
        if status.passed is True:
            self._set_runtime_text(self.status, "NVMe-Selbsttest bestanden.")
            self._set_runtime_text(self.result, "✓ NVMe-Selbsttest BESTANDEN")
            self.result.setStyleSheet("color: #39d353; font-size: 14px; font-weight: bold; padding: 4px;")
        elif status.passed is False:
            self._set_runtime_text(self.status, "NVMe-Selbsttest fehlgeschlagen.")
            self._set_runtime_text(
                self.result,
                "✗ NVMe-Selbsttest FEHLGESCHLAGEN (Code {code})",
                code=status.result_code,
            )
            self.result.setStyleSheet("color: #ff6257; font-size: 14px; font-weight: bold; padding: 4px;")
        else:
            self._set_runtime_text(
                self.status,
                "NVMe-Selbsttest abgeschlossen. Das Laufwerk liefert kein auswertbares Ergebnisprotokoll.",
            )
            self._set_runtime_text(
                self.result,
                "? NVMe-Selbsttest abgeschlossen – Ergebnis nicht verfügbar",
            )
            self.result.setStyleSheet("color: #ffb52e; font-size: 14px; font-weight: bold; padding: 4px;")

    def _nvme_run(self, command, **kwargs):
        """nvme-cli direkt als root oder über eine gemeinsame Root-Sitzung."""
        if privilege.is_root() or privilege.tool() is None:
            return run_nvme_local(command, **kwargs)
        if self._nvme_session is None:
            self._nvme_session = RootBroker(reason=language_manager.tr("NVMe-Informationen lesen"))
        return self._nvme_session.run(command, **kwargs)

    def close_privileged_session(self) -> None:
        if self._nvme_session is not None:
            self._nvme_session.close()
            self._nvme_session = None

    def _set_device_actions_enabled(self, enabled: bool) -> None:
        self.health_btn.setEnabled(enabled)
        self.self_test_btn.setEnabled(enabled and not self._self_test_active)
        self.scan_btn.setEnabled(self._worker is None and not self._self_test_active)
        self.device_box.setEnabled(enabled and not self._self_test_active)
        self.self_test_log_btn.setEnabled(enabled and not self._batch_pending)
        self.self_test_box.setEnabled(enabled and not self._self_test_active)
        if self._io_runner is None:
            self._set_io_actions_enabled(enabled)

    def _set_io_actions_enabled(self, enabled: bool) -> None:
        self.select_all_nvme.setEnabled(enabled)
        for checkbox in self._io_drive_checks.values():
            checkbox.setEnabled(enabled)
        self.benchmark_mode.setEnabled(enabled)
        self.benchmark_duration.setEnabled(enabled)
        self.benchmark_btn.setEnabled(enabled)
        self.full_read_btn.setEnabled(enabled)


def _number(value: Optional[int]) -> str:
    return "–" if value is None else f"{value:,}"


def _unit(value: Optional[int], suffix: str) -> str:
    return "–" if value is None else f"{value}{suffix}"
