"""Helpers to inspect memory, CPU, temperature and ECC information."""

from __future__ import annotations

from dataclasses import dataclass, field
import contextlib
import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Dict, List, Optional, Tuple

import psutil

from hardwaretest.core import distro
from hardwaretest.core import privilege
from hardwaretest.tests.memory_fill_guard import ram_fill_lock
from hardwaretest.tests.memory_fill_policy import DEFAULT_RESERVE_MB


# ---------------------------------------------------------------------------
# Temperature helpers
# ---------------------------------------------------------------------------

@dataclass
class CpuTemperature:
    """Snapshot of CPU temperature readings."""
    current: float = 0.0
    high: float = 0.0
    critical: float = 0.0
    label: str = ""
    chip_name: str = ""  # Hardware-Sensor-Gruppe (z.B. "coretemp", "acpitz")
    socket: int = -1  # Sockel aus "Package id N" (coretemp), -1 = unbekannt


def cpu_sockets(cpu_root: Path = Path("/sys/devices/system/cpu")) -> List[int]:
    """Sortierte Sockel-IDs (physical_package_id) aller Online-CPUs."""
    sockets = set()
    for path in cpu_root.glob("cpu[0-9]*/topology/physical_package_id"):
        with contextlib.suppress(OSError, ValueError):
            sockets.add(int(path.read_text().strip()))
    return sorted(sockets)


def read_cpu_temperatures() -> List[CpuTemperature]:
    """Read CPU temperatures via psutil or fallback to sysfs."""
    results: List[CpuTemperature] = []
    try:
        temps = psutil.sensors_temperatures()
    except (AttributeError, RuntimeError):
        temps = {}

    # psutil liefert z.B. {"coretemp": [...], "k10temp": [...]}
    for chip_name in ("coretemp", "k10temp", "zenpower", "cpu_thermal", "acpitz"):
        if chip_name in temps:
            # coretemp liefert je Sockel "Package id N", gefolgt von dessen
            # Cores. Core-IDs sind auf Xeons lueckenhaft und je Sockel
            # verschieden, daher den Sockel hier mitgeben.
            socket = -1
            amd_marker = None
            for entry in temps[chip_name]:
                label = entry.label or chip_name
                parts = label.split()
                if chip_name in ("k10temp", "zenpower") and temps[chip_name]:
                    if amd_marker is None:
                        amd_marker = temps[chip_name][0].label or chip_name
                    if label == amd_marker:
                        socket += 1
                if (label.lower().startswith("package id") and len(parts) >= 3
                        and parts[-1].isdigit()):
                    socket = int(parts[-1])
                results.append(CpuTemperature(
                    current=entry.current or 0.0,
                    high=entry.high or 0.0,
                    critical=entry.critical or 0.0,
                    label=label,
                    chip_name=chip_name,
                    socket=socket,
                ))
    if not results and temps:
        # Fallback: erste verfuegbare Sensor-Gruppe
        for chip_name, entries in temps.items():
            for entry in entries:
                results.append(CpuTemperature(
                    current=entry.current or 0.0,
                    high=entry.high or 0.0,
                    critical=entry.critical or 0.0,
                    label=entry.label or chip_name,
                    chip_name=chip_name,
                ))
            break
    return results


@dataclass
class CpuChipSummary:
    """Aggregierte Temperatur-Zusammenfassung pro CPU-Chip/Socket."""
    chip_name: str
    core_count: int = 0
    temp_min: float = 0.0
    temp_avg: float = 0.0
    temp_max: float = 0.0
    hottest_core_label: str = ""
    high: float = 0.0
    critical: float = 0.0
    per_core: List[CpuTemperature] = field(default_factory=list)


def summarize_cpu_temperatures(
    temps: List[CpuTemperature],
) -> List[CpuChipSummary]:
    """Gruppiert Core-Temperaturen nach Chip/Socket und aggregiert Min/Avg/Max.

    Bei Dual-Socket-Systemen mit >90 Cores wird so eine kompakte
    Uebersicht moeglich statt 90+ Einzelzeilen.

    Strategie:
    1. Wenn "Package id N" Eintraege vorhanden sind, werden die
       nachfolgenden "Core X" Eintraege dem jeweiligen Package zugeordnet.
    2. Sonst wird nach Label-Praefix gruppiert (Tdie, k10temp etc.).
    """
    if not temps:
        return []

    from collections import OrderedDict

    # Schritt 1: Pruefen ob Package-Eintraege vorhanden (Intel coretemp)
    package_indices: List[int] = []
    for i, t in enumerate(temps):
        if (t.label or "").lower().startswith("package id"):
            package_indices.append(i)

    chips: Dict[str, List[CpuTemperature]] = OrderedDict()

    if package_indices:
        # Intel-Stil: "Package id 0", "Core 0", ..., "Package id 1", "Core 48", ...
        # Jedes Package bekommt die nachfolgenden Cores bis zum naechsten Package.
        # Dabei werden nur Eintraege desselben Sensor-Chips (z.B. coretemp)
        # dem Package zugeordnet; andere Chips (z.B. acpitz) bleiben separat.
        for pkg_pos, pkg_idx in enumerate(package_indices):
            pkg_temp = temps[pkg_idx]
            pkg_chip = pkg_temp.chip_name  # z.B. "coretemp"
            label = pkg_temp.label or ""
            parts = label.split()
            socket_id = parts[-1] if len(parts) >= 3 and parts[-1].isdigit() else str(pkg_pos)
            chip_key = f"CPU {socket_id} (Socket {socket_id})"

            # Bestimme den Bereich der zugehoerigen Cores
            next_pkg_idx = (
                package_indices[pkg_pos + 1]
                if pkg_pos + 1 < len(package_indices)
                else len(temps)
            )

            # Nur Eintraege desselben Chips aufnehmen, Package selbst
            # wird separat als Referenz gefuehrt (nicht als Core gezaehlt).
            core_list: List[CpuTemperature] = []
            other_sensors: List[CpuTemperature] = []
            for j in range(pkg_idx + 1, next_pkg_idx):
                entry = temps[j]
                if entry.chip_name == pkg_chip:
                    core_list.append(entry)
                else:
                    other_sensors.append(entry)

            # Package-Temp als Metadatum speichern (nicht im Core-Count)
            chips[chip_key] = core_list
            # Pakete merken fuer spaetere Summary-Erstellung
            if "__packages__" not in chips:
                chips["__packages__"] = []
            chips["__packages__"].append(pkg_temp)

            # Fremde Sensor-Eintraege (z.B. acpitz) separat gruppieren
            for s in other_sensors:
                other_key = s.label or s.chip_name or "Sonstige"
                chips.setdefault(other_key, []).append(s)

        # Eintraege die VOR dem ersten Package stehen (selten, aber moeglich)
        if package_indices[0] > 0:
            pre = temps[: package_indices[0]]
            if pre:
                for s in pre:
                    if s.chip_name == temps[package_indices[0]].chip_name:
                        # gehoert wahrscheinlich zum ersten Package
                        first_key = next(iter(chips))
                        if first_key != "__packages__":
                            chips[first_key].append(s)
                    else:
                        other_key = s.label or s.chip_name or "Sonstige"
                        chips.setdefault(other_key, []).append(s)
    else:
        # Kein Package: nach Label-Praefix gruppieren (AMD, ARM, etc.)
        for t in temps:
            if t.chip_name in ("k10temp", "zenpower") and (t.label or "").startswith("Tccd"):
                socket_id = t.socket if t.socket >= 0 else 0
                chip_key = f"CPU {socket_id} (Socket {socket_id})"
            else:
                chip_key = _chip_key_for_temp(t)
            chips.setdefault(chip_key, []).append(t)

    # Packages herausnehmen (internes Hilfsfeld)
    package_temps: List[CpuTemperature] = []
    if "__packages__" in chips:
        package_temps = chips.pop("__packages__")

    summaries: List[CpuChipSummary] = []
    for chip_key, cores in chips.items():
        current_values = [c.current for c in cores if c.current > 0]
        if not current_values:
            continue
        hottest = max(cores, key=lambda c: c.current)
        high_vals = [c.high for c in cores if c.high > 0]
        crit_vals = [c.critical for c in cores if c.critical > 0]

        # Falls ein passendes Package vorhanden ist, dessen Limits uebernehmen
        pkg_high = 0.0
        pkg_crit = 0.0
        for pt in package_temps:
            pkg_label = (pt.label or "").lower()
            # "CPU 0 (Socket 0)" ↔ "Package id 0"
            if chip_key.lower().replace("cpu ", "").split()[0] in pkg_label:
                pkg_high = pt.high if pt.high > 0 else 0.0
                pkg_crit = pt.critical if pt.critical > 0 else 0.0
                break

        effective_high = min(high_vals) if high_vals else pkg_high
        effective_crit = min(crit_vals) if crit_vals else pkg_crit

        summaries.append(CpuChipSummary(
            chip_name=chip_key,
            core_count=len(current_values),
            temp_min=min(current_values),
            temp_avg=sum(current_values) / len(current_values),
            temp_max=max(current_values),
            hottest_core_label=hottest.label or chip_key,
            high=effective_high,
            critical=effective_crit,
            per_core=cores,
        ))
    return summaries


def _chip_key_for_temp(t: CpuTemperature) -> str:
    """Leitet einen Chip/Socket-Schluessel aus dem Label ab.

    Beispiele:
      "Package id 0"  → "CPU 0"
      "Package id 1"  → "CPU 1"
      "Core 47"       → "CPU 0" (Core < 64 heuristisch)
      "Tdie"          → Label selbst
    """
    label = (t.label or "").strip()

    # "Package id N" direkt verwenden
    if label.lower().startswith("package id"):
        parts = label.split()
        if len(parts) >= 3 and parts[-1].isdigit():
            return f"CPU {parts[-1]} (Socket {parts[-1]})"
        return label

    # "Core N" – Versuche Socket-Zuordnung ueber Core-Index
    if label.lower().startswith("core "):
        parts = label.split()
        if len(parts) >= 2 and parts[-1].isdigit():
            # Ohne Package-Info koennen wir nicht sicher zuordnen,
            # daher geben wir einen generischen Chip-Key zurueck.
            # Die Package-Temperaturen werden separat geliefert.
            return "Cores"
        return "Cores"

    # Tdie, Tctl, k10temp etc. → eigene Gruppe
    if label:
        return label
    return "CPU"


def format_temperatures(temps: List[CpuTemperature]) -> str:
    """Menschenlesbare Zusammenfassung der CPU-Temperaturen."""
    if not temps:
        return "Keine Temperatursensoren gefunden"
    lines: List[str] = []
    for t in temps:
        parts = [f"{t.label}: {t.current:.0f}°C"]
        if t.high > 0:
            parts.append(f"max {t.high:.0f}°C")
        if t.critical > 0:
            parts.append(f"krit {t.critical:.0f}°C")
        lines.append(" / ".join(parts))
    return " | ".join(lines)


# ---------------------------------------------------------------------------
# EDAC / ECC helpers
# ---------------------------------------------------------------------------

@dataclass
class EdacInfo:
    """ECC/EDAC error counters from sysfs."""
    correctable_errors: int = 0
    uncorrectable_errors: int = 0
    available: bool = False
    controllers: List[str] = field(default_factory=list)


def read_edac_info() -> EdacInfo:
    """Read ECC error counters from /sys/devices/system/edac/."""
    edac_base = Path("/sys/devices/system/edac/mc")
    if not edac_base.exists():
        return EdacInfo(available=False)

    info = EdacInfo(available=True)
    for mc_dir in sorted(edac_base.parent.glob("mc/mc*")):
        info.controllers.append(mc_dir.name)
        ce_file = mc_dir / "ce_count"
        ue_file = mc_dir / "ue_count"
        if ce_file.exists():
            with contextlib.suppress(ValueError, OSError):
                info.correctable_errors += int(ce_file.read_text().strip())
        if ue_file.exists():
            with contextlib.suppress(ValueError, OSError):
                info.uncorrectable_errors += int(ue_file.read_text().strip())
    return info


def format_edac_info(edac: EdacInfo) -> str:
    """Menschenlesbare EDAC-Zusammenfassung."""
    if not edac.available:
        return "ECC/EDAC: nicht verfuegbar (kein ECC-RAM oder Kernel-Modul nicht geladen)"
    parts = [
        f"ECC Controller: {len(edac.controllers)}",
        f"Korrigierbare Fehler: {edac.correctable_errors}",
        f"Unkorrigierbare Fehler: {edac.uncorrectable_errors}",
    ]
    return " | ".join(parts)


# ---------------------------------------------------------------------------
# System info
# ---------------------------------------------------------------------------

@dataclass
class SystemInfo:
    """Lightweight snapshot of relevant system stats."""

    total_memory_bytes: int
    available_memory_bytes: int
    swap_enabled: bool
    logical_cpu_cores: int
    physical_cpu_cores: int
    swap_used_bytes: int = 0
    swap_total_bytes: int = 0

    @property
    def available_memory_mb(self) -> int:
        return self.available_memory_bytes // (1024 * 1024)

    @property
    def cpu_cores(self) -> int:
        return self.logical_cpu_cores

    def reserved_core_limit(self) -> int:
        base = self.physical_cpu_cores or self.logical_cpu_cores or 1
        if base <= 1:
            return 1
        return base - 1


def read_system_info() -> SystemInfo:
    vm = psutil.virtual_memory()
    swap = psutil.swap_memory()
    logical = psutil.cpu_count(logical=True) or 1
    physical = psutil.cpu_count(logical=False) or 0
    return SystemInfo(
        total_memory_bytes=int(vm.total),
        available_memory_bytes=int(vm.available),
        swap_enabled=swap.total > 0,
        logical_cpu_cores=logical,
        physical_cpu_cores=physical,
        swap_used_bytes=int(swap.used),
        swap_total_bytes=int(swap.total),
    )


def is_running_as_root() -> bool:
    """Return ``True`` when the process is running with effective UID 0.

    On distributions like Puppy Linux / TrixiePup64 the entire desktop
    session runs as root.  In that case privilege escalation via
    ``pkexec`` or ``sudo`` is unnecessary and can even cause problems
    (no polkit agent, no password to enter).
    """
    return os.geteuid() == 0


# Prozessnamen echter grafischer polkit-Authentifizierungsagenten (Praefix-Vergleich
# auf den Basisnamen des Kommandos). ``polkitd`` ist der Systemdienst und zaehlt
# ausdruecklich NICHT: er ist auch auf Servern/Live-Systemen ohne Agent aktiv, wo
# pkexec dann bis zum Timeout blockieren wuerde.
POLKIT_AGENT_NAMES: Tuple[str, ...] = (
    "polkit-gnome-authentication-agent",
    "polkit-kde-authentication-agent",
    "polkit-mate-authentication-agent",
    "polkit-efl-authentication-agent",
    "lxpolkit",
    "lxqt-policykit-agent",
    "xfce-polkit",
    "mate-polkit",
    "hyprpolkitagent",
    "budgie-polkit-dialog",
    "dde-polkit-agent",
    "pantheon-agent-polkit",
    "ukui-polkit",
    "polkit-dumb-agent",
    "ts-polkitagent",
    # GNOME Shell bringt den Agenten eingebaut mit (kein separater Prozess).
    "gnome-shell",
)

# Keine Agenten: Systemdienst und dessen Hilfsprozess.
_POLKIT_NON_AGENT_NAMES: Tuple[str, ...] = ("polkitd", "polkit-agent-helper")


def _polkit_agent_processes(ps_output: str, uid: Optional[int]) -> List[str]:
    """Filtert ``ps -eo uid=,args=``-Zeilen nach laufenden Agenten des Benutzers ``uid``.

    ``uid=None`` deaktiviert die Benutzerfilterung (Fallback, falls keine UID lesbar).
    """
    found: List[str] = []
    for line in ps_output.splitlines():
        parts = line.strip().split(None, 1)
        if len(parts) != 2:
            continue
        uid_text, args = parts
        if uid is not None:
            try:
                if int(uid_text) != uid:
                    continue
            except ValueError:
                continue
        command = args.split()[0] if args.split() else ""
        name = os.path.basename(command).lower()
        if not name or name.startswith(_POLKIT_NON_AGENT_NAMES):
            continue
        if name.startswith(POLKIT_AGENT_NAMES):
            found.append(name)
    return found


def _is_polkit_agent_running() -> bool:
    """Check whether a polkit authentication agent is active for the current user.

    Without a running agent, ``pkexec`` blocks forever waiting for a dialog
    that will never appear (common on Ubuntu Server + XFCE4). Nur Agenten des
    aktuellen Benutzers zaehlen; ein Agent eines anderen Benutzers kann fuer
    unsere Sitzung keinen Dialog anzeigen.
    """
    try:
        result = subprocess.run(
            ["ps", "-eo", "uid=,args="],
            capture_output=True, text=True, timeout=5,
        )
        if result.returncode != 0:
            return False
        return bool(_polkit_agent_processes(result.stdout, os.getuid()))
    except Exception:
        return False


# Timeout (seconds) for privilege-escalation subprocess calls so the
# application can never hang indefinitely.
_PKEXEC_TIMEOUT = 120
_LAST_DISABLED_SWAPS: List[str] = []


def _active_swap_devices() -> List[str]:
    devices: List[str] = []
    try:
        with open("/proc/swaps", encoding="utf-8") as f:
            next(f, None)
            for line in f:
                parts = line.split()
                if parts:
                    devices.append(parts[0])
    except OSError:
        pass
    return devices


def check_swapoff_safe(info: "SystemInfo") -> Tuple[bool, str]:
    """Keep enough memory for swapped pages, the desktop and kernel overhead."""
    available = info.available_memory_bytes
    reserve = max(DEFAULT_RESERVE_MB << 20, (available + 4) // 5)
    if available < info.swap_used_bytes + reserve:
        return False, (
            f"Zu wenig RAM zum Deaktivieren von Swap. Verfügbar: {available >> 20} MiB, "
            f"Swap belegt: {info.swap_used_bytes >> 20} MiB, Reserve: {reserve >> 20} MiB.\n"
            "Bitte laufende Tests beenden und Speicher freigeben."
        )
    return True, "Ausreichend RAM für die aktuellen Swap-Daten und die Systemreserve."


def needs_password_for_swap() -> bool:
    """Return ``True`` when the UI must ask for a password itself before swapoff.

    Seit dem einheitlichen Passwortdialog fragt ``sudo -A`` über den eigenen
    Askpass-Helfer (:mod:`hardwaretest.core.privilege`) nach – nur wenn nötig
    (kein gültiges sudo-Ticket, keine NOPASSWD-Regel).  Die UI muss daher nie
    selbst ein Passwort einsammeln; ohne sudo greift pkexec oder der Aufruf
    läuft direkt (root).
    """
    return False


def sudo_nopasswd_covers(listing: str, command_path: str) -> bool:
    """True, wenn ``sudo -l`` eine NOPASSWD-Regel zeigt, die ``command_path`` (oder ALL) umfasst."""
    name = os.path.basename(command_path)
    for line in listing.splitlines():
        _, marker, rest = line.partition("NOPASSWD:")
        if not marker:
            continue
        commands = [c.strip() for c in rest.split(",")]
        for entry in commands:
            first = entry.split()[0] if entry.split() else ""
            if entry == "ALL" or first in (command_path, name) or os.path.basename(first) == name:
                return True
    return False


# Desktop-Sitzungen enthalten insbesondere unter Debian oft kein sbin.
_ADMIN_PATH = "/usr/sbin:/sbin:/usr/bin:/bin"


def _build_swapoff_cmd(*, password: Optional[str] = None
                       ) -> Tuple[List[str], Optional[str]]:
    """Build the swapoff command list and optional stdin input.

    Returns ``(cmd, stdin_data)``.
    """
    swapoff_path: Optional[str] = shutil.which("swapoff", path=_ADMIN_PATH)
    if not swapoff_path:
        raise FileNotFoundError("swapoff nicht gefunden.")

    # Already root – run swapoff directly (Puppy Linux / TrixiePup64)
    if is_running_as_root():
        return [swapoff_path, "-a"], None

    if password is not None:
        sudo_path: Optional[str] = shutil.which("sudo")
        if not sudo_path:
            raise FileNotFoundError("sudo nicht gefunden.")
        return [sudo_path, "-S", swapoff_path, "-a"], password + "\n"

    return [*privilege.command_prefix("Swap deaktivieren"), swapoff_path, "-a"], None


def disable_swap(*, password: Optional[str] = None, reserved_gate: Optional[int] = None) -> None:
    """Exclude tests across all instances, including during password entry."""
    with ram_fill_lock(reserved_gate):
        safe, message = check_swapoff_safe(read_system_info())
        if not safe:
            raise RuntimeError(message)
        _disable_swap_locked(password)


def _disable_swap_locked(password: Optional[str]) -> None:
    """Disable swap – runs **synchronously** (call from a worker thread!).

    When *password* is given it is piped to ``sudo -S``.  Otherwise the
    unified privilege prefix (``sudo -A`` with the app's own dialog, or
    ``pkexec``) is used.

    .. warning::
       This blocks until ``swapoff -a`` finishes which can take a very
       long time when lots of data is in swap.  **Never call this on the
       main / GUI thread.**
    """
    global _LAST_DISABLED_SWAPS
    _LAST_DISABLED_SWAPS = _active_swap_devices()
    cmd, stdin_data = _build_swapoff_cmd(password=password)
    try:
        proc = subprocess.run(
            cmd,
            input=stdin_data,
            capture_output=True,
            text=True,
            timeout=_PKEXEC_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            "Swap-Deaktivierung: Zeitlimit ueberschritten. "
            "Bitte Swap-Status und verfügbaren Speicher prüfen."
        ) from exc

    if proc.returncode != 0:
        raise RuntimeError(swapoff_error(proc.returncode, proc.stderr))
    if _active_swap_devices():
        raise RuntimeError("Swap ist nach dem Deaktivieren weiterhin aktiv.")


def swapoff_error(code: int, stderr: str = "") -> str:
    if code in (-9, 137):
        return ("Swap-Deaktivierung wurde beendet (SIGKILL). Mögliche Ursache: Speichermangel. "
                "Bitte Tests beenden, Speicher freigeben und den Swap-Status prüfen.")
    return (stderr or "").strip() or f"swapoff fehlgeschlagen (Exit-Code {code})."


def disable_swap_with_password(password: str) -> None:
    """Convenience wrapper kept for backwards compatibility."""
    disable_swap(password=password)


def _build_swapon_cmd(*, password: Optional[str] = None
                      ) -> Tuple[List[str], Optional[str]]:
    """Build the swapon command list and optional stdin input.

    Returns ``(cmd, stdin_data)``.  Re-enables all swap devices listed in
    ``/etc/fstab`` via ``swapon -a``.
    """
    swapon_path: Optional[str] = shutil.which("swapon", path=_ADMIN_PATH)
    if not swapon_path:
        raise FileNotFoundError("swapon nicht gefunden.")

    # Already root – run swapon directly (Puppy Linux / TrixiePup64)
    if is_running_as_root():
        return [swapon_path, "-a"], None

    if password is not None:
        sudo_path: Optional[str] = shutil.which("sudo")
        if not sudo_path:
            raise FileNotFoundError("sudo nicht gefunden.")
        return [sudo_path, "-S", swapon_path, "-a"], password + "\n"

    return [*privilege.command_prefix("Swap aktivieren"), swapon_path, "-a"], None


def enable_swap(*, password: Optional[str] = None) -> None:
    """Re-enable swap – runs **synchronously** (call from a worker thread!).

    Reactivates all swap devices defined in ``/etc/fstab`` via
    ``swapon -a``.  When *password* is given it is piped to ``sudo -S``.
    Otherwise the unified privilege prefix (``sudo -A``/``pkexec``) is used.

    .. warning::
       Call this from a worker thread, never on the main / GUI thread.
    """
    if _LAST_DISABLED_SWAPS:
        failures: List[str] = []
        for device in _LAST_DISABLED_SWAPS:
            cmd, stdin_data = _build_swapon_cmd(password=password)
            if cmd[-1] == "-a":
                cmd = [*cmd[:-1], device]
            try:
                proc = subprocess.run(
                    cmd, input=stdin_data, capture_output=True, text=True, timeout=_PKEXEC_TIMEOUT
                )
            except subprocess.TimeoutExpired:
                failures.append(f"{device}: Timeout")
                continue
            if proc.returncode != 0:
                failures.append(f"{device}: {proc.stderr.strip()}")
        if not failures:
            if not _active_swap_devices():
                raise RuntimeError(
                    "swapon wurde ohne Fehler beendet, aber es ist kein Swap aktiv."
                )
            return

    cmd, stdin_data = _build_swapon_cmd(password=password)
    try:
        proc = subprocess.run(
            cmd,
            input=stdin_data,
            capture_output=True,
            text=True,
            timeout=_PKEXEC_TIMEOUT,
        )
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(
            "Swap-Aktivierung: Zeitlimit ueberschritten. "
            "Bitte manuell ausfuehren: sudo swapon -a"
        ) from exc

    if proc.returncode != 0:
        stderr = proc.stderr.strip()
        raise RuntimeError(
            f"swapon fehlgeschlagen (exit {proc.returncode}): {stderr}"
        )
    if not _active_swap_devices():
        raise RuntimeError(
            "swapon wurde ohne Fehler beendet, aber es ist kein Swap aktiv."
        )


def check_memtest86_installed() -> Tuple[bool, str]:
    """Prueft ob memtest86+ installiert und als GRUB-Eintrag verfuegbar ist."""
    memtest_paths = [
        Path("/boot/memtest86+.bin"),
        Path("/boot/memtest86+x64.bin"),
        Path("/boot/memtest86+x64.efi"),
        Path("/boot/memtest86+ia32.bin"),
        Path("/boot/memtest86+ia32.efi"),
    ]
    found = [p for p in memtest_paths if p.exists()]
    if found:
        return True, f"memtest86+ gefunden: {found[0].name}"

    if distro.package_installed("memtest86+"):
        return True, "memtest86+ Paket installiert"
    return False, f"memtest86+ nicht installiert ({distro.install_command('memtest86+')})"


# ---------------------------------------------------------------------------
# SMART disk health (smartctl)
# ---------------------------------------------------------------------------

@dataclass
class SmartInfo:
    """SMART-Zusammenfassung eines Datentraegers.

    ``healthy`` ist dreiwertig: ``True`` = SMART-Status eindeutig bestanden,
    ``False`` = Laufwerk meldet Fehler, ``None`` = Status nicht bestimmbar
    (Abfrage fehlgeschlagen, keine Health-Angabe in der Ausgabe).
    """
    device: str
    healthy: Optional[bool]
    model: str = ""
    serial: str = ""
    temperature_c: int = 0
    power_on_hours: int = 0
    reallocated_sectors: int = 0
    pending_sectors: int = 0
    uncorrectable_sectors: int = 0
    raw_output: str = ""
    error: str = ""
    exit_status: int = 0
    warnings: List[str] = field(default_factory=list)


# smartctl-Exitcode-Bitmaske (siehe smartctl(8), Abschnitt EXIT STATUS)
SMARTCTL_BIT_CMDLINE = 0x01
SMARTCTL_BIT_DEVICE_OPEN = 0x02
SMARTCTL_BIT_CMD_FAILED = 0x04
SMARTCTL_BIT_DISK_FAILING = 0x08
SMARTCTL_BIT_PREFAIL_BELOW_THRESH = 0x10
SMARTCTL_BIT_PAST_PREFAIL = 0x20
SMARTCTL_BIT_ERROR_LOG = 0x40
SMARTCTL_BIT_SELFTEST_LOG = 0x80

_SMARTCTL_WARNING_BITS = (
    (SMARTCTL_BIT_PREFAIL_BELOW_THRESH, "Prefail-Attribut unter Schwellwert"),
    (SMARTCTL_BIT_PAST_PREFAIL, "Attribut war in der Vergangenheit unter Schwellwert"),
    (SMARTCTL_BIT_ERROR_LOG, "Eintraege im SMART-Fehlerprotokoll"),
    (SMARTCTL_BIT_SELFTEST_LOG, "Fehler im Selbsttest-Protokoll"),
)


def smartctl_messages(data: dict) -> List[str]:
    """Fehler-/Hinweistexte aus ``smartctl -j`` (``smartctl.messages[].string``)."""
    msgs = (data.get("smartctl") or {}).get("messages") or []
    return [str(m.get("string", "")) for m in msgs if isinstance(m, dict) and m.get("string")]


def smartctl_unknown_usb_bridge(data: dict) -> bool:
    return any("unknown usb bridge" in m.lower() for m in smartctl_messages(data))


def smartctl_cmd_failed_is_harmless(data: dict) -> bool:
    """Exitcode-Bit 2 nur wegen fehlendem Selbsttest-Protokoll (typisch bei NVMe ohne
    Self-test-Log, z.B. 'Read Self-test Log failed: Invalid Field in Command')."""
    msgs = [m for m in smartctl_messages(data) if "self-test log" in m.lower()]
    errors = [m for m in (data.get("smartctl") or {}).get("messages") or []
              if isinstance(m, dict) and m.get("severity") == "error"]
    return bool(msgs) and len(msgs) == len(errors)


def _apply_smartctl_exit_status(info: SmartInfo, returncode: int, data: Optional[dict] = None) -> None:
    """Wertet die smartctl-Exitcode-Bitmaske aus und setzt healthy/error/warnings."""
    info.exit_status = returncode
    if data and returncode & SMARTCTL_BIT_CMD_FAILED and smartctl_cmd_failed_is_harmless(data):
        returncode &= ~SMARTCTL_BIT_CMD_FAILED
    if returncode < 0:
        info.healthy = None
        info.error = f"smartctl durch Signal {-returncode} beendet"
        return
    if returncode & (SMARTCTL_BIT_CMDLINE | SMARTCTL_BIT_DEVICE_OPEN):
        info.healthy = None
        if returncode & SMARTCTL_BIT_CMDLINE:
            info.error = "smartctl: Kommandozeilenfehler (Exitcode-Bit 0)"
        else:
            info.error = "smartctl: Geraet konnte nicht geoeffnet werden (Exitcode-Bit 1)"
        return
    if returncode & SMARTCTL_BIT_CMD_FAILED:
        info.warnings.append("SMART-Kommando fehlgeschlagen oder Pruefsummenfehler")
    if returncode & SMARTCTL_BIT_DISK_FAILING:
        info.healthy = False
        info.warnings.append("smartctl meldet DISK FAILING")
    for bit, text in _SMARTCTL_WARNING_BITS:
        if returncode & bit:
            info.warnings.append(text)


def _smart_passed_from_json(data: dict) -> Optional[bool]:
    smart_status = data.get("smart_status")
    if not isinstance(smart_status, dict):
        return None
    passed = smart_status.get("passed")
    if isinstance(passed, bool):
        return passed
    return None


def read_smart_info(device: str) -> SmartInfo:
    """Liest SMART-Daten eines Datentraegers via smartctl.

    Benoetigt root/sudo fuer direkte Geraetezugriffe.
    """
    smartctl = shutil.which("smartctl", path=_ADMIN_PATH)
    if not smartctl:
        return SmartInfo(device=device, healthy=None,
                         error=f"smartctl nicht gefunden ({distro.install_command('smartmontools')})")
    prefix: List[str] = privilege.command_prefix("SMART-Daten lesen")

    try:
        result = subprocess.run(
            [*prefix, smartctl, "-a", "-j", device],
            capture_output=True, text=True, timeout=30,
        )
        raw = result.stdout or ""
    except (subprocess.SubprocessError, OSError) as exc:
        return SmartInfo(device=device, healthy=None, error=str(exc))

    # JSON-Parsing (smartctl -j gibt JSON aus)
    try:
        data = json.loads(raw)
        if not isinstance(data, dict):
            raise ValueError("smartctl-JSON ist kein Objekt")
    except (json.JSONDecodeError, ValueError):
        # Fallback: Textausgabe ohne -j
        return _parse_smart_text(device, prefix, smartctl)

    usb_hint = ""
    if result.returncode & SMARTCTL_BIT_CMDLINE and smartctl_unknown_usb_bridge(data):
        # Unbekannte USB-SATA-Bridge: SAT-Passthrough erzwingen
        usb_hint = "; ".join(smartctl_messages(data))
        try:
            retry = subprocess.run(
                [*prefix, smartctl, "-d", "sat", "-a", "-j", device],
                capture_output=True, text=True, timeout=30,
            )
            retry_data = json.loads(retry.stdout or "")
        except (subprocess.SubprocessError, OSError, json.JSONDecodeError):
            retry, retry_data = None, None
        if retry is not None and isinstance(retry_data, dict) and \
                not retry.returncode & (SMARTCTL_BIT_CMDLINE | SMARTCTL_BIT_DEVICE_OPEN):
            result, data, raw = retry, retry_data, retry.stdout or ""
    info = SmartInfo(device=device, healthy=None, raw_output=raw)
    info.model = data.get("model_name", "")
    info.serial = data.get("serial_number", "")

    # SMART overall health: nur ein explizites bool zaehlt
    info.healthy = _smart_passed_from_json(data)

    # Temperatur
    temp_data = data.get("temperature", {})
    info.temperature_c = temp_data.get("current", 0)

    # Power-on hours
    poh = data.get("power_on_time", {})
    info.power_on_hours = poh.get("hours", 0)

    # SMART-Attribute (ID 5, 197, 198)
    for attr in data.get("ata_smart_attributes", {}).get("table", []):
        attr_id = attr.get("id", 0)
        raw_val = attr.get("raw", {}).get("value", 0)
        if attr_id == 5:
            info.reallocated_sectors = raw_val
        elif attr_id == 197:
            info.pending_sectors = raw_val
        elif attr_id == 198:
            info.uncorrectable_sectors = raw_val

    _apply_smartctl_exit_status(info, result.returncode, data)
    if usb_hint and info.error:
        info.error = f"USB-Bridge ohne SMART-Passthrough ({usb_hint}; auch mit -d sat kein Zugriff)"
    if info.healthy is None and not info.error:
        info.error = "SMART-Gesamtstatus nicht in smartctl-Ausgabe enthalten"
    return info


def _parse_smart_text(device: str, prefix: List[str], smartctl: str) -> SmartInfo:
    """Fallback-Parser fuer smartctl ohne JSON."""
    try:
        result = subprocess.run(
            [*prefix, smartctl, "-a", device],
            capture_output=True, text=True, timeout=30,
        )
        raw = result.stdout or ""
    except (subprocess.SubprocessError, OSError) as exc:
        return SmartInfo(device=device, healthy=None, error=str(exc))

    info = SmartInfo(device=device, healthy=None, raw_output=raw)
    for line in raw.splitlines():
        low = line.lower()
        if "overall-health" in low or "smart health status" in low:
            value = low.split(":", 1)[-1].strip()
            if "passed" in value or value == "ok":
                info.healthy = True
            elif value:
                info.healthy = False
        elif "device model" in low or "model number" in low:
            info.model = line.split(":", 1)[-1].strip()
        elif "serial number" in low:
            info.serial = line.split(":", 1)[-1].strip()
        elif "temperature_celsius" in low or "194 " in line:
            parts = line.split()
            for p in reversed(parts):
                if p.isdigit():
                    info.temperature_c = int(p)
                    break
        elif "reallocated_sector" in low or "  5 " in line:
            parts = line.split()
            for p in reversed(parts):
                if p.isdigit():
                    info.reallocated_sectors = int(p)
                    break
        elif "current_pending_sector" in low or "197 " in line:
            parts = line.split()
            for p in reversed(parts):
                if p.isdigit():
                    info.pending_sectors = int(p)
                    break
    _apply_smartctl_exit_status(info, result.returncode)
    if info.healthy is None and not info.error:
        info.error = "SMART-Gesamtstatus nicht in smartctl-Ausgabe enthalten"
    return info


def format_smart_summary(info: SmartInfo) -> str:
    """Menschenlesbare SMART-Zusammenfassung."""
    if info.error and info.healthy is None:
        return f"{info.device}: ? UNBEKANNT – {info.error}"
    if info.healthy is True:
        status = "✓ OK"
    elif info.healthy is False:
        status = "✗ FEHLER"
    else:
        status = "? UNBEKANNT"
    parts = [f"{info.device}: {status}"]
    if info.model:
        parts.append(f"Modell: {info.model}")
    if info.temperature_c > 0:
        parts.append(f"Temp: {info.temperature_c}°C")
    if info.power_on_hours > 0:
        parts.append(f"Betriebsstunden: {info.power_on_hours:,}")
    if info.reallocated_sectors > 0:
        parts.append(f"⚠ Realloc: {info.reallocated_sectors}")
    if info.pending_sectors > 0:
        parts.append(f"⚠ Pending: {info.pending_sectors}")
    if info.uncorrectable_sectors > 0:
        parts.append(f"⚠ Uncorr: {info.uncorrectable_sectors}")
    for w in info.warnings:
        parts.append(f"⚠ {w}")
    return " | ".join(parts)
