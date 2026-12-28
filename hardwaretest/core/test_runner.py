"""Generic helpers for launching long-running stress tools."""

from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
import shutil
import os
import re
import subprocess
import threading
import time
from pathlib import Path
from typing import Callable, List, Optional, Union

from hardwaretest.core import ras, session_log
from hardwaretest.core.paths import system_tool_env
from hardwaretest.tests.memory_fill_guard import acquire_gate, RamFillBusy


LogCallback = Callable[[str], None]


# ---------------------------------------------------------------------------
# Fehler-Keywords fuer automatische Ergebnisbewertung
# ---------------------------------------------------------------------------

_FAILURE_PATTERNS = [
    re.compile(r"FATAL", re.IGNORECASE),
    re.compile(r"hardware\s+error", re.IGNORECASE),
    re.compile(r"hardware\s+failure", re.IGNORECASE),
    re.compile(r"rounding\s+(was\s+)?error", re.IGNORECASE),
    re.compile(r"ILLEGAL SUMOUT", re.IGNORECASE),
    re.compile(r"ECC\s+error", re.IGNORECASE),
    re.compile(r"mismatch", re.IGNORECASE),
    re.compile(r"failed(?!\s*:\s*0\b)", re.IGNORECASE),
    re.compile(r"SIGKILL|SIGSEGV|SIGBUS", re.IGNORECASE),
    re.compile(r"out\s+of\s+memory", re.IGNORECASE),
    re.compile(r"machine\s+check", re.IGNORECASE),
    # fio-spezifische Fehlermeldungen
    re.compile(r"verify:\s*bad\s+header", re.IGNORECASE),
    re.compile(r"verify\s+failed", re.IGNORECASE),
    re.compile(r"crc\d*[a-z]*:\s*verify", re.IGNORECASE),
    re.compile(r"io_u\s+error", re.IGNORECASE),
    re.compile(r"verify_header", re.IGNORECASE),
    re.compile(r"data\s+direction\s+mismatch", re.IGNORECASE),
    re.compile(r"short\s+read", re.IGNORECASE),
    re.compile(r"I/O\s+error", re.IGNORECASE),
    re.compile(r"medium\s+error", re.IGNORECASE),
    re.compile(r"unrecovered\s+read\s+error", re.IGNORECASE),
    # HPE RAID-Controller / SCSI-Fehler
    re.compile(r"sense\s+key.*(?:HARDWARE|MEDIUM|ABORTED)", re.IGNORECASE),
    re.compile(r"SCSI\s+error", re.IGNORECASE),
    re.compile(r"drive\s+(?:fault|failure)", re.IGNORECASE),
    re.compile(r"predictive\s+failure", re.IGNORECASE),
    # Deutschsprachige Ausgaben der integrierten Speichertests
    re.compile(r"^(?!.*keine\s+fehler\s+gefunden).*fehler\s+gefunden", re.IGNORECASE),
    re.compile(r"verifikationsfehler", re.IGNORECASE),
    re.compile(r"speicherfehler", re.IGNORECASE),
]



# Rückgabecodes, die bei einem ausdrücklich vom Bediener abgebrochenen
# Subprozess entstehen können (direktes Signal oder 128 + Signalnummer).
# fio beendet sich nach SIGTERM/SIGINT selbst mit Exit-Code 128.
_TERMINATED_EXIT_CODES = {-15, -9, -2, 128, 143, 137, 130}
_MAX_STORED_ERRORS = 200
RAS_UNREADABLE = "rasdaemon: Ereignisse konnten nicht gelesen werden."


@dataclass
class TestResult:
    """Ergebnis eines abgeschlossenen Tests."""
    passed: bool
    errors: List[str]
    duration_actual: float
    exit_code: Optional[int]
    # Hinweise, die das Ergebnis nicht verschlechtern (z. B. korrigierte Hardwarefehler).
    warnings: List[str] = field(default_factory=list)
    abort_reason: str = ""

    @property
    def status_text(self) -> str:
        if self.abort_reason and self.passed:
            return f"ABGEBROCHEN ({self.abort_reason})"
        if self.passed:
            return "BESTANDEN ✓"
        return f"FEHLER GEFUNDEN ✗ ({len(self.errors)} Treffer)"

    @property
    def status_emoji(self) -> str:
        return "✓" if self.passed else "✗"


@dataclass
class TestParameters:
    duration_seconds: int
    cpu_cores: Optional[int] = None
    memory_bytes: Optional[int] = None
    nice_level: int = 19
    cpu_mask: Optional[str] = None


class TestExecutionError(RuntimeError):
    pass


PathLike = Union[str, Path]


class BaseTestRunner:
    """Provides lifecycle, stdout/stderr collection and result evaluation for CLI tools."""

    _use_watchdog = True
    # Zeit zwischen SIGTERM und SIGKILL nach Ablauf der Testzeit.
    terminate_grace_seconds = 10
    # Zeit zwischen SIGTERM und SIGKILL bei stop() durch den Bediener.
    stop_grace_seconds = 10
    # Zusätzliche Wartezeit vor dem Watchdog-Abbruch für Programme mit eigener Zeitsteuerung.
    watchdog_slack_seconds = 0

    def __init__(
        self,
        params: TestParameters,
        log_fn: Optional[LogCallback] = None,
        work_dir: Optional[PathLike] = None,
    ) -> None:
        self.params = params
        # Name im Sitzungsprotokoll; jede Ausgabezeile landet dort mit Zeitstempel.
        self.log_name = type(self).__name__.removesuffix("Runner").lstrip("_") or "Test"
        self._user_log = log_fn or (lambda msg: None)
        self._log = self._log_line
        self._process: Optional[subprocess.Popen[str]] = None
        self._start_time: Optional[float] = None
        self._stdout_thread: Optional[threading.Thread] = None
        self._watchdog_thread: Optional[threading.Thread] = None
        self._watchdog_cancel = threading.Event()
        self._work_dir = str(work_dir) if work_dir else None
        self._collected_errors: List[str] = []
        self._result: Optional[TestResult] = None
        self._aborted = False
        self.abort_reason = ""
        # Das Ergebnis wird genau einmal erstellt – egal ob stop(), Watchdog
        # oder der Ausgabe-Thread zuerst das Prozessende feststellt.
        self._finalize_lock = threading.RLock()
        self._finalized = False
        # Wartezeit auf den Ausgabe-Thread nach Prozessende (gepufferte Zeilen).
        self.output_join_timeout = 10.0
        # Optional: gemeinsame Root-Sitzung (eine pkexec-Autorisierung).
        self.root_broker = None
        self._broker_job: Optional[str] = None
        self._dropped_error_count = 0
        # rasdaemon-Stand beim Start; am Ende werden neue Hardwarefehler ausgewertet.
        self.check_ras = True
        self._ras_baseline: Optional[dict] = None
        self._ras_lock = threading.Lock()
        self._ras_errors: List[str] = []
        self._ras_warnings: List[str] = []
        # rasdaemon vorhanden, aber Stand beim Start nicht lesbar → Warnung im Ergebnis.
        self._ras_unreadable = False

    def _log_line(self, message: str) -> None:
        if "\ufffd" in message and not self._finalized:
            self._remember_error("Unvollständige Testausgabe: ungültiges UTF-8")
        session_log.write(self.log_name, message)
        # Der Aufrufer (z. B. Gesamttest) protokolliert dieselbe Zeile nicht noch einmal.
        with session_log.quiet():
            self._user_log(message)

    def build_command(self) -> List[str]:  # pragma: no cover - abstract hook
        raise NotImplementedError

    exclusive_ram = False
    reserved_gate: Optional[int] = None
    _gate_fd: Optional[int] = None

    def _release_gate(self) -> None:
        with self._finalize_lock:
            fd, self._gate_fd = self._gate_fd, None
            if fd is not None:
                os.close(fd)

    def start(self) -> None:
        if self.is_running() or not self.wait_finished(timeout=0):
            raise TestExecutionError("Test läuft bereits")
        try:
            self._gate_fd = acquire_gate(exclusive=self.exclusive_ram, inherited=self.reserved_gate)
        except (RamFillBusy, OSError) as exc:
            raise TestExecutionError(str(exc)) from exc
        try:
            self._start_process()
        except BaseException:
            self._watchdog_cancel.set()
            if self._broker_job:
                self.root_broker.kill(self._broker_job)
                self.root_broker.done(self._broker_job)
                self._broker_job = None
            if self._process and self._process.poll() is None:
                self._terminate_process(self.stop_grace_seconds)
            self._release_gate()
            self._cleanup_after_output()
            raise

    def _start_process(self) -> None:
        self._watchdog_cancel = threading.Event()
        self._watchdog_thread = None
        self._process = None
        self._dropped_error_count = 0
        self._collected_errors = []
        self._result = None
        self._finalized = False
        self._aborted = False
        self.abort_reason = ""
        cmd = self.build_command()
        self._ras_errors = []
        self._ras_warnings = []
        self._ras_unreadable = False
        self._ras_baseline = None
        if self.check_ras:
            self._ras_baseline = ras.snapshot(self._ras_runner())
            self._ras_unreadable = self._ras_baseline is None and ras.rasdaemon_installed()
        if self.root_broker is not None:
            self._broker_job = self._submit_to_broker(cmd)
            self._log(f"Starte (root): {' '.join(cmd)}")
            cmd = self.root_broker.relay_command(self._broker_job)
        else:
            self._log(f"Starte: {' '.join(cmd)}")
        self._start_time = time.time()
        # Avoid Python callbacks between fork and exec in a threaded Qt process.
        if not shutil.which(cmd[0]):
            raise FileNotFoundError(cmd[0])
        env = system_tool_env() if cmd[0] == "fio" or "stress-ng" in cmd else None
        if os.path.isfile("/usr/bin/setpriv"):
            cmd = ["/usr/bin/setpriv", "--pdeathsig", "TERM", "--", *cmd]
        self._process = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            stdin=subprocess.PIPE,
            text=True,
            cwd=self._work_dir, env=env,
            encoding="utf-8", errors="replace",
            pass_fds=(self._gate_fd,) if self.exclusive_ram else (),
        )
        session_log.test_started(str(id(self)), self.log_name, " ".join(str(part) for part in cmd))
        self._stdout_thread = threading.Thread(target=self._read_until_finished, daemon=True)
        self._stdout_thread.start()
        # Watchdog: beendet den Prozess automatisch nach der eingestellten Dauer
        if self._use_watchdog and self.params.duration_seconds > 0:
            self._watchdog_thread = threading.Thread(
                target=self._watchdog_timer, daemon=True
            )
            self._watchdog_thread.start()

    def _read_until_finished(self) -> None:
        process = self._process
        try:
            self._stream_output()
        except Exception as exc:
            # A parser or UI callback must never leave a process with no reader.
            message = f"Unvollständige Testausgabe ({type(exc).__name__}): {exc}"
            self._remember_error(message)
            if process and process.poll() is None:
                # Privileged helpers observe EOF on their control pipe.
                with contextlib.suppress(OSError):
                    if process.stdin:
                        process.stdin.close()
                with contextlib.suppress(Exception):
                    self._terminate_process(self.stop_grace_seconds)
                if process.poll() is None:
                    try:
                        process.kill()
                        process.wait(timeout=5)
                    except (OSError, subprocess.TimeoutExpired) as stop_error:
                        self._remember_error(f"Prozessende nicht bestätigt: {stop_error}")
            if self._result is None:
                with contextlib.suppress(Exception):
                    BaseTestRunner._finalize_result(self)
            if self._result is None:
                self._result = TestResult(False, [message], 0, process.returncode if process else None)
        finally:
            self._watchdog_cancel.set()
            self._release_gate()
            self._cleanup_after_output()

    def _cleanup_after_output(self) -> None:
        """Release runner-specific resources even after a broken output stream."""

    def _submit_to_broker(self, cmd: List[str]) -> str:
        """Auftrag an die Root-Sitzung übergeben; liefert die Job-Kennung."""
        return self.root_broker.submit(cmd)

    def _terminate_process(self, grace_seconds: float) -> None:
        """Beendet den Testprozess (bei Broker-Jobs die Root-Prozessgruppe) und wartet."""
        process = self._process
        if process is None or process.poll() is not None:
            return
        if self._broker_job and self.root_broker is not None:
            with contextlib.suppress(Exception):
                self.root_broker.kill(self._broker_job, grace_seconds=grace_seconds)
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=grace_seconds + 5)
            if process.poll() is None:
                process.kill()
            return
        process.terminate()
        try:
            process.wait(timeout=grace_seconds)
        except subprocess.TimeoutExpired:
            self._log("Prozess reagiert nicht auf SIGTERM – sende SIGKILL.")
            process.kill()
            with contextlib.suppress(subprocess.TimeoutExpired):
                process.wait(timeout=5)

    def _join_output_thread(self, timeout: Optional[float]) -> bool:
        thread = self._stdout_thread
        if thread is None or thread is threading.current_thread():
            return True
        thread.join(timeout=timeout)
        return not thread.is_alive()

    def stop(self, aborted: bool = False) -> None:
        if aborted:
            self._aborted = True
        self._watchdog_cancel.set()
        if self._process and self._process.poll() is None:
            self._log("Stoppe Test...")
            self._terminate_process(self.stop_grace_seconds)
        # Erst alle gepufferten Ausgabezeilen auswerten, dann genau einmal finalisieren.
        if self._process is not None:
            self._join_output_thread(self.output_join_timeout)
        self._finalize_result()
        self._process = None
        self._start_time = None

    def is_running(self) -> bool:
        """True, bis der Prozess beendet *und* das Ergebnis erstellt ist."""
        process = self._process
        if process is None:
            return False
        return self._result is None or process.poll() is None

    def wait_finished(self, timeout: Optional[float] = None) -> bool:
        """Wartet auf Ausgabe- und Watchdog-Thread; True, wenn beide beendet sind."""
        deadline = None if timeout is None else time.monotonic() + timeout
        finished = True
        for thread in (self._stdout_thread, self._watchdog_thread):
            if thread is None or thread is threading.current_thread():
                continue
            remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
            thread.join(timeout=remaining)
            finished = finished and not thread.is_alive()
        return finished

    def progress(self) -> float:
        if not self._start_time or self.params.duration_seconds <= 0:
            return 0.0
        elapsed = time.time() - self._start_time
        return min(1.0, elapsed / self.params.duration_seconds)

    def get_result(self) -> Optional[TestResult]:
        """Gibt das Testergebnis zurueck (nur verfuegbar nach Testende)."""
        return self._result

    def _check_line_for_errors(self, line: str) -> None:
        """Prueft eine Ausgabezeile auf bekannte Fehler-Keywords."""
        for pattern in _FAILURE_PATTERNS:
            if pattern.search(line):
                self._remember_error(line.strip())
                break

    def _remember_error(self, line: str) -> None:
        if len(self._collected_errors) < _MAX_STORED_ERRORS:
            self._collected_errors.append(line)
        else:
            self._dropped_error_count += 1
            keep_head = _MAX_STORED_ERRORS // 2
            self._collected_errors = [
                *self._collected_errors[:keep_head],
                f"... {self._dropped_error_count} weitere Fehler unterdrueckt ...",
                *self._collected_errors[keep_head + 2 :],
                line,
            ]

    def _finalize_result(self) -> None:
        """Erstellt das TestResult nach Abschluss des Tests (idempotent)."""
        with self._finalize_lock:
            if self._finalized:
                return
            self._watchdog_cancel.set()
            self._finalized = True
            try:
                self._build_result()
            except Exception as exc:
                self._result = TestResult(False, [*self._collected_errors, f"Auswertung fehlgeschlagen: {exc}"],
                                          0, self._process.returncode if self._process else None)
            result = self._result
            if result is not None:
                for error in result.errors[:20]:
                    session_log.write(self.log_name, "FEHLER: " + error, important=True)
                session_log.test_finished(
                    str(id(self)), self.log_name,
                    f"{result.status_text}, "
                    f"Exit-Code {result.exit_code}, {result.duration_actual:.0f} s")

    def _process_finished(self) -> bool:
        process = self._process
        if process is None:
            return True
        poll = getattr(process, "poll", None)
        return poll is None or poll() is not None

    def _build_result(self) -> None:
        if self._broker_job and self._process_finished():
            self.root_broker.done(self._broker_job)
            self._broker_job = None
        elapsed = 0.0
        if self._start_time:
            elapsed = time.time() - self._start_time
        exit_code = self._process.returncode if self._process else None
        if self._ras_baseline is not None and self._process_finished():
            self._collect_ras()
        if self._ras_unreadable and RAS_UNREADABLE not in self._ras_warnings:
            self._ras_warnings.append(RAS_UNREADABLE)
        # Nicht-Null Exit-Code als Fehler werten
        non_zero_exit = exit_code is not None and exit_code != 0
        # Bei bewusstem Abbruch durch den Benutzer wurde der Prozess von uns
        # per Signal beendet (z. B. SIGTERM). Dieses Beenden-Signal nicht als
        # echten Fehler werten – nur tatsaechlich erkannte Fehler zaehlen.
        if self._aborted and (
            exit_code is None or exit_code == 0 or exit_code in _TERMINATED_EXIT_CODES
        ):
            non_zero_exit = False
        has_errors = len(self._collected_errors) > 0 or non_zero_exit or bool(self._ras_errors)
        if non_zero_exit and not self._collected_errors:
            self._remember_error(f"Prozess beendet mit Exit-Code {exit_code}")
        self._result = TestResult(
            passed=not has_errors,
            errors=[*self._collected_errors, *self._ras_errors],
            duration_actual=elapsed,
            exit_code=exit_code,
            warnings=list(self._ras_warnings),
            abort_reason=(self.abort_reason or "Manuell gestoppt") if self._aborted else "",
        )

    def _ras_runner(self):
        if self.root_broker is not None:
            return self.root_broker.run
        return ras.default_runner()

    def _collect_ras(self) -> None:
        """Neue rasdaemon-Ereignisse einmalig nach Testende lesen.

        Unkorrigierbare Fehler lassen den Test fehlschlagen, korrigierte sind Warnungen.
        """
        with self._ras_lock:
            baseline, self._ras_baseline = self._ras_baseline, None
            if baseline is None:
                return
            report = ras.new_events(baseline, self._ras_runner())
            if report is None:
                self._ras_warnings.append(RAS_UNREADABLE)
                return
            for event in report.corrected:
                self._log("Warnung: " + event.describe())
                self._ras_warnings.append(event.describe())
            for event in report.uncorrected:
                self._log(event.describe())
                self._ras_errors.append(event.describe())

    def _watchdog_timer(self) -> None:
        """Wartet die eingestellte Testdauer ab und beendet den Prozess automatisch."""
        duration = self.params.duration_seconds
        if self._watchdog_cancel.wait(timeout=duration + self.watchdog_slack_seconds):
            return
        if self._process and self._process.poll() is None:
            self._log(
                f"Testzeit ({duration}s) abgelaufen – Prozess wird automatisch beendet."
            )
            try:
                self._terminate_process(self.terminate_grace_seconds)
            except PermissionError:
                self.stop(aborted=True)

    def _stream_output(self) -> None:
        process = self._process
        if not process or not process.stdout:
            return
        for line in process.stdout:
            stripped = line.rstrip()
            self._log(stripped)
            self._check_line_for_errors(stripped)
        process.wait()
        if self._finalized:
            return  # stop() hat das Ergebnis bereits erstellt
        self._finalize_result()
        if self._result and not self._aborted:
            self._log(f"Test beendet – Ergebnis: {self._result.status_text}")
        else:
            self._log("Test beendet.")
