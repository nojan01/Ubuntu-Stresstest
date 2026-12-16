"""Optional NVIDIA DCGM diagnostic runner."""

from __future__ import annotations

import contextlib
import json
import os
import shutil
import signal
import subprocess
import threading
import time
from typing import Callable, Optional, Sequence

from hardwaretest.core import privilege
from hardwaretest.core import dcgm_health
from hardwaretest.core.test_runner import BaseTestRunner, TestExecutionError, TestParameters, TestResult

# Prozesse, die der DCGM-Hostengine für eine Diagnose startet. /proc/<pid>/comm ist
# auf 15 Zeichen gekürzt: all_reduce_perf.bin (NCCL-Test) erscheint als all_reduce_perf.
DCGM_DIAG_PROCESS_NAMES = ("nvvs", "all_reduce_perf")

# Beendet nur die übergebenen PIDs und nur, solange ihr Name noch passt (keine
# wiederverwendete PID). Exit 0: sanft beendet, 2: SIGKILL nötig, 3: läuft weiter.
_CLEANUP_SCRIPT = r'''
match() { c=$(cat "/proc/$1/comm" 2>/dev/null) || return 1
  s=$(sed 's/.*) //' "/proc/$1/stat" 2>/dev/null | cut -c1)
  [ "$s" = Z ] && return 1
  case "$c" in nvvs|all_reduce_perf) return 0;; esac; return 1; }
for p in "$@"; do match "$p" && kill -INT "$p" 2>/dev/null; done
i=0
while [ $i -lt 10 ]; do
  alive=; for p in "$@"; do match "$p" && alive=1; done
  [ -z "$alive" ] && exit 0
  sleep 1; i=$((i+1))
done
for p in "$@"; do match "$p" && kill -KILL "$p" 2>/dev/null; done
sleep 2
for p in "$@"; do match "$p" && exit 3; done
exit 2
'''


def dcgmi_available() -> bool:
    return shutil.which("dcgmi") is not None


def dcgm_leftover_pids(proc_root: str = "/proc") -> list[int]:
    """PIDs laufender DCGM-Diagnoseprozesse (nvvs, NCCL all_reduce_perf)."""
    pids: list[int] = []
    try:
        entries = list(os.scandir(proc_root))
    except OSError:
        return pids
    for entry in entries:
        if not entry.name.isdigit():
            continue
        try:
            with open(os.path.join(entry.path, "comm"), encoding="utf-8", errors="replace") as handle:
                name = handle.read().strip()
            with open(os.path.join(entry.path, "stat"), encoding="utf-8", errors="replace") as handle:
                state = handle.read().rpartition(")")[2].split()[:1]
        except OSError:
            continue
        if name in DCGM_DIAG_PROCESS_NAMES and state != ["Z"]:
            pids.append(int(entry.name))
    return sorted(pids)


class DcgmStartCancelled(TestExecutionError):
    pass


class DcgmDiagnosticRunner(BaseTestRunner):
    # dcgmi bricht die Diagnose nur bei SIGINT über den Hostengine ab; SIGTERM
    # beendet dcgmi allein und lässt nvvs/all_reduce_perf weiterlaufen.
    interrupt_wait_seconds = 30.0
    leftover_wait_seconds = 10.0
    # Laufende Diagnosen dieser App; aufgeräumt wird nur, wenn keine andere mehr läuft.
    _active: "set[DcgmDiagnosticRunner]" = set()
    _active_lock = threading.Lock()

    def __init__(
        self,
        params: TestParameters,
        gpu_indices: Sequence[int],
        run_level: int,
        log_fn=None,
        use_pkexec: bool = False,
        language: str = "de",
        skip_p2p: bool = False,
        expected_uuids: Optional[Sequence[str]] = None,
        cancel_check: Optional[Callable[[], bool]] = None,
    ) -> None:
        if not gpu_indices:
            raise TestExecutionError("Keine NVIDIA-GPU ausgewählt")
        if run_level not in {1, 2, 3, 4}:
            raise TestExecutionError("Ungültige DCGM-Diagnosestufe")
        super().__init__(params, log_fn=log_fn)
        self.gpu_indices = sorted(set(int(index) for index in gpu_indices))
        self.run_level = run_level
        self.language = language
        # PCIe-Peer-to-Peer-Test ueberspringen: bei aktivem IOMMU/ACS oder GPUs an
        # verschiedenen Sockeln schlaegt er mit "buffer mismatch" fehl (kein Defekt).
        self.skip_p2p = skip_p2p
        self.output_lines: list[str] = []
        self.gpu_uuids: list[str] = []
        self.expected_uuids = {uuid.lower() for uuid in expected_uuids} if expected_uuids is not None else None
        self.post_check_lines: list[str] = []
        self._start_cancelled = threading.Event()
        self._cancel_check = cancel_check or (lambda: False)
        self._command_prefix: list[str] = []
        self._find_leftovers: Callable[[], list[int]] = dcgm_leftover_pids
        self._run_privileged: Callable[..., subprocess.CompletedProcess] = subprocess.run
        self._sleep: Callable[[float], None] = time.sleep
        if use_pkexec and not privilege.is_root():
            if privilege.tool() is None:
                raise TestExecutionError(privilege.missing_text(language))
            self._command_prefix = privilege.command_prefix("DCGM-Diagnose")

    def build_command(self) -> list[str]:
        if not dcgmi_available():
            raise TestExecutionError("dcgmi ist nicht installiert")
        entities = ",".join(self.gpu_uuids) if self.gpu_uuids else ",".join(
            f"gpu:{index}" for index in self.gpu_indices)
        return [
            *self._command_prefix,
            "dcgmi",
            "diag",
            "--run",
            str(self.run_level),
            "--entity-id",
            entities,
            # pcie laeuft erst ab Stufe 2; Parametername laut DCGM-Handbuch "test_p2p_on"
            *(["--parameters", "pcie.test_p2p_on=false"] if self.skip_p2p and self.run_level >= 2 else []),
            "--json",
        ]

    def start(self) -> None:
        def text(de: str, en: str) -> str:
            return dcgm_health._text(self.language, de, en)
        self._log(text("Prüfe nvidia-smi und DCGM discovery vor der Diagnose ...",
                       "Checking nvidia-smi and DCGM discovery before diagnosis ..."))
        try:
            self.gpu_uuids, details = dcgm_health.check(self.gpu_indices, self.language)
            if self.expected_uuids is not None and {uuid.lower() for uuid in self.gpu_uuids} != self.expected_uuids:
                raise TestExecutionError(text("GPU-Auswahl hat sich seit der Erkennung geändert; bitte erneut suchen.",
                                              "GPU selection changed since detection; please scan again."))
        except TestExecutionError as exc:
            raise TestExecutionError(
                f"{exc}\n" + text("DCGM-Diagnose nicht gestartet. Bei Bedarf DCGM manuell neu starten: ",
                                  "DCGM diagnosis not started. If needed, restart DCGM manually: ") +
                "sudo systemctl restart nvidia-dcgm"
            ) from exc
        for line in details:
            self._log(line)
        if self._start_cancelled.is_set() or self._cancel_check():
            raise DcgmStartCancelled(text("DCGM-Start abgebrochen.", "DCGM start cancelled."))
        with self._active_lock:
            self._active.add(self)
        try:
            super().start()
        except BaseException:
            with self._active_lock:
                self._active.discard(self)
            raise

    def cancel_start(self) -> None:
        self._start_cancelled.set()

    def _terminate_process(self, grace_seconds: float) -> None:
        process = self._process
        if process is not None and process.poll() is None and not self._broker_job:
            with contextlib.suppress(OSError):
                process.send_signal(signal.SIGINT)
            try:
                process.wait(timeout=self.interrupt_wait_seconds)
                return
            except subprocess.TimeoutExpired:
                self._log(dcgm_health._text(
                    self.language, "dcgmi reagiert nicht auf SIGINT – beende hart.",
                    "dcgmi does not respond to SIGINT – terminating."))
        super()._terminate_process(grace_seconds)

    def _cleanup_leftovers(self) -> list[str]:
        """Beendet nach einem Abbruch verbliebene DCGM-Testprozesse; liefert Protokollzeilen.

        Läuft erst, wenn der eigene dcgmi-Prozess beendet ist, und nur, wenn keine
        andere DCGM-Diagnose dieser App mehr aktiv ist.
        """
        def text(de: str, en: str) -> str:
            return dcgm_health._text(self.language, de, en)
        process = self._process
        if process is not None and process.poll() is None:
            return [text("dcgmi läuft noch – DCGM-Testprozesse werden nicht angetastet.",
                         "dcgmi still running – DCGM test processes are left untouched.")]
        with self._active_lock:
            others = [runner for runner in self._active if runner is not self]
        if others:
            return [text("Eine andere DCGM-Diagnose läuft noch – Aufräumen übersprungen.",
                         "Another DCGM diagnosis is still running – cleanup skipped.")]
        deadline = time.monotonic() + self.leftover_wait_seconds
        pids = self._find_leftovers()
        while pids and time.monotonic() < deadline:
            self._sleep(1.0)
            pids = self._find_leftovers()
        if not pids:
            return [text("Keine DCGM-Testprozesse mehr aktiv.", "No DCGM test processes left.")]
        lines = [text("Noch aktive DCGM-Testprozesse (PID): ", "DCGM test processes still running (PID): ")
                 + ", ".join(str(pid) for pid in pids)]
        command = ["sh", "-c", _CLEANUP_SCRIPT, "hardwaretest-dcgm-cleanup", *(str(pid) for pid in pids)]
        try:
            result = self._run_privileged(privilege.wrap(command, "DCGM-Testprozesse beenden"),
                                          capture_output=True, text=True, timeout=60)
            code = result.returncode
        except (OSError, subprocess.SubprocessError) as exc:
            code = -1
            lines.append(text("Beenden fehlgeschlagen: ", "Termination failed: ") + str(exc))
        if code == 0:
            lines.append(text("Prozesse nach SIGINT beendet.", "Processes stopped after SIGINT."))
        elif code == 2:
            lines.append(text("Prozesse mit SIGKILL beendet.", "Processes killed with SIGKILL."))
        elif code == 3:
            lines.append(text("Prozesse laufen trotz SIGKILL weiter (Treiber blockiert) – Neustart des Systems nötig.",
                              "Processes survive SIGKILL (blocked in the driver) – system reboot required."))
        elif code != -1:
            lines.append(text(f"Beenden fehlgeschlagen (Exit {code}).", f"Termination failed (exit {code})."))
        if shutil.which("systemctl"):
            try:
                restart = self._run_privileged(
                    privilege.wrap(["systemctl", "restart", "nvidia-dcgm"], "DCGM neu starten"),
                    capture_output=True, text=True, timeout=90)
                lines.append(text("DCGM-Dienst neu gestartet." if restart.returncode == 0 else
                                  f"DCGM-Neustart fehlgeschlagen (Exit {restart.returncode}).",
                                  "DCGM service restarted." if restart.returncode == 0 else
                                  f"DCGM restart failed (exit {restart.returncode})."))
                if restart.returncode == 0:
                    self._sleep(3.0)  # Hostengine braucht einen Moment bis zur Nachprüfung.
            except (OSError, subprocess.SubprocessError) as exc:
                lines.append(text("DCGM-Neustart fehlgeschlagen: ", "DCGM restart failed: ") + str(exc))
        remaining = self._find_leftovers()
        lines.append(text("Danach noch aktiv (PID): ", "Still running afterwards (PID): ")
                     + ", ".join(str(pid) for pid in remaining) if remaining else
                     text("Danach keine DCGM-Testprozesse mehr aktiv.", "No DCGM test processes left afterwards."))
        return lines

    def stop(self, aborted: bool = False) -> None:
        super().stop(aborted=aborted)
        with self._active_lock:
            self._active.discard(self)
        if not aborted:
            return
        def text(de: str, en: str) -> str:
            return dcgm_health._text(self.language, de, en)
        for line in self._cleanup_leftovers():
            self._log(line)
        self.post_check_lines = [text("Prüfung nach Abbruch:", "Check after cancellation:")]
        try:
            uuids, details = dcgm_health.check(self.gpu_indices, self.language)
            if {uuid.lower() for uuid in uuids} != {uuid.lower() for uuid in self.gpu_uuids}:
                raise TestExecutionError(text("Die GPU-Auswahl hat sich seit dem Start geändert.",
                                              "The GPU selection has changed since start."))
            self.post_check_lines.extend(details)
        except TestExecutionError as exc:
            self.post_check_lines.append(
                text("Nachprüfung fehlgeschlagen: ", "Follow-up check failed: ") + str(exc) +
                text(". Bei Bedarf DCGM manuell neu starten: ", ". If needed, restart DCGM manually: ") +
                "sudo systemctl restart nvidia-dcgm"
            )
        self.post_check_lines.append(
            text("Die Verbindungsprüfung bestätigt nicht, dass die DCGM-Diagnose beendet wurde.",
                 "The connectivity check does not confirm that the DCGM diagnosis has stopped.")
        )
        for line in self.post_check_lines:
            self._log(line)

    def _stream_output(self) -> None:
        if not self._process or not self._process.stdout:
            return
        for line in self._process.stdout:
            stripped = line.rstrip()
            self.output_lines.append(stripped)
            # dcgmi --json liefert das Ergebnis erst am Ende als Block; Rohzeilen
            # wuerden das Protokoll nur mit JSON fluten -> lesbarer Bericht unten.
            if not stripped.lstrip().startswith(("{", "}", "[", "]", '"')):
                self._log(stripped)
            self._check_line_for_errors(stripped)
        self._process.wait()
        with self._active_lock:
            self._active.discard(self)
        for text in self.report_lines(self.language):
            self._log(text)
        self._finalize_result()

    def parsed_payload(self) -> Optional[object]:
        """Das aus der dcgmi-Ausgabe extrahierte JSON oder None, wenn keins vorliegt."""
        return _extract_json("\n".join(self.output_lines))

    def evaluation_error(self) -> Optional[str]:
        """Begruendung, warum das Ergebnis nicht auswertbar ist (None = auswertbar).

        Erfolg setzt gueltiges JSON und mindestens einen erkannten Teststatus voraus;
        sonst wuerden „0 bestanden, 0 fehlgeschlagen“ faelschlich als bestanden gelten.
        """
        payload = self.parsed_payload()
        if payload is None:
            return "dcgmi lieferte kein auswertbares JSON"
        runtime_error = _lookup(payload, ("runtime_error",))
        if isinstance(runtime_error, str) and runtime_error.strip():
            return "DCGM: " + " ".join(runtime_error.split())
        counts = self.status_counts()
        if sum(counts.values()) == 0:
            return "dcgmi-JSON enthält keinen Teststatus"
        return None

    def status_counts(self) -> dict[str, int]:
        """Count DCGM result states without relying on one schema version."""
        payload = self.parsed_payload()
        counts = {"pass": 0, "fail": 0, "warn": 0, "skip": 0}

        def visit(value: object) -> None:
            if isinstance(value, dict):
                status = value.get("status")
                if isinstance(status, str):
                    normalized = status.casefold()
                    for key in counts:
                        if normalized.startswith(key):
                            counts[key] += 1
                            break
                for nested in value.values():
                    visit(nested)
            elif isinstance(value, list):
                for nested in value:
                    visit(nested)

        if payload is not None:
            visit(payload)
        return counts

    def report_lines(self, language: Optional[str] = None) -> list[str]:
        """Lesbare Textfassung des dcgmi-JSON (Kategorie -> Test -> GPU-Status).

        Faellt auf die Rohausgabe zurueck, wenn kein JSON vorliegt.
        """
        payload = self.parsed_payload()
        if payload is None:
            return list(self.output_lines)
        return format_dcgm_report(payload, language=language or self.language)


_STATUS_SYMBOLS = {"pass": "✓", "fail": "✗", "warn": "!", "skip": "–"}
_STATUS_WORDS = {
    "de": {"pass": "bestanden", "fail": "FEHLGESCHLAGEN", "warn": "Warnung", "skip": "übersprungen"},
    "en": {"pass": "passed", "fail": "FAILED", "warn": "warning", "skip": "skipped"},
}


def _status_key(status: object) -> Optional[str]:
    if not isinstance(status, str):
        return None
    normalized = status.casefold()
    for key in _STATUS_SYMBOLS:
        if normalized.startswith(key):
            return key
    return None


def _messages(value: object) -> list[str]:
    """Normalisiert warnings/info/errors aus den verschiedenen DCGM-Schemaversionen."""
    if value is None or value == "":
        return []
    if isinstance(value, str):
        return [" ".join(value.split())]
    if isinstance(value, dict):
        for key in ("warning", "error", "info", "message", "msg"):
            if isinstance(value.get(key), str):
                text = " ".join(value[key].split())
                if value.get("error_id") not in (None, 0, "0", ""):
                    text += f" (ID {value['error_id']})"
                return [text]
        return [json.dumps(value, ensure_ascii=False)]
    if isinstance(value, list):
        out: list[str] = []
        for item in value:
            out.extend(_messages(item))
        return out
    return [str(value)]


def _find_categories(value: object) -> tuple[Optional[dict], list]:
    """Sucht rekursiv den Block mit ``test_categories`` (DCGM 2.x–4.x) bzw. eine Testliste."""
    if isinstance(value, dict):
        categories = value.get("test_categories")
        if isinstance(categories, list):
            return value, categories
        tests = value.get("tests")
        if isinstance(tests, list) and tests and all(isinstance(t, dict) and "results" in t for t in tests):
            return value, [{"category": value.get("category", ""), "tests": tests}]
        for nested in value.values():
            root, found = _find_categories(nested)
            if found:
                return root, found
    elif isinstance(value, list):
        for nested in value:
            root, found = _find_categories(nested)
            if found:
                return root, found
    return None, []


def _lookup(payload: object, keys: Sequence[str]) -> object:
    """Erster Treffer eines Schluessels im Kopfbereich (nicht innerhalb der Testergebnisse)."""
    if isinstance(payload, dict):
        for key in keys:
            if payload.get(key) not in (None, "", [], {}):
                return payload[key]
        for name, nested in payload.items():
            if name == "test_categories":
                continue
            found = _lookup(nested, keys)
            if found is not None:
                return found
    elif isinstance(payload, list):
        for nested in payload:
            found = _lookup(nested, keys)
            if found is not None:
                return found
    return None


def _entity_label(result: dict) -> str:
    gpu = result.get("gpu_id", result.get("gpu_ids"))
    if gpu not in (None, ""):
        return f"GPU {gpu}"
    entity = result.get("entity_id")
    if entity in (None, ""):
        entity = (result.get("entity") or {}).get("entity_id") if isinstance(result.get("entity"), dict) else None
    if entity in (None, ""):
        return ""
    group = str(result.get("entity_group") or "GPU")
    return f"{group} {entity}"


def format_dcgm_report(payload: object, language: str = "de") -> list[str]:
    words = _STATUS_WORDS.get(language, _STATUS_WORDS["de"])
    de = language != "en"
    _root, categories = _find_categories(payload)

    lines: list[str] = []
    label = "DCGM-Diagnose" if de else "DCGM diagnostic"
    version = _lookup(payload, ("version", "DCGM Version", "dcgm_version"))
    lines.append(f"{label}" + (f" (DCGM {version})" if version else ""))
    driver = _lookup(payload, ("Driver Version Detected", "driver_version", "Driver Version"))
    if driver:
        lines.append(("Treiber: " if de else "Driver: ") + str(driver))
    serials = _lookup(payload, ("GPU Device Serials", "gpu_serials"))
    if isinstance(serials, dict):
        pairs = ", ".join(f"GPU {gpu}: {sn or '?'}" for gpu, sn in serials.items())
        lines.append(("Seriennummern: " if de else "Serial numbers: ") + pairs)
    dev_ids = _lookup(payload, ("GPU Device IDs", "gpu_device_ids"))
    if isinstance(dev_ids, list):
        lines.append(("Geräte-IDs: " if de else "Device IDs: ") + ", ".join(str(d) for d in dev_ids))

    for category in categories:
        if not isinstance(category, dict):
            continue
        lines.append("")
        name_cat = category.get("category") or category.get("name") or "?"
        lines.append(f"[{name_cat}]")
        for test in category.get("tests") or []:
            if not isinstance(test, dict):
                continue
            name = str(test.get("name", "?"))
            results = test.get("results")
            if results in (None, "", []):
                summary = test.get("test_summary") if isinstance(test.get("test_summary"), dict) else {}
                results = [{"status": summary.get("status", test.get("status", "?"))}]
            if not isinstance(results, list):
                results = [results]
            result_keys = set()
            for result in results:
                if not isinstance(result, dict):
                    continue
                key = _status_key(result.get("status"))
                result_keys.add(key)
                symbol = _STATUS_SYMBOLS.get(key, "?") if key else "?"
                status_text = words[key] if key else str(result.get("status", "?"))
                target = _entity_label(result)
                lines.append(f"  {symbol} {name}{' – ' + target if target else ''}: {status_text}")
                for text in _messages(result.get("warnings")):
                    lines.append(("      Warnung: " if de else "      Warning: ") + text)
                for text in _messages(result.get("errors")):
                    lines.append(("      Fehler: " if de else "      Error: ") + text)
                for text in _messages(result.get("info")):
                    lines.append("      Info: " + text)
            # DCGM 4: Gesamtstatus des Tests kann schlechter als die GPU-Einzelergebnisse
            # sein (Fail im test_summary bei bestandenen GPUs) -> sichtbar machen.
            summary = test.get("test_summary") if isinstance(test.get("test_summary"), dict) else None
            if summary and test.get("results") not in (None, "", []):
                summary_key = _status_key(summary.get("status"))
                extra = [(k, _messages(summary.get(k))) for k in ("errors", "warnings")]
                rank = {"pass": 0, "skip": 1, "warn": 2, "fail": 3}
                worst = max((rank.get(k, 0) for k in result_keys), default=0)
                if summary_key and (rank[summary_key] > worst or any(texts for _k, texts in extra)):
                    symbol = _STATUS_SYMBOLS.get(summary_key, "?")
                    lines.append(f"  {symbol} {name} – {'Gesamt' if de else 'overall'}: {words[summary_key]}")
                    for k, texts in extra:
                        prefix = ("      Fehler: " if de else "      Error: ") if k == "errors" else (
                            "      Warnung: " if de else "      Warning: ")
                        lines.extend(prefix + t for t in texts)

    for key_name in ("errors", "warnings"):
        texts = _messages(_lookup(payload, (key_name,)))
        if texts:
            lines.append("")
            lines.append(("Fehler:" if key_name == "errors" else "Warnungen:") if de else key_name.capitalize() + ":")
            lines.extend("  " + t for t in texts)

    runtime_error = _lookup(payload, ("runtime_error",))
    if isinstance(runtime_error, str) and runtime_error.strip():
        lines.append("")
        lines.append(("DCGM-Fehler: " if de else "DCGM error: ") + " ".join(runtime_error.split()))
    if not categories and not runtime_error:
        lines.append("")
        lines.append("Unbekanntes Ergebnisformat – Rohdaten:" if de else "Unknown result format – raw data:")
        lines.append(json.dumps(payload, indent=2, ensure_ascii=False))
    return lines


def failed_checks(payload: object) -> list[str]:
    """Namen der Prüfungen mit Status Fail, z. B. ``["pcie (GPU 0)", "memory (Gesamt)"]``."""
    _root, categories = _find_categories(payload)
    names: list[str] = []
    for category in categories:
        if not isinstance(category, dict):
            continue
        for test in category.get("tests") or []:
            if not isinstance(test, dict):
                continue
            name = str(test.get("name", "?"))
            results = test.get("results")
            if isinstance(results, dict):
                results = [results]
            for result in results if isinstance(results, list) else []:
                if isinstance(result, dict) and _status_key(result.get("status")) == "fail":
                    target = _entity_label(result)
                    names.append(f"{name} ({target})" if target else name)
            summary = test.get("test_summary") if isinstance(test.get("test_summary"), dict) else None
            if (summary and _status_key(summary.get("status")) == "fail") or (
                    not results and _status_key(test.get("status")) == "fail"):
                if not any(n == name or n.startswith(name + " (") for n in names):
                    names.append(name)
    return names


def _extract_json(output: str) -> Optional[object]:
    start = output.find("{")
    end = output.rfind("}")
    if start < 0 or end < start:
        return None
    try:
        return json.loads(output[start:end + 1])
    except json.JSONDecodeError:
        return None


def cuda_driver_available() -> bool:
    """True, wenn die CUDA-Treiberbibliothek (Teil des NVIDIA-Treibers) da ist."""
    import ctypes

    try:
        ctypes.CDLL("libcuda.so.1")
    except OSError:
        return False
    return True


class GpuStressIncompleteResult(TestResult):
    incomplete = True

    @property
    def status_text(self) -> str:
        return super().status_text if self.errors else "NICHT VOLLSTÄNDIG GEPRÜFT"


class GpuStressRunner(BaseTestRunner):
    """GPU-Lasttest (Rechenlast + VRAM-Muster) über die CUDA-Treiber-API."""

    # CUDA-Initialisierung und das Ende des letzten Prüfzyklus liegen außerhalb
    # der im Worker gemessenen Lastzeit; beim Timeout bleibt das Ergebnis negativ.
    watchdog_slack_seconds = 120

    def __init__(
        self,
        params: TestParameters,
        gpu_indices: Sequence[int],
        memory_percent: int = 80,
        log_fn=None,
    ) -> None:
        if not gpu_indices:
            raise TestExecutionError("Keine NVIDIA-GPU ausgewählt")
        super().__init__(params, log_fn=log_fn)
        self.gpu_indices = sorted(set(int(index) for index in gpu_indices))
        self.memory_percent = memory_percent
        self._watchdog_terminated = False

    def start(self) -> None:
        self._watchdog_terminated = False
        super().start()

    def _terminate_process(self, grace_seconds: float) -> None:
        if (threading.current_thread() is self._watchdog_thread
                and self._process is not None and self._process.poll() is None):
            self._watchdog_terminated = True
        super()._terminate_process(grace_seconds)

    def _build_result(self) -> None:
        had_output_errors = bool(self._collected_errors)
        super()._build_result()
        result = self._result
        if (result is None or self._aborted or not self._watchdog_terminated
                or result.exit_code not in (-signal.SIGTERM, 128 + signal.SIGTERM)):
            return
        if not had_output_errors:
            synthetic = f"Prozess beendet mit Exit-Code {result.exit_code}"
            result.errors[:] = [error for error in result.errors if error != synthetic]
        result.passed = False
        result.warnings.append("GPU-Lasttest durch Zeitwächter beendet; Abschluss nicht bestätigt.")
        self._result = GpuStressIncompleteResult(**vars(result))

    def build_command(self) -> list[str]:
        import sys
        from pathlib import Path

        if not cuda_driver_available():
            raise TestExecutionError(
                "libcuda.so.1 nicht gefunden – NVIDIA-Treiber mit CUDA-Unterstützung nötig"
            )
        duration = self.params.duration_seconds
        script_duration = duration - 5 if duration > 10 else duration
        if getattr(sys, "frozen", False):
            cmd = [sys.executable, "--gpu-stress-worker"]
        else:
            cmd = [sys.executable, str(Path(__file__).with_name("gpu_stress_script.py"))]
        return [*cmd, "--gpus", ",".join(str(index) for index in self.gpu_indices), "--duration", str(script_duration), "--memory-percent", str(self.memory_percent)]

    def _check_line_for_errors(self, line: str) -> None:
        if "FEHLER" in line:
            self._remember_error(line.strip())
            return
        super()._check_line_for_errors(line)
