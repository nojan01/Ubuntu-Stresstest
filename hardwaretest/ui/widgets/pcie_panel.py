"""Tab „PCIe“: Link-Zustand und AER-Fehlerzähler aller PCIe-Geräte, Überwachung und Kernel-Meldungen."""

from __future__ import annotations

from datetime import datetime
from typing import Optional

from PySide6.QtCore import QObject, Qt, QThread, QTimer, Signal
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import (
    QAbstractItemView, QCheckBox, QHBoxLayout, QHeaderView, QLabel, QPlainTextEdit, QPushButton, QSplitter,
    QTableWidget, QTableWidgetItem, QVBoxLayout, QWidget,
)

from hardwaretest.core import ipmi, pcie
from hardwaretest.core.report import STATUS_FAILED, STATUS_INFO, STATUS_PASSED, STATUS_WARNING, Report
from hardwaretest.ui.i18n import language_manager
from hardwaretest.ui.widgets.report_bar import ReportBar
from hardwaretest.ui.widgets.worker_lifecycle import connect_finished, release_worker

RED = QColor("#ff6257")
YELLOW = QColor("#ffc857")
GREEN = QColor("#39d353")
MONITOR_INTERVAL_MS = 5000


class _ScanWorker(QThread):
    done = Signal(object)

    def __init__(self, with_kernel: bool, parent=None):
        super().__init__(parent)
        self.with_kernel = with_kernel

    def run(self):
        devices = pcie.list_devices()
        kernel = pcie.kernel_messages(root_run=pcie.default_runner()) if self.with_kernel else None
        self.done.emit((devices, kernel))


class PciePanel(QWidget):
    COLUMNS = (("Adresse", "Address"), ("Steckplatz", "Slot"), ("Gerät", "Device"),
               ("Link max.", "Link max"), ("Link aktuell", "Link current"),
               ("Korrigierbar", "Correctable"), ("Nicht-fatal", "Non-fatal"), ("Fatal", "Fatal"),
               ("Neu seit Start", "New since start"))

    def __init__(self, parent=None):
        super().__init__(parent)
        self._labels = []
        self._devices: list[pcie.PcieDevice] = []
        self._kernel: list[str] = []
        self._kernel_source = ""
        self._baseline: Optional[dict] = None
        self._monitor_started: Optional[datetime] = None
        self._delta: dict = {}
        self._worker: Optional[_ScanWorker] = None
        self._pending_kernel = False
        self._firmware_first: Optional[bool] = None
        self._is_proliant = ipmi.is_proliant()

        layout = QVBoxLayout(self)
        hint = QLabel()
        hint.setWordWrap(True)
        self.bind(hint,
                  "Alle PCIe-Geräte mit maximal möglichem und aktuell ausgehandeltem Link (Generation und Lanes) sowie "
                  "den AER-Fehlerzählern des Kernels. Für die Fehlersuche: „Überwachung starten“, dann einen anderen Test "
                  "(GPU, NVMe, Netzwerk, Gesamttest) laufen lassen – neue Fehler erscheinen je Gerät in der letzten Spalte. "
                  "Ein langsamerer Link kann im Leerlauf normal sein (Energiesparen); weniger Lanes als möglich nicht.",
                  "All PCIe devices with their maximum and currently negotiated link (generation and lanes) and the "
                  "kernel's AER error counters. For troubleshooting: press “Start monitoring”, then run another test "
                  "(GPU, NVMe, network, test plan) – new errors appear per device in the last column. "
                  "A slower link can be normal at idle (power saving); fewer lanes than possible are not.")
        layout.addWidget(hint)

        row = QHBoxLayout()
        self.refresh_btn = QPushButton()
        self.monitor_btn = QPushButton()
        self.kernel_btn = QPushButton()
        self.save_btn = QPushButton()
        self.only_issues = QCheckBox()
        for widget, de, en in ((self.refresh_btn, "Aktualisieren", "Refresh"),
                               (self.monitor_btn, "Überwachung starten", "Start monitoring"),
                               (self.kernel_btn, "Kernel-Meldungen lesen", "Read kernel messages"),
                               (self.save_btn, "Bericht speichern", "Save report"),
                               (self.only_issues, "Nur auffällige Geräte", "Only devices with findings")):
            self.bind(widget, de, en)
            row.addWidget(widget)
        row.addStretch(1)
        layout.addLayout(row)

        self.summary = QLabel()
        self.summary.setWordWrap(True)
        self.summary.setTextFormat(Qt.TextFormat.RichText)
        layout.addWidget(self.summary)

        self.table = QTableWidget(0, len(self.COLUMNS))
        self.table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.table.setAlternatingRowColors(True)
        self.table.verticalHeader().setVisible(False)
        self.table.setSortingEnabled(True)
        header = self.table.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)

        self.kernel_view = QPlainTextEdit()
        self.kernel_view.setReadOnly(True)
        self.kernel_view.setMaximumBlockCount(2000)
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self.table)
        splitter.addWidget(self.kernel_view)
        splitter.setStretchFactor(0, 3)
        splitter.setStretchFactor(1, 1)
        layout.addWidget(splitter, 1)

        self.report_bar = ReportBar()
        layout.addWidget(self.report_bar)

        self.timer = QTimer(self)
        self.timer.setInterval(MONITOR_INTERVAL_MS)
        self.timer.timeout.connect(self._poll)
        self.refresh_btn.clicked.connect(lambda: self.scan(with_kernel=False))
        self.kernel_btn.clicked.connect(lambda: self.scan(with_kernel=True))
        self.monitor_btn.clicked.connect(self.toggle_monitor)
        self.save_btn.clicked.connect(self.save_report)
        self.only_issues.toggled.connect(lambda _: self._populate())
        language_manager.language_changed.connect(self.retranslate)
        for obj in [self, *self.findChildren(QObject)]:
            obj._hardwaretest_skip_tree = True
        self.retranslate()
        self._started = False

    # ----- i18n -----

    def text(self, de: str, en: str) -> str:
        return en if language_manager.language == "en" else de

    def _by_address(self) -> dict[str, pcie.PcieDevice]:
        return {d.address: d for d in self._devices}

    def max_text(self, device: pcie.PcieDevice) -> str:
        """„Link max.“ = Maximum des Links (beide Enden); Geräteangabe, wenn die Gegenstelle begrenzt."""
        own = device.max_link.text()
        limit = pcie.link_limit(device, self._by_address())
        if limit is None or not limit.text() or limit.text() == own or not limit.width:
            return own
        return self.text(f"{limit.text()} (Gerät {own})", f"{limit.text()} (device {own})")

    def bind(self, widget, de: str, en: str) -> None:
        self._labels.append((widget, de, en))

    def retranslate(self, *_) -> None:
        for widget, de, en in self._labels:
            widget.setText(self.text(de, en))
        self.monitor_btn.setText(self.text("Überwachung stoppen", "Stop monitoring") if self._baseline is not None
                                 else self.text("Überwachung starten", "Start monitoring"))
        self.table.setHorizontalHeaderLabels([self.text(de, en) for de, en in self.COLUMNS])
        self._populate()

    # ----- data -----

    def showEvent(self, event) -> None:
        super().showEvent(event)
        if not self._started:
            self._started = True
            self.scan(with_kernel=True)

    def scan(self, with_kernel: bool = False) -> None:
        if self._worker is not None:
            self._pending_kernel = self._pending_kernel or with_kernel
            return
        self.refresh_btn.setEnabled(False)
        self.kernel_btn.setEnabled(False)
        worker = _ScanWorker(with_kernel, self)
        self._worker = worker
        worker.done.connect(self._scanned)
        connect_finished(worker, self._worker_finished)
        worker.start()

    def _worker_finished(self, worker=None) -> None:
        release_worker(self, "_worker", worker)
        self.refresh_btn.setEnabled(True)
        self.kernel_btn.setEnabled(True)
        if self._pending_kernel:
            self._pending_kernel = False
            self.scan(with_kernel=True)

    def _scanned(self, result) -> None:
        devices, kernel = result
        self.set_devices(devices)
        if kernel is not None:
            self._kernel, self._kernel_source = kernel
            if self._kernel_source:
                self._firmware_first = pcie.aer_firmware_first(self._kernel)
            self._show_kernel()
            self._populate()

    def set_devices(self, devices: list[pcie.PcieDevice]) -> None:
        self._devices = devices
        if self._baseline is not None:
            self._delta = pcie.aer_delta(self._baseline, devices)
        self._populate()

    def _poll(self) -> None:
        self.scan(with_kernel=False)

    def toggle_monitor(self) -> None:
        if self._baseline is None:
            self._baseline = pcie.aer_snapshot(self._devices or pcie.list_devices())
            self._monitor_started = datetime.now()
            self._delta = {}
            self.timer.start()
        else:
            self.timer.stop()
            self._baseline = None
        self.retranslate()

    def _show_kernel(self) -> None:
        if not self._kernel_source:
            self.kernel_view.setPlainText(self.text(
                "Kernel-Meldungen nicht lesbar (journalctl/dmesg ohne Berechtigung).",
                "Kernel messages not readable (journalctl/dmesg without permission)."))
            return
        head = self.text(f"PCIe/AER-Meldungen des aktuellen Starts ({self._kernel_source}): {len(self._kernel)}",
                         f"PCIe/AER messages of the current boot ({self._kernel_source}): {len(self._kernel)}")
        body = "\n".join(self._kernel) if self._kernel else self.text("Keine passenden Meldungen.", "No matching messages.")
        self.kernel_view.setPlainText(head + "\n\n" + body)

    # ----- evaluation -----

    def findings(self, device: pcie.PcieDevice) -> tuple[str, list[str]]:
        """Bewertung eines Geräts: Status und Begründungen."""
        notes = []
        status = STATUS_PASSED
        if device.uncorrectable:
            status = STATUS_FAILED
            notes.append(self.text("unkorrigierbare AER-Fehler", "uncorrectable AER errors"))
        new = self._delta.get(device.address, {})
        if new.get("nonfatal") or new.get("fatal"):
            status = STATUS_FAILED
            notes.append(self.text("neue unkorrigierbare Fehler während der Überwachung",
                                   "new uncorrectable errors while monitoring"))
        if device.aer_count("correctable") or new.get("correctable"):
            if status != STATUS_FAILED:
                status = STATUS_WARNING
            notes.append(self.text("korrigierbare AER-Fehler", "correctable AER errors"))
        by_address = self._by_address()
        if pcie.width_reduced(device, by_address):
            if status != STATUS_FAILED:
                status = STATUS_WARNING
            notes.append(self.text("weniger Lanes als beide Seiten können (Karte/Riser/Kabel prüfen)",
                                   "fewer lanes than both ends support (check card/riser/cable)"))
        elif device.max_link.width and device.current_link.width and \
                device.current_link.width < device.max_link.width:
            notes.append(self.text("durch Steckplatz/Switch begrenzt (volle mögliche Breite)",
                                   "limited by slot/switch (full possible width)"))
        if pcie.speed_reduced(device, by_address):
            notes.append(self.text("langsamer als möglich (im Leerlauf oft normal)",
                                   "slower than possible (often normal at idle)"))
        return status, notes

    def overall(self) -> tuple[str, str]:
        devices = [d for d in self._devices if d.has_link or d.has_aer]
        if not devices:
            return STATUS_INFO, self.text("Keine PCIe-Geräte mit Link- oder AER-Daten gefunden.",
                                          "No PCIe devices with link or AER data found.")
        results = [self.findings(d)[0] for d in devices]
        failed, warned = results.count(STATUS_FAILED), results.count(STATUS_WARNING)
        aer_devices = sum(1 for d in devices if d.has_aer)
        text = self.text(
            f"{len(devices)} PCIe-Geräte, {aer_devices} mit AER-Zählern. Fehler: {failed}, Auffällig: {warned}.",
            f"{len(devices)} PCIe devices, {aer_devices} with AER counters. Errors: {failed}, findings: {warned}.")
        if self._firmware_first and self._is_proliant:
            text += self.text(
                " Diese Plattform meldet PCIe-Fehler über die Firmware (Firmware first, Standard bei HPE ProLiant): "
                "Die AER-Zähler hier bleiben deshalb 0. Fehler stehen im iLO-Protokoll – Tab „ProLiant Info“ → IML → "
                "„PCIe-Fehler analysieren“.",
                " This platform reports PCIe errors through firmware (firmware first, default on HPE ProLiant): "
                "the AER counters here therefore stay 0. Errors are in the iLO log – tab “ProLiant Info” → IML → "
                "“Analyze PCIe errors”.")
        elif not aer_devices:
            if self._is_proliant:
                text += self.text(
                    " AER ist nicht aktiv (Firmware/Kernel) – Fehler werden dann nur im iLO-Protokoll sichtbar.",
                    " AER is not active (firmware/kernel) – errors are then only visible in the iLO log.")
            else:
                text += self.text(
                    " Auf dieser Plattform sind keine AER-Zähler verfügbar.",
                    " AER counters are not available on this platform.")
        if self._baseline is not None and self._monitor_started:
            new = sum(sum(v.values()) for v in self._delta.values())
            text += self.text(f" Überwachung seit {self._monitor_started:%H:%M:%S}: {new} neue Fehler.",
                              f" Monitoring since {self._monitor_started:%H:%M:%S}: {new} new errors.")
        status = STATUS_FAILED if failed else STATUS_WARNING if warned else STATUS_PASSED
        if status == STATUS_PASSED and self._firmware_first and self._is_proliant:
            status = STATUS_INFO
        return status, text

    def _populate(self) -> None:
        if not hasattr(self, "table"):
            return
        status, text = self.overall()
        color = {STATUS_FAILED: RED, STATUS_WARNING: YELLOW, STATUS_PASSED: GREEN}.get(status)
        self.summary.setText(f'<span style="color:{color.name()}">{text}</span>' if color else text)
        self.table.setSortingEnabled(False)
        rows = [d for d in self._devices if d.has_link or d.has_aer]
        if self.only_issues.isChecked():
            rows = [d for d in rows if self.findings(d)[0] != STATUS_PASSED or self.findings(d)[1]]
        self.table.setRowCount(len(rows))
        for r, device in enumerate(rows):
            dev_status, notes = self.findings(device)
            new = self._delta.get(device.address, {})
            new_text = ", ".join(f"+{v} {self._kind(k)}" for k, v in new.items()) if new else (
                "0" if self._baseline is not None and device.has_aer else "")
            values = [device.address, device.slot, device.name, self.max_text(device), device.current_link.text()]
            values += ["–" if device.aer.get(k) is None else str(device.aer[k]) for k in pcie.AER_KINDS]
            values.append(new_text)
            for c, value in enumerate(values):
                item = QTableWidgetItem(value)
                if c in (5, 6, 7) and value.isdigit():
                    item.setData(Qt.ItemDataRole.DisplayRole, int(value))
                item.setToolTip("; ".join(notes) if notes else "")
                if c == 4 and pcie.width_reduced(device, self._by_address()):
                    item.setForeground(QBrush(YELLOW))
                if c == 5 and device.aer_count("correctable"):
                    item.setForeground(QBrush(YELLOW))
                if c in (6, 7) and device.aer_count(pcie.AER_KINDS[c - 5]):
                    item.setForeground(QBrush(RED))
                if c == 8 and new:
                    item.setForeground(QBrush(RED if new.get("nonfatal") or new.get("fatal") else YELLOW))
                if c == 0 and dev_status == STATUS_FAILED:
                    item.setForeground(QBrush(RED))
                self.table.setItem(r, c, item)
        self.table.setSortingEnabled(True)

    def _kind(self, kind: str) -> str:
        return {"correctable": self.text("korr.", "corr."), "nonfatal": self.text("nicht-fatal", "non-fatal"),
                "fatal": "fatal"}[kind]

    # ----- report -----

    def build_report(self) -> Report:
        status, summary = self.overall()
        report = Report(test="pcie", title=self.text("PCIe-Diagnose", "PCIe diagnostics"), status=status,
                        summary=summary, started=self._monitor_started, finished=datetime.now())
        if self._monitor_started:
            report.parameters.append((self.text("Überwachung seit", "Monitoring since"),
                                      f"{self._monitor_started:%Y-%m-%d %H:%M:%S}"))
        devices = [d for d in self._devices if d.has_link or d.has_aer]
        header = [self.text(de, en) for de, en in self.COLUMNS] + [self.text("Bewertung", "Assessment")]
        rows = []
        for device in devices:
            _dev_status, notes = self.findings(device)
            new = self._delta.get(device.address, {})
            rows.append([device.address, device.slot, device.name, self.max_text(device), device.current_link.text(),
                         *["–" if device.aer.get(k) is None else device.aer[k] for k in pcie.AER_KINDS],
                         ", ".join(f"+{v} {self._kind(k)}" for k, v in new.items()),
                         "; ".join(notes)])
        report.add_section(self.text("Geräte", "Devices"), "table", rows, header)
        details = []
        for device in devices:
            if device.uncorrectable or device.aer_count("correctable"):
                for kind, values in pcie.aer_details(device.address).items():
                    for name, value in values.items():
                        details.append([device.address, device.name, self._kind(kind), name, value])
        if details:
            report.add_section(self.text("AER-Fehlerarten", "AER error types"), "table", details,
                               [self.text("Adresse", "Address"), self.text("Gerät", "Device"),
                                self.text("Klasse", "Class"), self.text("Fehlerart", "Error type"),
                                self.text("Anzahl", "Count")])
        if self._kernel_source:
            report.add_section(self.text("Kernel-Meldungen (PCIe/AER)", "Kernel messages (PCIe/AER)"), "text",
                               text="\n".join(self._kernel) or self.text("Keine passenden Meldungen.",
                                                                       "No matching messages."),
                               collapsed=len(self._kernel) > 40)
        report.hints.append(self.text(
            "AER-Zähler zählen seit dem Start des Systems. Ein langsamerer Link ist im Leerlauf oft normal; "
            "zur Beurteilung unter Last (GPU-, NVMe- oder Netzwerktest) erneut prüfen.",
            "AER counters count since system start. A slower link is often normal at idle; "
            "check again under load (GPU, NVMe or network test)."))
        return report

    def save_report(self) -> None:
        self.report_bar.publish(self.build_report())
