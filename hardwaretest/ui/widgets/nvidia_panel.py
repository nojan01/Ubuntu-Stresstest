"""NVIDIA GPU inventory and optional DCGM diagnostics UI."""

from __future__ import annotations

from datetime import datetime
from pathlib import Path
from typing import Optional

from PySide6.QtCore import QSignalBlocker, QThread, QTimer, Signal
from PySide6.QtGui import QTextCursor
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
    QScrollArea,
    QSpinBox,
    QTextEdit,
    QVBoxLayout,
    QWidget,
)

from hardwaretest.core import nvidia_report, privilege
from hardwaretest.core.report import STATUS_CANCELLED, STATUS_INFO, STATUS_WARNING
from hardwaretest.core.nvidia import (
    LinuxNvidiaStatus,
    NvidiaGpu,
    inspect_linux_nvidia,
    list_nvidia_gpus,
)
from hardwaretest.core.test_runner import TestParameters
from hardwaretest.tests.nvidia_runner import (
    DcgmDiagnosticRunner,
    GpuStressRunner,
    cuda_driver_available,
    dcgmi_available,
    failed_checks,
)
from hardwaretest.ui.i18n import language_manager
from hardwaretest.ui.report_browser import open_html_report
from hardwaretest.ui.widgets.video_codec_panel import VideoCodecPanel
from hardwaretest.ui.widgets.report_bar import ReportBar, runner_report
from hardwaretest.ui.widgets.worker_lifecycle import connect_finished, release_worker


class _GpuScanWorker(QThread):
    completed = Signal(object)
    failed = Signal(str)

    def run(self) -> None:
        try:
            self.completed.emit(list_nvidia_gpus())
        except Exception as exc:  # pragma: no cover - driver dependent
            self.failed.emit(str(exc))


class _GpuTelemetryWorker(QThread):
    completed = Signal(object)
    failed = Signal(str)

    def run(self) -> None:
        try:
            self.completed.emit(list_nvidia_gpus())
        except Exception as exc:  # pragma: no cover - driver dependent
            self.failed.emit(str(exc))


class _GpuSpecsWorker(QThread):
    completed = Signal(object)

    def __init__(self, indices: Optional[list[int]], parent=None) -> None:
        super().__init__(parent)
        self._indices = indices

    def run(self) -> None:
        errors: list[str] = []
        try:
            specs = nvidia_report.collect_gpu_specs(self._indices, errors=errors)
        except Exception as exc:  # pragma: no cover - driver dependent
            specs, errors = [], [str(exc)]
        self.completed.emit((specs, errors))


class _DcgmStartWorker(QThread):
    completed = Signal()
    failed = Signal(str)

    def __init__(self, runner, parent=None) -> None:
        super().__init__(parent)
        self.runner = runner

    def run(self) -> None:
        try:
            self.runner.start()
        except Exception as exc:
            self.failed.emit(str(exc))
        else:
            self.completed.emit()
            # PR_SET_PDEATHSIG is bound to this thread.
            self.runner.wait_finished()


class _DcgmStopWorker(QThread):
    completed = Signal()
    failed = Signal(str)

    def __init__(self, runner, parent=None) -> None:
        super().__init__(parent)
        self.runner = runner

    def run(self) -> None:
        try:
            self.runner.stop(aborted=True)
        except Exception as exc:
            self.failed.emit(str(exc))
        else:
            self.completed.emit()


class NvidiaPanel(QWidget):
    def __init__(self, parent: Optional[QWidget] = None) -> None:
        super().__init__(parent)
        self._gpus: list[NvidiaGpu] = []
        self._gpu_checks: dict[int, QCheckBox] = {}
        self._scan_worker: Optional[_GpuScanWorker] = None
        self._telemetry_worker: Optional[_GpuTelemetryWorker] = None
        self._monitoring = False
        self._runner: Optional[DcgmDiagnosticRunner] = None
        self._dcgm_start_worker: Optional[_DcgmStartWorker] = None
        self._dcgm_stop_worker: Optional[_DcgmStopWorker] = None
        self._dcgm_start_cancelled = False
        self._dcgm_start_pending = False
        self._linux_status: Optional[LinuxNvidiaStatus] = None
        self._specs_worker: Optional[_GpuSpecsWorker] = None
        self._diag_specs: Optional[list[dict[str, str]]] = None
        self._diag_spec_errors: list[str] = []
        self._diag_meta: dict[str, object] = {}
        self._last_html: Optional[Path] = None
        self._stress_started_at: Optional[datetime] = None
        self._stress_parameters: list[tuple[str, str]] = []

        self.hint = QLabel(
            "nvidia-smi liefert Inventar- und Gesundheitsdaten. Der GPU-Lasttest läuft auf jeder "
            "NVIDIA-GPU ab Turing; NVIDIA DCGM führt optional weitere Diagnosen aus."
        )
        self.hint.setWordWrap(True)
        self.hint.setStyleSheet("color: #bbbbbb; font-style: italic;")

        self.scan_btn = QPushButton("NVIDIA-GPUs suchen")
        self.linux_check_btn = QPushButton("Linux-Basisprüfung")
        self.datasheet_btn = QPushButton("GPU-Datenblatt (HTML)")
        self.datasheet_btn.setToolTip("Technische Daten aller NVIDIA-GPUs (nvidia-smi) als HTML-Bericht in ~/Downloads speichern und öffnen.")
        self.datasheet_btn.setEnabled(False)
        self.select_all = QCheckBox("Alle NVIDIA-GPUs auswählen")
        self.gpu_container = QWidget()
        self.gpu_layout = QVBoxLayout(self.gpu_container)
        self.gpu_layout.setContentsMargins(0, 0, 0, 0)
        self.inventory_status = QLabel("NVIDIA-GPUs werden gesucht …")
        self.inventory_status.setWordWrap(True)
        self.driver_result = QLabel("")
        self.driver_result.setWordWrap(True)
        self.install_hint = QLabel(
            "Installationsanleitung: /opt/hardwaretest/docs/NVIDIA_GPU.md"
        )
        self.install_hint.setWordWrap(True)
        self.install_hint.setStyleSheet("color: #88bbdd;")
        self.inventory = QTextEdit()
        self.inventory.setReadOnly(True)
        self.inventory.setMaximumHeight(190)
        self.inventory.setStyleSheet("font-family: monospace; font-size: 11px;")

        self.monitor_interval = QSpinBox()
        self.monitor_interval.setRange(1, 60)
        self.monitor_interval.setValue(2)
        self.monitor_interval.setSuffix(" s")
        self.monitor_start_btn = QPushButton("Liveüberwachung starten")
        self.monitor_stop_btn = QPushButton("Liveüberwachung stoppen")
        self.monitor_start_btn.setEnabled(False)
        self.monitor_stop_btn.setEnabled(False)
        self.monitor_status = QLabel("Liveüberwachung ist gestoppt.")
        self.monitor_status.setWordWrap(True)
        self.telemetry = QTextEdit()
        self.telemetry.setReadOnly(True)
        self.telemetry.setMaximumHeight(135)
        self.telemetry.setStyleSheet("font-family: monospace; font-size: 11px;")

        monitor_form = QFormLayout()
        monitor_form.addRow("Messintervall", self.monitor_interval)
        monitor_buttons = QHBoxLayout()
        monitor_buttons.addWidget(self.monitor_start_btn)
        monitor_buttons.addWidget(self.monitor_stop_btn)
        monitor_layout = QVBoxLayout()
        monitor_layout.addLayout(monitor_form)
        monitor_layout.addLayout(monitor_buttons)
        monitor_layout.addWidget(self.monitor_status)
        monitor_layout.addWidget(self.telemetry)
        monitor_group = QGroupBox("GPU-Liveüberwachung")
        monitor_group.setLayout(monitor_layout)

        select_layout = QVBoxLayout()
        select_layout.addWidget(self.select_all)
        select_layout.addWidget(self.gpu_container)
        select_group = QGroupBox("GPU-Auswahl")
        select_group.setLayout(select_layout)

        self.level_box = QComboBox()
        self.level_box.addItem("Stufe 1 – Schnelltest / Einsatzbereitschaft", userData=1)
        self.level_box.addItem("Stufe 2 – Mittel / PCIe und Speicher", userData=2)
        self.level_box.addItem("Stufe 3 – Lange Hardwarediagnose", userData=3)
        self.level_box.addItem("Stufe 4 – Erweiterte Langzeitdiagnose", userData=4)
        self.start_btn = QPushButton("DCGM-Diagnose starten")
        self.stop_btn = QPushButton("DCGM-Diagnose stoppen")
        self.stop_btn.setEnabled(False)
        self.report_bar = ReportBar()
        self.result = QLabel("")
        self.result.setWordWrap(True)
        self.progress = QProgressBar()
        self.progress.setVisible(False)
        self.diag_status = QLabel("")
        self.diag_status.setWordWrap(True)
        self.output = QTextEdit()
        self.output.setReadOnly(True)
        self.output.setStyleSheet("font-family: monospace; font-size: 11px;")

        self.stress_duration = QSpinBox()
        self.stress_duration.setRange(1, 1440)
        self.stress_duration.setValue(10)
        self.stress_duration.setSuffix(" min")
        self.stress_memory = QSpinBox()
        self.stress_memory.setRange(10, 95)
        self.stress_memory.setValue(80)
        self.stress_memory.setSuffix(" %")
        self.stress_start_btn = QPushButton("GPU-Lasttest starten")
        self.stress_stop_btn = QPushButton("GPU-Lasttest stoppen")
        self.stress_start_btn.setEnabled(False)
        self.stress_stop_btn.setEnabled(False)
        stress_form = QFormLayout()
        stress_form.addRow("Dauer", self.stress_duration)
        stress_form.addRow("Anteil des freien VRAM", self.stress_memory)
        stress_buttons = QHBoxLayout()
        stress_buttons.addWidget(self.stress_start_btn)
        stress_buttons.addWidget(self.stress_stop_btn)
        stress_layout = QVBoxLayout()
        stress_layout.addLayout(stress_form)
        stress_layout.addLayout(stress_buttons)
        stress_group = QGroupBox("GPU-Lasttest")
        stress_group.setLayout(stress_layout)

        diag_form = QFormLayout()
        diag_form.addRow("DCGM-Diagnosestufe", self.level_box)
        self.skip_p2p_box = QCheckBox("PCIe-Peer-to-Peer-Test überspringen (IOMMU/ACS aktiv, GPUs an verschiedenen Sockeln)")
        self.skip_p2p_box.setToolTip(
            "Der P2P-Teil des DCGM-pcie-Tests kopiert direkt zwischen zwei GPUs. Bei aktivem IOMMU/VT-d mit PCIe-ACS "
            "oder GPUs an verschiedenen CPU-Sockeln scheitert er mit „buffer mismatch“ (ID 86/87) – kein GPU-Defekt. "
            "Entspricht dcgmi diag -p pcie.test_p2p_on=false."
        )
        # Standardmaessig aus: mit iommu=pt (Live-ISO) funktioniert P2P auch auf Synergy;
        # nur bei "buffer mismatch" (ID 86/87) manuell setzen.
        self.skip_p2p_box.setChecked(False)
        diag_form.addRow("", self.skip_p2p_box)
        diag_buttons = QHBoxLayout()
        diag_buttons.addWidget(self.start_btn)
        diag_buttons.addWidget(self.stop_btn)
        diag_layout = QVBoxLayout()
        diag_layout.addLayout(diag_form)
        diag_layout.addLayout(diag_buttons)
        diag_group = QGroupBox("NVIDIA-DCGM-Diagnose")
        diag_group.setLayout(diag_layout)
        self.diag_group = diag_group
        # Ohne dcgmi gibt es nichts zu bedienen – Bereich ausblenden statt nur deaktivieren.
        diag_group.setVisible(dcgmi_available())

        result_layout = QVBoxLayout()
        result_layout.addWidget(self.result)
        result_layout.addWidget(self.progress)
        result_layout.addWidget(self.diag_status)
        result_layout.addWidget(self.report_bar)
        result_layout.addWidget(self.output)
        result_group = QGroupBox("Testergebnis")
        result_group.setLayout(result_layout)

        top = QHBoxLayout()
        top.addWidget(self.scan_btn)
        top.addWidget(self.linux_check_btn)
        top.addWidget(self.datasheet_btn)
        top.addWidget(self.inventory_status, 1)
        content = QWidget()
        layout = QVBoxLayout(content)
        layout.addWidget(self.hint)
        layout.addWidget(self.install_hint)
        layout.addLayout(top)
        layout.addWidget(self.driver_result)
        layout.addWidget(select_group)
        # DCGM is the main test; keep it and its result right below the GPU selection
        # so both are reachable without scrolling on small iLO consoles.
        layout.addWidget(diag_group)
        layout.addWidget(result_group, 1)
        layout.addWidget(self.inventory)
        layout.addWidget(monitor_group)
        layout.addWidget(stress_group)
        self.video_panel = VideoCodecPanel(
            lambda: self._gpus,
            lambda: self._runner is None, self)
        layout.addWidget(self.video_panel)
        self.output.setMinimumHeight(160)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        scroll.setWidget(content)
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.addWidget(scroll)

        self.scan_btn.clicked.connect(self._scan)
        self.linux_check_btn.clicked.connect(self._run_linux_check)
        self.select_all.toggled.connect(self._select_all)
        self.start_btn.clicked.connect(self._start_diagnostic)
        self.stop_btn.clicked.connect(self._stop_diagnostic)
        self.datasheet_btn.clicked.connect(self._export_datasheet)
        self.stress_start_btn.clicked.connect(self._start_stress)
        self.stress_stop_btn.clicked.connect(self._stop_diagnostic)
        self.monitor_start_btn.clicked.connect(self._start_monitoring)
        self.monitor_stop_btn.clicked.connect(self._stop_monitoring)
        self._timer = QTimer(self)
        self._timer.setInterval(500)
        self._timer.timeout.connect(self._poll_diagnostic)
        self._monitor_timer = QTimer(self)
        self._monitor_timer.timeout.connect(self._request_telemetry)
        language_manager.language_changed.connect(self._refresh_inventory_text)
        QTimer.singleShot(0, self._scan)

    def _set_runtime_text(self, widget: QLabel, source: str, **values: object) -> None:
        widget._hardwaretest_runtime_text = (source, values)
        widget.setText(language_manager.tr(source, **values))

    @staticmethod
    def _set_raw_text(widget: QLabel, value: str) -> None:
        widget._hardwaretest_runtime_text = None
        widget.setText(value)

    def _scan(self) -> None:
        if (
            self._scan_worker is not None
            or self._telemetry_worker is not None
            or self._runner is not None
        ):
            return
        status = inspect_linux_nvidia()
        self._show_linux_status(status)
        if not status.driver_ready:
            self._gpus = []
            self.video_panel.refresh_devices()
            self._clear_checks()
            self._set_diagnostic_enabled(False)
            self._set_monitoring_available(False)
            return
        self._set_runtime_text(self.inventory_status, "NVIDIA-GPUs werden gesucht …")
        self.scan_btn.setEnabled(False)
        worker = _GpuScanWorker(self)
        self._scan_worker = worker
        worker.completed.connect(self._show_gpus)
        worker.failed.connect(self._scan_failed)
        connect_finished(worker, self._scan_finished)
        worker.start()

    def _run_linux_check(self) -> None:
        status = inspect_linux_nvidia()
        self._show_linux_status(status)
        if not status.driver_ready:
            self._gpus = []
            self.video_panel.refresh_devices()
            self._clear_checks()
            self._set_diagnostic_enabled(False)
            self._set_monitoring_available(False)
        elif self._gpus:
            self._set_diagnostic_enabled(dcgmi_available())

    def _show_linux_status(self, status: LinuxNvidiaStatus) -> None:
        self._linux_status = status
        self.inventory.setPlainText(self._format_linux_status(status))
        if not status.hardware_present:
            self._set_runtime_text(
                self.driver_result, "Linux-Basisprüfung: Keine NVIDIA-PCIe-GPU erkannt."
            )
            self.driver_result.setStyleSheet("color: #ffb52e; font-weight: bold;")
            self._set_runtime_text(
                self.inventory_status, "Nur die Linux-Basisprüfung ist verfügbar."
            )
        elif status.driver_ready:
            self._set_runtime_text(
                self.driver_result, "✓ NVIDIA-Treiberinstallation BESTANDEN"
            )
            self.driver_result.setStyleSheet("color: #39d353; font-weight: bold;")
            self._set_runtime_text(
                self.inventory_status, "NVIDIA-Treiber und nvidia-smi funktionieren."
            )
        else:
            self._set_runtime_text(
                self.driver_result, "✗ NVIDIA-Treiber fehlt oder funktioniert nicht korrekt"
            )
            self.driver_result.setStyleSheet("color: #ff6257; font-weight: bold;")
            self._set_runtime_text(
                self.inventory_status,
                "Aktive NVIDIA-Tests sind deaktiviert. Die Linux-Basisprüfung zeigt die Ursache.",
            )

    def _show_gpus(self, value: object) -> None:
        self._gpus = list(value) if isinstance(value, list) else []
        self.video_panel.refresh_devices()
        self.datasheet_btn.setEnabled(bool(self._gpus))
        self._clear_checks()
        for position, gpu in enumerate(self._gpus):
            checkbox = QCheckBox(f"GPU {gpu.index}: {gpu.model} – {gpu.uuid}")
            checkbox.setChecked(position == 0)
            checkbox.toggled.connect(self._update_select_all)
            self._gpu_checks[gpu.index] = checkbox
            self.gpu_layout.addWidget(checkbox)
        self._update_select_all()
        if not self._gpus:
            self._set_runtime_text(self.inventory_status, "Keine NVIDIA-GPUs gefunden.")
            self.inventory.clear()
            self._set_diagnostic_enabled(False)
            self._set_monitoring_available(False)
            return
        self._set_runtime_text(
            self.inventory_status, "{count} NVIDIA-GPU(s) gefunden.", count=len(self._gpus)
        )
        self.inventory.setPlainText("\n\n".join(self._format_gpu(gpu) for gpu in self._gpus))
        self._set_diagnostic_enabled(dcgmi_available())
        self._set_monitoring_available(True)
        if not dcgmi_available():
            self._set_runtime_text(
                self.diag_status,
                "DCGM ist nicht installiert. Inventar und Gesundheitsdaten sind verfügbar; aktive Diagnosen benötigen dcgmi.",
            )

    def _scan_failed(self, message: str) -> None:
        self._set_runtime_text(self.inventory_status, "NVIDIA-GPU-Erkennung fehlgeschlagen.")
        self.inventory.setPlainText(message)
        self._set_diagnostic_enabled(False)
        self._set_monitoring_available(False)

    def _scan_finished(self, worker=None) -> None:
        if release_worker(self, "_scan_worker", worker):
            self.scan_btn.setEnabled(True)

    def _start_diagnostic(self) -> None:
        if self.video_panel._runner is not None:
            QMessageBox.warning(self, "Videotest aktiv", "Bitte den laufenden Videotest zuerst beenden.")
            return
        indices = [index for index, checkbox in self._gpu_checks.items() if checkbox.isChecked()]
        if not indices:
            QMessageBox.warning(
                self,
                language_manager.tr("Keine NVIDIA-GPU ausgewählt"),
                language_manager.tr("Bitte mindestens eine NVIDIA-GPU auswählen."),
            )
            return
        if not dcgmi_available():
            QMessageBox.warning(
                self,
                language_manager.tr("DCGM nicht installiert"),
                language_manager.tr("Für aktive NVIDIA-Diagnosen wird dcgmi benötigt."),
            )
            return
        level = int(self.level_box.currentData() or 1)
        answer = QMessageBox.question(
            self,
            language_manager.tr("DCGM-Diagnose starten"),
            language_manager.tr(
                "DCGM-Stufe {level} auf {count} GPU(s) starten? Laufende GPU-Arbeiten sollten vorher beendet werden.",
                level=level,
                count=len(indices),
            ),
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.Cancel,
            QMessageBox.StandardButton.Cancel,
        )
        if answer != QMessageBox.StandardButton.Yes:
            return
        lines: list[str] = []
        try:
            runner = DcgmDiagnosticRunner(
                TestParameters(duration_seconds=0),
                indices,
                level,
                log_fn=lines.append,
                use_pkexec=not privilege.is_root() and privilege.tool() is not None,
                language=language_manager.language,
                skip_p2p=self.skip_p2p_box.isChecked(),
                expected_uuids=[gpu.uuid for gpu in self._gpus if gpu.index in indices],
            )
        except Exception as exc:  # pragma: no cover - DCGM/polkit dependent
            QMessageBox.warning(self, language_manager.tr("DCGM-Diagnose fehlgeschlagen"), str(exc))
            return
        runner._ui_log_lines = lines
        self._runner = runner
        self._dcgm_start_cancelled = False
        self._dcgm_start_pending = True
        self._diag_specs = None
        self._diag_meta = {"level": level, "indices": list(indices), "skip_p2p": self.skip_p2p_box.isChecked(),
                           "started": datetime.now(), "command": "dcgmi diag"}
        self.output.clear()
        self._set_running(True)
        self.stop_btn.setEnabled(True)
        self.stress_stop_btn.setEnabled(False)
        self._set_runtime_text(self.result, "DCGM-Verbindung wird geprüft …")
        self.progress.setRange(0, 0)
        self.progress.setVisible(True)
        worker = _DcgmStartWorker(runner, self)
        self._dcgm_start_worker = worker
        worker.completed.connect(self._dcgm_started)
        worker.failed.connect(self._dcgm_start_failed)
        connect_finished(worker, lambda w: release_worker(self, "_dcgm_start_worker", w))
        worker.start()

    def _dcgm_started(self) -> None:
        self._dcgm_start_pending = False
        runner = self._runner
        if runner is None:
            return
        if self._dcgm_start_cancelled:
            self._begin_dcgm_stop()
            return
        indices = self._diag_meta["indices"]
        level = self._diag_meta["level"]
        process = runner._process
        if process is not None and isinstance(process.args, list):
            self._diag_meta["command"] = " ".join(map(str, process.args))
        self._collect_specs(indices, self._store_diag_specs)
        self._set_runtime_text(self.result, "⌛ DCGM-Diagnose läuft")
        self.result.setStyleSheet("color: #ffb52e; font-size: 14px; font-weight: bold; padding: 4px;")
        self._set_runtime_text(
            self.diag_status,
            "DCGM-Stufe {level} läuft auf {count} GPU(s) …",
            level=level,
            count=len(indices),
        )
        self.progress.setRange(0, 0)
        self.progress.setVisible(True)
        self._set_running(True)
        self._start_monitoring()
        self._timer.start()

    def _dcgm_start_failed(self, message: str) -> None:
        self._dcgm_start_pending = False
        self._runner = None
        self.progress.setVisible(False)
        self._set_running(False)
        self._set_runtime_text(self.result, "DCGM-Diagnose nicht gestartet")
        self._set_raw_text(self.diag_status, message)
        self.output.setPlainText(message)

    def _start_stress(self) -> None:
        if self.video_panel._runner is not None:
            QMessageBox.warning(self, "Videotest aktiv", "Bitte den laufenden Videotest zuerst beenden.")
            return
        indices = self._selected_indices()
        if not indices:
            QMessageBox.warning(
                self,
                language_manager.tr("Keine NVIDIA-GPU ausgewählt"),
                language_manager.tr("Bitte mindestens eine NVIDIA-GPU auswählen."),
            )
            return
        if not cuda_driver_available():
            QMessageBox.warning(
                self,
                language_manager.tr("GPU-Lasttest nicht möglich"),
                language_manager.tr(
                    "libcuda.so.1 fehlt. Der NVIDIA-Treiber muss mit CUDA-Unterstützung installiert sein."
                ),
            )
            return
        minutes = self.stress_duration.value()
        started_at = datetime.now()
        lines: list[str] = []
        try:
            runner = GpuStressRunner(
                TestParameters(duration_seconds=minutes * 60),
                indices,
                memory_percent=self.stress_memory.value(),
                log_fn=lines.append,
            )
            runner.start()
        except Exception as exc:  # pragma: no cover - treiberabhängig
            QMessageBox.warning(self, language_manager.tr("GPU-Lasttest fehlgeschlagen"), str(exc))
            return
        runner._ui_log_lines = lines
        self._runner = runner
        self._stress_started_at = started_at
        tr = language_manager.tr
        self._stress_parameters = [
            (tr("Dauer (geplant)"), f"{minutes} min"),
            (tr("Speicherbelegung"), f"{runner.memory_percent} %"),
        ]
        self._stress_parameters += [
            (f"GPU {gpu.index}", self._format_gpu(gpu))
            for gpu in self._gpus if gpu.index in indices
        ]
        self.output.clear()
        self._set_runtime_text(self.result, "⌛ GPU-Lasttest läuft")
        self.result.setStyleSheet("color: #ffb52e; font-size: 14px; font-weight: bold; padding: 4px;")
        self._set_runtime_text(
            self.diag_status,
            "GPU-Lasttest läuft {minutes} min auf {count} GPU(s) …",
            minutes=minutes,
            count=len(indices),
        )
        self.progress.setRange(0, 1000)
        self.progress.setValue(0)
        self.progress.setVisible(True)
        self._set_running(True)
        self._start_monitoring()
        self._timer.start()

    def _start_monitoring(self) -> None:
        if not self._gpus:
            return
        if not self._selected_indices():
            QMessageBox.warning(
                self,
                language_manager.tr("Keine NVIDIA-GPU ausgewählt"),
                language_manager.tr("Bitte mindestens eine NVIDIA-GPU auswählen."),
            )
            return
        self._monitoring = True
        self._monitor_timer.setInterval(self.monitor_interval.value() * 1000)
        self._monitor_timer.start()
        self.monitor_interval.setEnabled(False)
        self.monitor_start_btn.setEnabled(False)
        self.monitor_stop_btn.setEnabled(True)
        self._set_runtime_text(self.monitor_status, "GPU-Liveüberwachung läuft …")
        self._request_telemetry()

    def _stop_monitoring(self) -> None:
        self._monitoring = False
        self._monitor_timer.stop()
        self.monitor_interval.setEnabled(True)
        self.monitor_start_btn.setEnabled(bool(self._gpus))
        self.monitor_stop_btn.setEnabled(False)
        self._set_runtime_text(self.monitor_status, "Liveüberwachung ist gestoppt.")

    def _request_telemetry(self) -> None:
        if (
            not self._monitoring
            or self._telemetry_worker is not None
            or self._scan_worker is not None
        ):
            return
        worker = _GpuTelemetryWorker(self)
        self._telemetry_worker = worker
        worker.completed.connect(self._show_telemetry)
        worker.failed.connect(self._telemetry_failed)
        connect_finished(worker, self._telemetry_finished)
        worker.start()

    def _show_telemetry(self, value: object) -> None:
        fresh = list(value) if isinstance(value, list) else []
        if fresh:
            inventory_changed = [g.uuid for g in fresh] != [g.uuid for g in self._gpus]
            self._gpus = fresh
            if inventory_changed:
                self.video_panel.refresh_devices()
            self._update_live_view(self.inventory, "\n\n".join(self._format_gpu(gpu) for gpu in fresh))
        selected = set(self._selected_indices())
        visible = [gpu for gpu in fresh if gpu.index in selected]
        if visible:
            self._update_live_view(self.telemetry, "\n".join(self._format_telemetry(gpu) for gpu in visible))
            self._set_runtime_text(
                self.monitor_status,
                "GPU-Liveüberwachung läuft – {count} GPU(s)",
                count=len(visible),
            )
        else:
            self._set_runtime_text(
                self.monitor_status, "Keine Messwerte für die ausgewählten GPUs verfügbar."
            )

    def _telemetry_failed(self, message: str) -> None:
        self.telemetry.setPlainText(message)
        self._set_runtime_text(self.monitor_status, "GPU-Liveüberwachung fehlgeschlagen.")

    def _telemetry_finished(self, worker=None) -> None:
        release_worker(self, "_telemetry_worker", worker)

    @staticmethod
    def _update_live_view(widget: QTextEdit, text: str) -> None:
        if widget.toPlainText() == text:
            return
        if widget.verticalScrollBar().isSliderDown() or widget.horizontalScrollBar().isSliderDown():
            return
        vertical = widget.verticalScrollBar().value()
        horizontal = widget.horizontalScrollBar().value()
        cursor = widget.textCursor()
        anchor, position = cursor.anchor(), cursor.position()
        widget.setPlainText(text)
        cursor = widget.textCursor()
        end = widget.document().characterCount() - 1
        cursor.setPosition(min(anchor, end))
        cursor.setPosition(min(position, end), QTextCursor.MoveMode.KeepAnchor)
        widget.setTextCursor(cursor)
        widget.verticalScrollBar().setValue(vertical)
        widget.horizontalScrollBar().setValue(horizontal)

    def _update_output(self, text: str) -> None:
        previous = self.output.toPlainText()
        if text == previous:
            return
        bar = self.output.verticalScrollBar()
        position = bar.value()
        follow = position == bar.maximum()
        if text.startswith(previous):
            cursor = QTextCursor(self.output.document())
            cursor.movePosition(QTextCursor.MoveOperation.End)
            cursor.insertText(text[len(previous):])
        else:
            self.output.setPlainText(text)
        bar.setValue(bar.maximum() if follow else position)

    def _poll_diagnostic(self) -> None:
        runner = self._runner
        if runner is None:
            self._timer.stop()
            return
        lines = getattr(runner, "_ui_log_lines", [])
        self._update_output("\n".join(lines))
        if self.progress.maximum() > 0:  # Lasttest mit fester Dauer; DCGM-Diagnose unbestimmt
            self.progress.setValue(int(runner.progress() * 1000))
        if not runner.is_running() and runner.get_result() is not None:
            self._finish_diagnostic()

    def _stop_diagnostic(self) -> None:
        if isinstance(self._runner, DcgmDiagnosticRunner):
            if self._dcgm_start_pending:
                self._dcgm_start_cancelled = True
                self._runner.cancel_start()
                self.stop_btn.setEnabled(False)
                self._set_runtime_text(self.diag_status, "DCGM-Start wird abgebrochen …")
            elif self._dcgm_stop_worker is None:
                self._begin_dcgm_stop()
            return
        if self._runner:
            self._runner.stop(aborted=True)
        self._finish_diagnostic(aborted=True)

    def _begin_dcgm_stop(self) -> None:
        self._timer.stop()
        self.stop_btn.setEnabled(False)
        self.stress_stop_btn.setEnabled(False)
        self._set_runtime_text(self.diag_status, "DCGM wird gestoppt und anschließend geprüft …")
        worker = _DcgmStopWorker(self._runner, self)
        self._dcgm_stop_worker = worker
        worker.completed.connect(lambda: self._finish_diagnostic(aborted=True))
        worker.failed.connect(self._dcgm_stop_failed)
        connect_finished(worker, lambda w: release_worker(self, "_dcgm_stop_worker", w))
        worker.start()

    def _dcgm_stop_failed(self, message: str) -> None:
        text = language_manager.tr("DCGM-Abbruch fehlgeschlagen: {message}", message=message)
        self._set_raw_text(self.diag_status, text)
        self.output.append(text)
        self.stop_btn.setEnabled(True)
        self._timer.start()

    def _finish_diagnostic(self, aborted: bool = False) -> None:
        runner = self._runner
        if runner is None:
            return
        self._timer.stop()
        result = runner.get_result()
        if isinstance(runner, GpuStressRunner):
            self._finish_stress(runner, result, aborted)
            return
        counts = runner.status_counts()
        failed_names = ", ".join(failed_checks(runner.parsed_payload())) if counts["fail"] else ""
        fail_key = ("DCGM meldet {failed} fehlgeschlagene Prüfung(en): {names}. Details stehen im Protokoll."
                    if failed_names else "DCGM meldet {failed} fehlgeschlagene Prüfung(en). Details stehen im Protokoll.")
        evaluation_error = runner.evaluation_error() if result is not None and result.passed else None
        report = runner.report_lines(language_manager.language)
        if aborted:
            report += ["", *runner.post_check_lines]
        if self._p2p_failure(runner, failed_names):
            report += ["", *self._p2p_hint_lines()]
        if runner.parsed_payload() is not None:
            report += ["", "--- " + language_manager.tr("Rohausgabe (JSON)") + " ---", *runner.output_lines]
        self.output.setPlainText("\n".join(report))
        self._runner = None
        self.progress.setVisible(False)
        self._set_running(False)
        if aborted and counts["fail"] > 0:
            self._set_runtime_text(
                self.result,
                "✗ DCGM-Abbruch angefordert – {failed} fehlgeschlagene Prüfung(en) bis dahin",
                failed=counts["fail"],
            )
            self.result.setStyleSheet("color: #ff6257; font-size: 14px; font-weight: bold; padding: 4px;")
            self._set_runtime_text(
                self.diag_status,
                fail_key,
                failed=counts["fail"], names=failed_names,
            )
        elif aborted and counts["pass"] > 0:
            self._set_runtime_text(
                self.result,
                "✓ DCGM-Abbruch angefordert – {passed} Prüfung(en) bis dahin bestanden",
                passed=counts["pass"],
            )
            self.result.setStyleSheet("color: #39d353; font-size: 14px; font-weight: bold; padding: 4px;")
            self._set_runtime_text(
                self.diag_status,
                "Ergebnisse: {passed} bestanden, {warned} Warnungen, {skipped} übersprungen.",
                passed=counts["pass"], warned=counts["warn"], skipped=counts["skip"],
            )
        elif aborted:
            self._set_runtime_text(self.result, "? DCGM-Abbruch angefordert")
            self.result.setStyleSheet("color: #ffb52e; font-size: 14px; font-weight: bold; padding: 4px;")
            self._set_runtime_text(self.diag_status, "DCGM-Abbruch angefordert – kein auswertbares Teilergebnis.")
        elif evaluation_error is not None:
            self._set_runtime_text(self.result, "✗ DCGM-Diagnose FEHLGESCHLAGEN")
            self.result.setStyleSheet("color: #ff6257; font-size: 14px; font-weight: bold; padding: 4px;")
            self._set_runtime_text(self.diag_status, "DCGM-Ergebnis nicht auswertbar: {reason}", reason=evaluation_error)
        elif result is not None and result.passed and counts["fail"] == 0:
            self._set_runtime_text(self.result, "✓ DCGM-Diagnose BESTANDEN")
            self.result.setStyleSheet("color: #39d353; font-size: 14px; font-weight: bold; padding: 4px;")
            self._set_runtime_text(
                self.diag_status,
                "Ergebnisse: {passed} bestanden, {warned} Warnungen, {skipped} übersprungen.",
                passed=counts["pass"], warned=counts["warn"], skipped=counts["skip"],
            )
        else:
            self._set_runtime_text(self.result, "✗ DCGM-Diagnose FEHLGESCHLAGEN")
            self.result.setStyleSheet("color: #ff6257; font-size: 14px; font-weight: bold; padding: 4px;")
            self._set_runtime_text(
                self.diag_status,
                fail_key,
                failed=counts["fail"], names=failed_names,
            )

        try:
            self._write_diag_html(runner, counts, failed_names, aborted, evaluation_error)
        except Exception as exc:  # pragma: no cover - Bericht darf die Auswertung nie blockieren
            self.output.append("\n" + language_manager.tr("HTML-Bericht konnte nicht gespeichert werden: {error}", error=str(exc)))

    def _collect_specs(self, indices: Optional[list[int]], callback) -> None:
        if self._specs_worker is not None:
            return
        worker = _GpuSpecsWorker(indices, self)
        worker.completed.connect(callback)
        connect_finished(worker, lambda w: release_worker(self, "_specs_worker", w))
        self._specs_worker = worker
        worker.start()

    @staticmethod
    def _unpack_specs(value: object) -> tuple[list[dict[str, str]], list[str]]:
        if isinstance(value, tuple) and len(value) == 2:
            specs, errors = value
            return (list(specs) if isinstance(specs, list) else []), [str(e) for e in errors]
        return (list(value) if isinstance(value, list) else []), []

    def _store_diag_specs(self, value: object) -> None:
        self._diag_specs, self._diag_spec_errors = self._unpack_specs(value)

    def _write_diag_html(self, runner, counts: dict[str, int], failed_names: str, aborted: bool,
                         evaluation_error: Optional[str]) -> None:
        """HTML-Bericht (Datenblatt + Ergebnisse) nach jeder Diagnose in ~/Downloads ablegen."""
        payload = runner.parsed_payload()
        if payload is None and aborted:
            return
        lang = language_manager.language
        tr = language_manager.tr
        meta = self._diag_meta or {}
        specs = self._diag_specs
        spec_errors = list(self._diag_spec_errors)
        if specs is None:
            specs = nvidia_report.collect_gpu_specs(meta.get("indices"), errors=spec_errors)
        verdict = self.result.text()
        color = {"#39d353": "#2e7d32", "#ff6257": "#c62828", "#ffb52e": "#e65100"}
        verdict_color = next((v for k, v in color.items() if k in self.result.styleSheet()), "#000")
        details = [self.diag_status.text()]
        if evaluation_error:
            details.append(evaluation_error)
        hints = list(self._p2p_hint_lines()[1:]) if self._p2p_failure(runner, failed_names) else []
        hints += [tr("Datenblatt: {error}", error=e) for e in spec_errors]
        started = meta.get("started")
        meta_rows = [
            (tr("DCGM-Stufe"), str(meta.get("level", "?"))),
            ("GPUs", ", ".join(f"GPU {i}" for i in meta.get("indices", [])) or "–"),
            (tr("PCIe-P2P-Test übersprungen"), tr("ja") if meta.get("skip_p2p") else tr("nein")),
            (tr("Befehl"), str(meta.get("command") or "dcgmi diag")),
        ]
        html = nvidia_report.render_html(
            specs, lang, payload=payload, title_suffix=tr("DCGM-Diagnose Stufe {level}", level=meta.get("level", "?")),
            verdict=verdict, verdict_color=verdict_color, details=details, hints=hints or None, meta=meta_rows,
            status=STATUS_CANCELLED if aborted else "", test="nvidia-dcgm",
            started=started if isinstance(started, datetime) else None)
        try:
            path = nvidia_report.report_path("nvidia-dcgm")
            path.write_text(html, encoding="utf-8")
        except OSError as exc:
            self.output.append("\n" + tr("HTML-Bericht konnte nicht gespeichert werden: {error}", error=str(exc)))
            return
        self._last_html = path
        self.report_bar.set_path(path)
        self.output.append("\n" + tr("HTML-Bericht gespeichert: {path}", path=str(path)))

    def _export_datasheet(self) -> None:
        self.datasheet_btn.setEnabled(False)
        self._collect_specs(None, self._finish_datasheet)

    def _finish_datasheet(self, value: object) -> None:
        self.datasheet_btn.setEnabled(bool(self._gpus))
        lang = language_manager.language
        tr = language_manager.tr
        specs, errors = self._unpack_specs(value)
        if not specs:
            self._set_raw_text(self.inventory_status,
                               tr("GPU-Datenblatt: keine Daten von nvidia-smi – {error}", error="; ".join(errors) or "?"))
        html = nvidia_report.render_html(specs, lang, title_suffix=tr("GPU-Datenblatt"), test="gpu-datenblatt",
                                         status=STATUS_WARNING if errors else STATUS_INFO,
                                         hints=[tr("Datenblatt: {error}", error=e) for e in errors] or None)
        try:
            path = nvidia_report.report_path("gpu-datenblatt")
            path.write_text(html, encoding="utf-8")
        except OSError as exc:
            QMessageBox.warning(self, tr("GPU-Datenblatt"), tr("HTML-Bericht konnte nicht gespeichert werden: {error}", error=str(exc)))
            return
        self._last_html = path
        self.report_bar.set_path(path)
        if specs:
            self._set_raw_text(self.inventory_status, tr("GPU-Datenblatt gespeichert: {path}", path=str(path)))
        open_html_report(path, self)

    @staticmethod
    def _p2p_failure(runner, failed_names: str) -> bool:
        if getattr(runner, "skip_p2p", False) or "pcie" not in failed_names:
            return False
        raw = "\n".join(runner.output_lines)
        return "P2P" in raw or '"error_id": 86' in raw or '"error_id": 87' in raw

    @staticmethod
    def _p2p_hint_lines() -> list[str]:
        tr = language_manager.tr
        return [
            "--- " + tr("Hinweis zum PCIe-Peer-to-Peer-Fehler") + " ---",
            tr("Der pcie-Test scheitert am P2P-Teil (ID 86/87) – meist kein GPU-Defekt, sondern IOMMU/VT-d mit PCIe-ACS "
               "oder GPUs hinter PCIe-Switches (HPE Synergy Grafikmodul)."),
            tr("Abhilfe 1: Checkbox „PCIe-Peer-to-Peer-Test überspringen“ setzen (dcgmi diag -p pcie.test_p2p_on=false)."),
            tr("Abhilfe 2: Kernelparameter iommu=pt (notfalls intel_iommu=off/amd_iommu=off) in /etc/default/grub, update-grub, Neustart."),
            tr("Abhilfe 3: BIOS/RBSU → Advanced Options → PCIe Access Control Services (ACS) bzw. VT-d/IOMMU deaktivieren "
               "(nur wenn kein SR-IOV benötigt wird)."),
            tr("Abhilfe 4: options nvidia NVreg_RegistryDwords=\"ForceP2P=1\" in /etc/modprobe.d/nvidia.conf, Neustart."),
        ]

    def _finish_stress(self, runner, result, aborted: bool) -> None:
        lines = list(getattr(runner, "_ui_log_lines", []))
        if result is not None:
            lines.extend(f"FEHLER: {error}" for error in result.errors if error not in lines)
        self._update_output("\n".join(lines))
        self._runner = None
        self.progress.setVisible(False)
        self._set_running(False)
        if aborted and result is None:
            self._set_runtime_text(self.result, "? GPU-Lasttest abgebrochen")
            self.result.setStyleSheet("color: #ffb52e; font-size: 14px; font-weight: bold; padding: 4px;")
            self._set_runtime_text(self.diag_status, "GPU-Lasttest wurde manuell beendet.")
        elif aborted and result.passed:
            self._set_runtime_text(
                self.result,
                "✓ GPU-Lasttest ABGEBROCHEN – bis zum Abbruch keine Fehler erkannt ({seconds:.0f}s)",
                seconds=float(result.duration_actual or 0.0),
            )
            self.result.setStyleSheet("color: #39d353; font-size: 14px; font-weight: bold; padding: 4px;")
            self._set_runtime_text(self.diag_status, "GPU-Lasttest wurde manuell beendet.")
        elif aborted:
            self._set_runtime_text(
                self.result,
                "✗ GPU-Lasttest ABGEBROCHEN – {count} Fehlermeldung(en) bis zum Abbruch",
                count=len(result.errors),
            )
            self.result.setStyleSheet("color: #ff6257; font-size: 14px; font-weight: bold; padding: 4px;")
            self._set_runtime_text(
                self.diag_status,
                "{count} Fehlermeldung(en). Details stehen im Protokoll.",
                count=len(result.errors),
            )
        elif result is not None and getattr(result, "incomplete", False) and not result.errors:
            self._set_runtime_text(self.result, "? GPU-Lasttest NICHT VOLLSTÄNDIG")
            self.result.setStyleSheet("color: #ffb52e; font-size: 14px; font-weight: bold; padding: 4px;")
            self._set_runtime_text(
                self.diag_status,
                "Der Zeitwächter hat den Test beendet; der vollständige Abschluss ist nicht bestätigt.",
            )
        elif result is not None and result.passed:
            self._set_runtime_text(self.result, "✓ GPU-Lasttest BESTANDEN")
            self.result.setStyleSheet("color: #39d353; font-size: 14px; font-weight: bold; padding: 4px;")
            self._set_runtime_text(self.diag_status, "Keine Rechen- oder Speicherfehler gefunden.")
        else:
            self._set_runtime_text(self.result, "✗ GPU-Lasttest FEHLGESCHLAGEN")
            self.result.setStyleSheet("color: #ff6257; font-size: 14px; font-weight: bold; padding: 4px;")
            errors = len(result.errors) if result is not None else 0
            self._set_runtime_text(
                self.diag_status,
                "{count} Fehlermeldung(en). Details stehen im Protokoll.",
                count=errors,
            )
        report = runner_report(
            "gpu-cuda", language_manager.tr("GPU-Lasttest"), result,
            started=self._stress_started_at, parameters=self._stress_parameters,
            log_text="\n".join(lines), cancelled=aborted,
        )
        if not aborted and result is not None and getattr(result, "incomplete", False) and not result.errors:
            report.status = STATUS_WARNING
            report.summary = self.diag_status.text()
        self._last_html = self.report_bar.publish(report)

    def _set_running(self, running: bool) -> None:
        self.scan_btn.setEnabled(not running)
        self.linux_check_btn.setEnabled(not running)
        self.stop_btn.setEnabled(running)
        self.level_box.setEnabled(not running)
        self.select_all.setEnabled(not running)
        for checkbox in self._gpu_checks.values():
            checkbox.setEnabled(not running)
        self.start_btn.setEnabled(not running and bool(self._gpus) and dcgmi_available())
        self.stress_start_btn.setEnabled(not running and bool(self._gpus) and cuda_driver_available())
        self.stress_stop_btn.setEnabled(running)
        self.stress_duration.setEnabled(not running)
        self.stress_memory.setEnabled(not running)

    def _set_diagnostic_enabled(self, enabled: bool) -> None:
        self.start_btn.setEnabled(enabled)
        self.stress_start_btn.setEnabled(bool(self._gpus) and cuda_driver_available())
        self.level_box.setEnabled(enabled)
        self.select_all.setEnabled(bool(self._gpus))

    def _set_monitoring_available(self, available: bool) -> None:
        if not available and self._monitoring:
            self._stop_monitoring()
        self.monitor_start_btn.setEnabled(available and not self._monitoring)
        self.monitor_stop_btn.setEnabled(available and self._monitoring)
        self.monitor_interval.setEnabled(not self._monitoring)

    def _selected_indices(self) -> list[int]:
        return [index for index, checkbox in self._gpu_checks.items() if checkbox.isChecked()]

    def _select_all(self, checked: bool) -> None:
        for checkbox in self._gpu_checks.values():
            blocker = QSignalBlocker(checkbox)
            checkbox.setChecked(checked)
            del blocker

    def _update_select_all(self) -> None:
        checks = list(self._gpu_checks.values())
        blocker = QSignalBlocker(self.select_all)
        self.select_all.setChecked(bool(checks) and all(item.isChecked() for item in checks))
        del blocker

    def _clear_checks(self) -> None:
        self._gpu_checks.clear()
        while self.gpu_layout.count():
            item = self.gpu_layout.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()

    def _refresh_inventory_text(self, _language: str | None = None) -> None:
        for widget in (self.result, self.diag_status, self.monitor_status):
            state = getattr(widget, "_hardwaretest_runtime_text", None)
            if state:
                source, values = state
                widget.setText(language_manager.tr(source, **values))
        if self._linux_status is not None:
            self._show_linux_status(self._linux_status)
        if self._gpus:
            self.inventory.setPlainText("\n\n".join(self._format_gpu(gpu) for gpu in self._gpus))
            self._set_runtime_text(
                self.inventory_status, "{count} NVIDIA-GPU(s) gefunden.", count=len(self._gpus)
            )

    @staticmethod
    def _format_linux_status(status: LinuxNvidiaStatus) -> str:
        smi = language_manager.tr("OK") if status.nvidia_smi_works else (
            language_manager.tr("nicht installiert")
            if not status.nvidia_smi_installed else language_manager.tr("FEHLER")
        )
        lines = [
            language_manager.tr("Linux-Basisprüfung (nur lesend)"),
            language_manager.tr("NVIDIA-PCIe-Geräte: {value}", value=", ".join(status.pci_devices) or "–"),
            language_manager.tr("Gebundene Treiber: {value}", value=", ".join(status.bound_drivers) or "–"),
            language_manager.tr("Kernelmodule: {value}", value=", ".join(status.kernel_modules) or "–"),
            language_manager.tr("Geräteknoten: {value}", value=", ".join(status.device_nodes) or "–"),
            language_manager.tr("nvidia-smi: {value}", value=smi),
        ]
        if status.nvidia_smi_error:
            lines.append(language_manager.tr("Fehlermeldung: {value}", value=status.nvidia_smi_error))
        return "\n".join(lines)

    def _format_gpu(self, gpu: NvidiaGpu) -> str:
        return "\n".join([
            f"GPU {gpu.index}: {gpu.model}",
            f"UUID: {gpu.uuid}",
            language_manager.tr("Treiber: {driver} | CUDA: {cuda}", driver=gpu.driver_version, cuda=gpu.cuda_version),
            language_manager.tr(
                "VRAM: {used}/{total} MiB", used=_value(gpu.memory_used_mib), total=_value(gpu.memory_total_mib)
            ),
            language_manager.tr("Temperatur: {value} °C", value=_value(gpu.temperature_c)),
            language_manager.tr(
                "Leistung: {draw}/{limit} W", draw=_value(gpu.power_draw_w), limit=_value(gpu.power_limit_w)
            ),
            language_manager.tr(
                "ECC: {mode} | korrigiert: {corrected} | unkorrigiert: {uncorrected}",
                mode=gpu.ecc_mode,
                corrected=_value(gpu.ecc_corrected),
                uncorrected=_value(gpu.ecc_uncorrected),
            ),
            language_manager.tr(
                "Auslastung: {value} %", value=_value(gpu.utilization_gpu_percent)
            ),
            language_manager.tr(
                "Takte: Grafik {graphics} MHz | SM {sm} MHz | Speicher {memory} MHz",
                graphics=_value(gpu.clock_graphics_mhz),
                sm=_value(gpu.clock_sm_mhz),
                memory=_value(gpu.clock_memory_mhz),
            ),
            language_manager.tr(
                "PCIe: Gen {generation}/{max_generation} | Breite x{width}/x{max_width}",
                generation=_value(gpu.pcie_generation_current),
                max_generation=_value(gpu.pcie_generation_max),
                width=_value(gpu.pcie_width_current),
                max_width=_value(gpu.pcie_width_max),
            ),
        ])

    @staticmethod
    def _format_telemetry(gpu: NvidiaGpu) -> str:
        return language_manager.tr(
            "GPU {index}: Last {util}% | {temperature} °C | VRAM {used}/{total} MiB | "
            "{power} W | Grafik/SM/Speicher {graphics}/{sm}/{memory} MHz | "
            "PCIe Gen {generation} x{width}",
            index=gpu.index,
            util=_value(gpu.utilization_gpu_percent),
            temperature=_value(gpu.temperature_c),
            used=_value(gpu.memory_used_mib),
            total=_value(gpu.memory_total_mib),
            power=_value(gpu.power_draw_w),
            graphics=_value(gpu.clock_graphics_mhz),
            sm=_value(gpu.clock_sm_mhz),
            memory=_value(gpu.clock_memory_mhz),
            generation=_value(gpu.pcie_generation_current),
            width=_value(gpu.pcie_width_current),
        )


def _value(value: object) -> str:
    return "N/A" if value is None else str(value)
