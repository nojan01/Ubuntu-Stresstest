"""Zyklischer RAM-Fuelltest: Speicher vollschreiben, verifizieren, freigeben, wiederholen.

Dieses Modul enthaelt:
- ``MemoryFillRunner`` – ``BaseTestRunner``-Adapter fuer die GUI.
- ``__main__``-Block – eigenstaendiges Skript, das vom Runner per
  ``subprocess`` aufgerufen wird.

Der Test allokiert den verfuegbaren Speicher in grossen Bloecken (mmap),
schreibt Bitmuster (0xAA / 0x55), verifiziert, gibt alles frei und
wiederholt den Zyklus bis die eingestellte Dauer abgelaufen ist.
"""

from __future__ import annotations

import sys
import os
from pathlib import Path
from typing import List

from hardwaretest.core.test_runner import BaseTestRunner, TestParameters


def _total_ram_mb() -> int:
    try:
        with open("/proc/meminfo", encoding="utf-8") as f:
            for line in f:
                if line.startswith("MemTotal:"):
                    return int(line.split()[1]) // 1024
    except (OSError, ValueError, IndexError):
        pass
    return 0


def _terminate_grace_for(total_mb: int) -> int:
    """Frist nach SIGTERM: mind. 300 s, ca. 1 s je 2 GB RAM (2 TB -> 1024 s)."""
    return max(300, total_mb // 2048)


class MemoryFillRunner(BaseTestRunner):
    """Runner der den zyklischen RAM-Fuelltest als Subprozess startet."""

    # Freigeben von mehreren hundert GB dauert länger als 10 s; bei TB-RAM
    # wird die Frist in __init__ mit der RAM-Größe skaliert.
    exclusive_ram = True
    terminate_grace_seconds = 300

    def __init__(
        self,
        params: TestParameters,
        memory_mb: int = 0,
        reserve_mb: int = 2048,
        chunk_mb: int = 256,
        pause_seconds: float = 3.0,
        **kwargs,
    ) -> None:
        super().__init__(params, **kwargs)
        self.terminate_grace_seconds = _terminate_grace_for(_total_ram_mb())
        self.memory_mb = memory_mb
        self.reserve_mb = reserve_mb
        self.chunk_mb = chunk_mb
        self.pause_seconds = pause_seconds

    def build_command(self) -> List[str]:
        # Skript-Dauer leicht unter Runner-Watchdog setzen, damit das Script
        # geordnet beendet (Freigabe, Zusammenfassung) bevor der Watchdog
        # SIGTERM sendet. Fallback: bei sehr kurzen Tests gleicher Wert.
        duration = self.params.duration_seconds
        script_duration = duration - 5 if duration > 10 else duration
        if getattr(sys, "frozen", False):
            # Im PyInstaller-Build ist sys.executable das Hardwaretest-
            # Programm und kein allgemeiner Python-Interpreter. Der interne
            # Worker-Schalter startet den RAM-Test im gleichen Bundle.
            cmd = [sys.executable, "--memory-fill-worker"]
        else:
            script = str(Path(__file__).with_name("memory_fill_script.py"))
            cmd = [sys.executable, script]
        cmd += [
            "--duration", str(script_duration),
            "--parent-pid", str(os.getpid()),
            "--reserve-mb", str(self.reserve_mb),
            "--chunk-mb", str(self.chunk_mb),
            "--pause-seconds", str(self.pause_seconds),
        ]
        if self._gate_fd is not None:
            cmd += ["--gate-fd", str(self._gate_fd)]
        if self.memory_mb > 0:
            cmd += ["--memory-mb", str(self.memory_mb)]
        return cmd
