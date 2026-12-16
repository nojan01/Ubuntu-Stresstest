"""Manuell abgebrochene Tests werden bis zum Abbruch bewertet (GPU, NVIDIA, DCGM)."""
from __future__ import annotations

import time

import pytest
from PySide6.QtCore import QThread
from PySide6.QtWidgets import QApplication

from hardwaretest.core.test_runner import TestResult
from hardwaretest.tests.nvidia_runner import GpuStressRunner
from hardwaretest.ui.widgets import gpu_panel, nvidia_panel

_APP = QApplication.instance() or QApplication([])


@pytest.fixture(autouse=True)
def report_directory(monkeypatch, tmp_path):
    monkeypatch.setattr("hardwaretest.core.report.report_path",
                        lambda test, *args, **kwargs: tmp_path / f"{test}.html")


def _settle(widget) -> None:
    """Scan-Threads enden lassen und deleteLater abarbeiten, bevor Python das Panel freigibt."""
    deadline = time.monotonic() + 5.0
    # Bis die finished-Slots gelaufen sind und deleteLater alle Worker entfernt hat.
    while widget.findChildren(QThread) and time.monotonic() < deadline:
        _APP.sendPostedEvents(None, 0)
        _APP.processEvents()
        time.sleep(0.001)
    for _ in range(3):
        _APP.sendPostedEvents(None, 0)
        _APP.processEvents()


@pytest.fixture
def keep():
    panels: list = []
    yield panels.append
    for panel in panels:
        _settle(panel)
    panels.clear()


def _result(passed: bool, errors=(), seconds: float = 30.0) -> TestResult:
    return TestResult(passed=passed, errors=list(errors), duration_actual=seconds, exit_code=143 if passed else 1)


class _Runner:
    def __init__(self, result):
        self._result = result
        self._ui_log_lines = ["Zyklus 3, 12 GiB geprüft, Fehler 0"]

    def stop(self, aborted=False):
        pass

    def is_running(self):
        return False

    def get_result(self):
        return self._result


class _FakeGpuStress(_Runner, GpuStressRunner):
    """Erbt nur den Typ für die isinstance-Prüfung im NVIDIA-Panel."""

    def __init__(self, result):
        _Runner.__init__(self, result)


class _FakeDcgm(_Runner):
    output_lines = ("dcgmi output",)
    post_check_lines = ("Die Verbindungsprüfung bestätigt den Abbruch nicht.",)

    def __init__(self, result, counts):
        super().__init__(result)
        self._counts = counts

    def status_counts(self):
        return self._counts

    def evaluation_error(self):
        return None

    def parsed_payload(self):
        return None

    def report_lines(self, language="de"):
        return list(self.output_lines)


def test_vulkan_abort_without_errors_is_green(monkeypatch, keep):
    monkeypatch.setattr(gpu_panel, "list_vulkan_gpus", lambda: [], raising=False)
    panel = gpu_panel.GpuPanel()
    keep(panel)
    panel._runner = _Runner(_result(True, seconds=31.2))
    panel._finish(aborted=True)
    assert "ABGEBROCHEN" in panel.result.text() and "keine Fehler" in panel.result.text() and "31s" in panel.result.text()
    assert "#39d353" in panel.result.styleSheet()


def test_vulkan_abort_with_errors_is_red(monkeypatch, keep):
    monkeypatch.setattr(gpu_panel, "list_vulkan_gpus", lambda: [], raising=False)
    panel = gpu_panel.GpuPanel()
    keep(panel)
    panel._runner = _Runner(_result(False, ["GPU 0: FEHLER: 3 Speicherfehler"]))
    panel._finish(aborted=True)
    assert "1 Fehlermeldung" in panel.result.text()
    assert "#ff6257" in panel.result.styleSheet()


def test_cuda_abort_is_evaluated(monkeypatch, keep):
    monkeypatch.setattr(nvidia_panel, "list_nvidia_gpus", lambda: [])
    panel = nvidia_panel.NvidiaPanel()
    keep(panel)
    panel._runner = _FakeGpuStress(_result(True))
    panel._finish_diagnostic(aborted=True)
    assert "ABGEBROCHEN" in panel.result.text() and "keine Fehler" in panel.result.text()
    panel._runner = _FakeGpuStress(_result(False, ["FEHLER: Rechenergebnis weicht ab"]))
    panel._finish_diagnostic(aborted=True)
    assert "1 Fehlermeldung" in panel.result.text()


@pytest.mark.parametrize("error", [
    "Prozess beendet mit Exit-Code -15",
    "rasdaemon UE: unkorrigierter Speicherfehler",
])
def test_cuda_result_shows_failure_reason_not_in_worker_output(monkeypatch, keep, error):
    monkeypatch.setattr(nvidia_panel.NvidiaPanel, "_scan", lambda self: None)
    panel = nvidia_panel.NvidiaPanel()
    keep(panel)
    panel._runner = _FakeGpuStress(_result(False, [error]))
    panel._finish_diagnostic()
    assert "FEHLGESCHLAGEN" in panel.result.text()
    assert "1 Fehlermeldung" in panel.diag_status.text()
    assert "Fehler 0" in panel.output.toPlainText()
    assert f"FEHLER: {error}" in panel.output.toPlainText()
    html = panel.report_bar.last_path.read_text(encoding="utf-8")
    assert error in html and "Fehler 0" in html and "Exit-Code" in html
    assert panel.report_bar.open_btn.isEnabled()


@pytest.mark.parametrize("passed,aborted", [(True, False), (True, True), (False, True)])
def test_cuda_report_is_written_for_success_and_cancellation(monkeypatch, keep, passed, aborted):
    from datetime import datetime
    monkeypatch.setattr(nvidia_panel.NvidiaPanel, "_scan", lambda self: None)
    panel = nvidia_panel.NvidiaPanel()
    keep(panel)
    panel._stress_started_at = datetime(2026, 12, 13, 11, 0)
    panel._stress_parameters = [("Dauer (geplant)", "10 min"), ("GPU 0", "NVIDIA T4")]
    errors = [] if passed else ["GPU 0: FEHLER: Rechenfehler"]
    panel._runner = _FakeGpuStress(_result(passed, errors))
    panel._finish_diagnostic(aborted=aborted)
    html = panel.report_bar.last_path.read_text(encoding="utf-8")
    expected = "FEHLGESCHLAGEN" if not passed else "ABGEBROCHEN" if aborted else "BESTANDEN"
    assert expected in html and "NVIDIA T4" in html and "10 min" in html
    assert "13.12.2026 11:00:00" in html and "Fehler 0" in html


def test_cuda_report_write_failure_is_visible(monkeypatch, keep):
    monkeypatch.setattr(nvidia_panel.NvidiaPanel, "_scan", lambda self: None)
    def fail_write(report):
        raise OSError("Kein Speicherplatz")
    monkeypatch.setattr("hardwaretest.ui.widgets.report_bar.write_report", fail_write)
    panel = nvidia_panel.NvidiaPanel()
    keep(panel)
    panel._runner = _FakeGpuStress(_result(True))
    panel._finish_diagnostic()
    assert "Kein Speicherplatz" in panel.report_bar.label.text()
    assert panel.report_bar.last_path is None and not panel.report_bar.open_btn.isEnabled()


def test_cuda_watchdog_result_is_warning_in_panel_and_report(monkeypatch, keep):
    from hardwaretest.tests.nvidia_runner import GpuStressIncompleteResult

    monkeypatch.setattr(nvidia_panel.NvidiaPanel, "_scan", lambda self: None)
    panel = nvidia_panel.NvidiaPanel()
    keep(panel)
    result = GpuStressIncompleteResult(False, [], 720.0, 143, ["Zeitwächter"])
    panel._runner = _FakeGpuStress(result)
    panel._finish_diagnostic()
    assert "NICHT VOLLSTÄNDIG" in panel.result.text()
    assert "#ffb52e" in panel.result.styleSheet()
    html = panel.report_bar.last_path.read_text(encoding="utf-8")
    assert "WARNUNG" in html and "143" in html and "Zeitwächter" in html
    assert "FEHLGESCHLAGEN" not in html


def test_cuda_output_preserves_scroll_and_selection_when_polling(monkeypatch, keep):
    monkeypatch.setattr(nvidia_panel.NvidiaPanel, "_scan", lambda self: None)
    panel = nvidia_panel.NvidiaPanel()
    keep(panel)
    panel.resize(800, 700)
    panel.show()
    runner = _FakeGpuStress(None)
    runner._ui_log_lines = [f"GPU 0: Zyklus {n}, Fehler 0" for n in range(100)]
    runner.is_running = lambda: True
    panel._runner = runner
    panel.progress.setRange(0, 0)
    panel._poll_diagnostic()
    _APP.processEvents()
    bar = panel.output.verticalScrollBar()
    assert bar.maximum() > 0
    assert bar.value() == bar.maximum()
    bar.setValue(bar.maximum() // 2)
    position = bar.value()
    cursor = panel.output.textCursor()
    cursor.setPosition(5)
    cursor.setPosition(10, cursor.MoveMode.KeepAnchor)
    panel.output.setTextCursor(cursor)
    bar.setValue(position)
    revision = panel.output.document().revision()
    panel._poll_diagnostic()
    assert panel.output.document().revision() == revision
    assert bar.value() == position
    runner._ui_log_lines.append("GPU 0: Zyklus 100, Fehler 0")
    panel._poll_diagnostic()
    assert bar.value() == position
    assert panel.output.textCursor().selectedText() == cursor.selectedText()
    assert panel.output.toPlainText().endswith(runner._ui_log_lines[-1])
    bar.setValue(bar.maximum())
    runner._ui_log_lines.append("GPU 0: Zyklus 101, Fehler 0")
    panel._poll_diagnostic()
    assert bar.value() == bar.maximum()
    runner._result = _result(True)
    panel._finish_diagnostic()
    assert "BESTANDEN" in panel.result.text()
    panel.close()


@pytest.mark.parametrize("view", ["inventory", "telemetry"])
@pytest.mark.parametrize("gpu_count", [4, 8])
def test_nvidia_live_views_remain_scrollable_during_refresh(monkeypatch, keep, view, gpu_count):
    from dataclasses import replace
    from PySide6.QtCore import QPoint, QPointF, Qt
    from PySide6.QtGui import QWheelEvent
    from PySide6.QtTest import QTest
    from PySide6.QtWidgets import QScrollArea, QStyle, QStyleOptionSlider
    from hardwaretest.core.nvidia import NvidiaGpu

    monkeypatch.setattr(nvidia_panel.NvidiaPanel, "_scan", lambda self: None)
    panel = nvidia_panel.NvidiaPanel()
    keep(panel)
    panel.resize(1000, 700)
    panel.show()
    gpus = [NvidiaGpu(i, f"GPU-{i}", "NVIDIA H200", "620", "13", 140000, 0,
                      40, 100, 700) for i in range(gpu_count)]
    panel._show_gpus(gpus)
    panel._select_all(True)
    for checkbox in panel._gpu_checks.values():
        checkbox.setChecked(True)
    panel._show_telemetry(gpus)
    _APP.processEvents()
    widget = getattr(panel, view)
    if view == "telemetry":
        widget.setMaximumHeight(45)
    scroll = panel.findChild(QScrollArea)
    scroll.ensureWidgetVisible(widget)
    _APP.processEvents()
    bar = widget.verticalScrollBar()
    assert bar.maximum() > 0
    point = widget.viewport().rect().center()
    wheel = QWheelEvent(QPointF(point), QPointF(widget.viewport().mapToGlobal(point)),
                        QPoint(), QPoint(0, -120), Qt.MouseButton.NoButton,
                        Qt.KeyboardModifier.NoModifier, Qt.ScrollPhase.NoScrollPhase, False)
    QApplication.sendEvent(widget.viewport(), wheel)
    _APP.processEvents()
    position = bar.value()
    assert position > 0
    cursor = widget.textCursor()
    cursor.setPosition(0)
    cursor.setPosition(5, cursor.MoveMode.KeepAnchor)
    widget.setTextCursor(cursor)
    bar.setValue(position)
    selected = widget.textCursor().selectedText()
    revision = widget.document().revision()
    panel._show_telemetry(gpus)
    assert widget.document().revision() == revision
    for n in range(3):
        updated = [replace(gpu, temperature_c=41 + n, memory_used_mib=100 + n) for gpu in gpus]
        panel._show_telemetry(updated)
        _APP.processEvents()
        assert bar.value() == position
        assert widget.textCursor().selectedText() == selected
    assert "43" in widget.toPlainText()
    options = QStyleOptionSlider()
    bar.initStyleOption(options)
    handle = bar.style().subControlRect(QStyle.ComplexControl.CC_ScrollBar, options,
                                        QStyle.SubControl.SC_ScrollBarSlider, bar)
    QTest.mousePress(bar, Qt.MouseButton.LeftButton, pos=handle.center())
    assert bar.isSliderDown()
    old_text = widget.toPlainText()
    updated = [replace(gpu, temperature_c=50) for gpu in gpus]
    panel._show_telemetry(updated)
    assert bar.isSliderDown()
    assert widget.toPlainText() == old_text
    QTest.mouseRelease(bar, Qt.MouseButton.LeftButton, pos=handle.center())
    panel._show_telemetry(updated)
    assert "50" in widget.toPlainText()
    panel._stop_monitoring()
    panel._show_telemetry(updated)
    assert bar.value() == position
    panel.close()


def test_dcgm_abort_uses_partial_counts(monkeypatch, keep):
    monkeypatch.setattr(nvidia_panel, "list_nvidia_gpus", lambda: [])
    panel = nvidia_panel.NvidiaPanel()
    keep(panel)
    panel._runner = _FakeDcgm(_result(True), {"pass": 4, "fail": 0, "warn": 1, "skip": 0})
    panel._finish_diagnostic(aborted=True)
    assert "4 Prüfung(en)" in panel.result.text() and "#39d353" in panel.result.styleSheet()
    panel._runner = _FakeDcgm(_result(True), {"pass": 2, "fail": 1, "warn": 0, "skip": 0})
    panel._finish_diagnostic(aborted=True)
    assert "1 fehlgeschlagene" in panel.result.text() and "#ff6257" in panel.result.styleSheet()
    panel._runner = _FakeDcgm(_result(True), {"pass": 0, "fail": 0, "warn": 0, "skip": 0})
    panel._finish_diagnostic(aborted=True)
    assert panel.result.text().startswith("?") and "kein auswertbares Teilergebnis" in panel.diag_status.text()
