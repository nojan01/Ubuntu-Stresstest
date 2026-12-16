"""NVENC/NVDEC controls embedded in the NVIDIA tab."""
from datetime import datetime
import json

from PySide6.QtCore import QTimer
from PySide6.QtWidgets import (QComboBox,QFormLayout,QGroupBox,QHBoxLayout,QLabel,
                              QMessageBox,QPlainTextEdit,QPushButton,QSpinBox,QVBoxLayout)
from hardwaretest.core.report import Report, status_label
from hardwaretest.ui.i18n import language_manager
from hardwaretest.core.test_runner import TestParameters
from hardwaretest.tests.video_codec_runner import VideoCodecRunner, vaapi_devices
from hardwaretest.ui.widgets.report_bar import ReportBar


_CODECS = {'h264': 'H.264', 'hevc': 'HEVC (H.265)', 'av1': 'AV1'}
_DIRECTIONS = {'encode': 'Encoder', 'decode': 'Decoder', 'stress': 'Lasttest'}


def _result_label(status):
    if status == 'unsupported':
        return language_manager.tr("Nicht unterstützt")
    if status == 'unavailable':
        return language_manager.tr("Nicht verfügbar")
    return status_label('failed' if status == 'error' else status, language_manager.language)


def _event_line(event):
    """Keep the original event in the HTML report, show the user what was tested."""
    kind = event.get('event')
    if kind == 'gpu':
        gpu = event.get('gpu', '')
        if event.get('values', {}).get('available') is False:
            return f"GPU {gpu} · " + language_manager.tr("GPU-Temperatur und Auslastung werden hier nicht erfasst.")
        return f"GPU {gpu}"
    if kind == 'result':
        codec = event.get('codec', '')
        direction = event.get('direction', '')
        case = f"{_CODECS.get(codec, codec)} {language_manager.tr(_DIRECTIONS.get(direction, direction))}"
        status = event.get('status', '')
        detail = event.get('detail', '').strip().splitlines()
        # FFmpeg also emits follow-up errors when a codec is unsupported.
        reason = detail[0] if detail and status != 'unsupported' else ''
        return ' · '.join(filter(None, (case.strip(), _result_label(status), reason)))
    if kind == 'telemetry':
        line = language_manager.tr("Lasttest nach {seconds} s", seconds=event.get('elapsed', 0))
        streams = [f"{s.get('case', '')} {s['fps']} fps" for s in event.get('streams', []) if s.get('fps')]
        return ' · '.join([line, *streams])
    if kind in ('gpu_end', 'summary', 'cancelled'):
        return ''
    return ' · '.join(f'{key}={value}' for key, value in event.items())


class VideoCodecPanel(QGroupBox):
    def __init__(self, gpu_provider, can_start, parent=None, *, vaapi=False):
        self.backend = 'VA-API' if vaapi else 'NVENC / NVDEC'
        super().__init__(f'Video-Encoder / Decoder ({self.backend})', parent)
        self.gpu_provider = vaapi_devices if vaapi else gpu_provider
        self.can_start = can_start
        self.vaapi = vaapi
        self.device = QComboBox()
        self.device.setProperty("hardwaretest_dynamic", True)
        self.refresh_btn = QPushButton('GPUs suchen') if vaapi else None
        if vaapi:
            self.refresh_btn.clicked.connect(self.refresh_devices)
        self.refresh_devices()
        self._runner = None
        self.started = None
        self.mode = QComboBox()
        for title,value in [('Encoder und Decoder','both'),('Nur Encoder','encode'),('Nur Decoder','decode')]:
            self.mode.addItem(title,value)
        self.codec = QComboBox()
        for title,value in [('Alle (H.264 / HEVC / AV1)','all'),('H.264','h264'),('HEVC','hevc'),('AV1','av1')]:
            self.codec.addItem(title,value)
        self.duration = QSpinBox()
        self.duration.setRange(0,120)
        self.duration.setValue(0)
        self.duration.setSpecialValueText('Nur Funktionsprüfung')
        self.duration.setSuffix(' min / GPU')
        self.streams = QSpinBox()
        self.streams.setRange(1,4)
        self.streams.setValue(2)
        self.start_btn = QPushButton('Videotest starten')
        self.stop_btn=QPushButton('Stoppen')
        self.stop_btn.setEnabled(False)
        self.status = QLabel('Prüft standardmäßig alle erkannten NVIDIA-GPUs. Nicht unterstützte Codecs werden separat ausgewiesen.')
        self.status.setWordWrap(True)
        hint=QLabel('Funktionsprüfung: 720p, 30 Bilder je Codec. Optional anschließend parallele Laststreams; GPUs nacheinander. '
                    'Ein Verarbeitungstest ersetzt keine vollständige Hardwarediagnose.')
        hint.setWordWrap(True)
        form=QFormLayout()
        form.addRow('Prüfung',self.mode)
        form.addRow('Codec',self.codec)
        form.addRow('Zusätzliche Lastdauer',self.duration)
        form.addRow('Parallele Streams / GPU',self.streams)
        form.insertRow(0, 'GPUs für Videotest', self.device)
        if vaapi:
            form.insertRow(1, '', self.refresh_btn)
            self.status.setText('Intel- und AMD-GPUs mit DRM-Rendergerät. Nicht unterstützte Codecs werden separat ausgewiesen.')
        self.status._hardwaretest_runtime_text = True
        self._status_key = self.status.text()
        self._status_values = {}
        language_manager.language_changed.connect(self._translate_status)
        buttons=QHBoxLayout()
        buttons.addWidget(self.start_btn)
        buttons.addWidget(self.stop_btn)
        self.output=QPlainTextEdit()
        self.output.setReadOnly(True)
        self.output.setMaximumBlockCount(1000)
        self.output.setMinimumHeight(110)
        self.report_bar=ReportBar()
        layout=QVBoxLayout(self)
        layout.addWidget(hint)
        layout.addLayout(form)
        layout.addLayout(buttons)
        layout.addWidget(self.status)
        layout.addWidget(self.report_bar)
        layout.addWidget(self.output)
        self.timer=QTimer(self)
        self.timer.setInterval(300)
        self.timer.timeout.connect(self._poll)
        self.start_btn.clicked.connect(self._start)
        self.stop_btn.clicked.connect(self._stop)

    def _set_status(self, key, **values):
        self._status_key = key
        self._status_values = values
        self._translate_status()

    def _translate_status(self):
        self.status.setText(language_manager.tr(self._status_key, **self._status_values))

    def refresh_devices(self):
        selected = self.device.currentData()
        self.device.clear()
        self.device.addItem('Alle Intel-/AMD-GPUs' if self.vaapi else 'Alle NVIDIA-GPUs', None)
        for gpu in self.gpu_provider():
            self.device.addItem(f'{gpu.model} ({gpu.uuid})', gpu.uuid)
        self.device.setCurrentIndex(max(0, self.device.findData(selected)))

    def _selected_devices(self):
        selected = self.device.currentData()
        return [gpu for gpu in self.gpu_provider() if selected is None or gpu.uuid == selected]

    def _start(self):
        if self._runner is not None:
            return
        if not self.can_start():
            QMessageBox.warning(self,'GPU-Test aktiv','Bitte den laufenden GPU-Test zuerst beenden.')
            return
        self._runner=VideoCodecRunner(TestParameters(self.duration.value()*60),self._selected_devices(),
                                      self.codec.currentData(),self.mode.currentData(),self.streams.value())
        try:
            self._runner.start()
        except Exception as exc:
            self._runner=None
            QMessageBox.warning(self,'Videotest nicht gestartet',str(exc))
            return
        self._shown_events = 0
        self.started=datetime.now()
        self.start_btn.setEnabled(False)
        self.stop_btn.setEnabled(True)
        for widget in (self.device,self.codec,self.mode,self.duration,self.streams):
            widget.setEnabled(False)
        self._set_status("Videotest läuft …")
        self.report_bar.set_path(None)
        self.status.setStyleSheet("")
        self.output.clear()
        self.timer.start()

    def _poll(self):
        runner=self._runner
        if runner is None:
            return
        new_events = runner.events[self._shown_events:]
        if new_events:
            bar = self.output.verticalScrollBar()
            position = bar.value()
            follow = position == bar.maximum()
            lines = list(filter(None, map(_event_line, new_events)))
            if lines:
                self.output.appendPlainText('\n'.join(lines))
            bar.setValue(bar.maximum() if follow else position)
            self._shown_events += len(new_events)
        if not runner.is_running() and runner.get_result() is not None:
            self._finish()

    def _stop(self):
        if self._runner is not None:
            self._runner.stop(aborted=True)
            self._finish(cancelled=True)

    def _finish(self,cancelled=False):
        runner=self._runner
        if runner is None:
            return
        self.timer.stop()
        statuses=[r.get('status') for r in runner.results]
        result=runner.get_result()
        if cancelled:
            status='cancelled'
        elif 'error' in statuses or runner.summary is None or (result and result.errors):
            status='failed'
        elif any(s!='passed' for s in statuses) or not statuses:
            status='warning'
        else:
            status='passed'
        labels={'passed':'Prüfungen bestanden','warning':'Nicht vollständig geprüft / nicht unterstützt',
                'failed':'Verarbeitungsfehler – Protokoll prüfen','cancelled':'Abgebrochen'}
        if status in ('passed', 'warning') and statuses:
            self._set_status("{passed} von {total} Prüfungen bestanden",
                             passed=statuses.count('passed'), total=len(statuses))
        else:
            self._set_status(labels[status])
        self.status.setStyleSheet("font-weight: bold;")
        if result and result.errors:
            self.output.appendPlainText('\n'.join(result.errors))
        report=Report(test='vaapi-video' if self.vaapi else 'nvidia-video',title=self.backend,status=status,summary=self.status.text(),
                      started=self.started,finished=datetime.now(),
                      parameters=[('GPU',f'{g.model} / {g.uuid}') for g in runner.gpus]+
                                 [('Codec',runner.codec),('Prüfung',runner.mode),('Lastsekunden / GPU',str(runner.params.duration_seconds)),('Streams',str(runner.streams))],
                      raw_output='\n'.join(json.dumps(e,ensure_ascii=False) for e in runner.events))
        report.add_section('Einzelergebnisse','table',header=['GPU','Codec','Prüfung','Status','Details'],
            rows=[(r.get('gpu',''),_CODECS.get(r.get('codec'), ''),
                   language_manager.tr(_DIRECTIONS.get(r.get('direction'), r.get('direction',''))),
                   _result_label(r.get('status','')),r.get('detail','')) for r in runner.results])
        comparison = list(runner.comparison.rows({g.uuid: g.model for g in runner.gpus}))
        if comparison:
            report.add_section("GPU-Vergleich unter Videolast", "table", rows=comparison,
                               header=["GPU", "PCI", "Streams", "Σ fps (Ø)", "Max °C", "Max W",
                                       "Max MHz", "Max PCIe-Lanes", "Δ zum Modellmedian (ab ±20 %)"])
        report.hints = ['SSIM-Grenze 0.95 für diese Testsequenzen.']
        if any(e.get('values', {}).get('available') is False for e in runner.events):
            report.hints.append(language_manager.tr("Fehlende GPU-Messwerte haben keinen Einfluss auf die Codec-Prüfung."))
        self.report_bar.publish(report)
        self._runner=None
        self.start_btn.setEnabled(True)
        self.stop_btn.setEnabled(False)
        for widget in (self.device,self.codec,self.mode,self.duration,self.streams):
            widget.setEnabled(True)
