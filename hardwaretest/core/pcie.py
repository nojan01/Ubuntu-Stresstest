"""PCIe-Diagnose: Link-Zustand, AER-Fehlerzähler und Kernel-Meldungen.

Alles wird lesend aus sysfs gelesen (``/sys/bus/pci/devices``), Gerätenamen
kommen aus ``lspci -D -mm``. Root ist nur für die Kernel-Meldungen nötig, falls
``journalctl``/``dmesg`` für den Benutzer gesperrt sind.
"""

from __future__ import annotations

from dataclasses import dataclass, field
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
from typing import Callable, Optional

SYSFS_PCI = Path("/sys/bus/pci/devices")
SYSFS_SLOTS = Path("/sys/bus/pci/slots")
AER_KINDS = ("correctable", "nonfatal", "fatal")
_AER_TOTAL = {"correctable": "TOTAL_ERR_COR", "nonfatal": "TOTAL_ERR_NONFATAL", "fatal": "TOTAL_ERR_FATAL"}
_GT_TO_GEN = {"2.5": 1, "5.0": 2, "5": 2, "8.0": 3, "8": 3, "16.0": 4, "16": 4,
              "32.0": 5, "32": 5, "64.0": 6, "64": 6}
KERNEL_PATTERN = re.compile(
    r"AER|pcieport|PCIe Bus Error|BadTLP|BadDLLP|Replay|Receiver Error|RxErr|DPC|"
    r"Surprise|Link (?:Down|Up)|link is down|bandwidth|downgraded|Malformed|Completion Timeout|"
    r"Unsupported Request|Poisoned TLP|ACS Violation|DOE",
    re.IGNORECASE,
)

Runner = Callable[..., subprocess.CompletedProcess]


@dataclass
class Link:
    speed: str = ""     # z. B. "16.0 GT/s PCIe"
    width: int = 0      # Lanes

    @property
    def gt(self) -> Optional[float]:
        match = re.match(r"([0-9.]+)\s*GT/s", self.speed)
        return float(match.group(1)) if match else None

    @property
    def generation(self) -> Optional[int]:
        match = re.match(r"([0-9.]+)\s*GT/s", self.speed)
        return _GT_TO_GEN.get(match.group(1)) if match else None

    def text(self) -> str:
        if not self.speed and not self.width:
            return ""
        gen = self.generation
        parts = []
        if gen:
            parts.append(f"Gen{gen}")
        elif self.speed:
            parts.append(self.speed.replace(" PCIe", ""))
        if self.width:
            parts.append(f"x{self.width}")
        return " ".join(parts)


@dataclass
class PcieDevice:
    address: str
    name: str = ""
    device_class: str = ""
    slot: str = ""
    parent: str = ""
    class_code: str = ""   # sysfs, z. B. 0x060400 für PCI-Brücken
    max_link: Link = field(default_factory=Link)
    current_link: Link = field(default_factory=Link)
    aer: dict[str, Optional[int]] = field(default_factory=dict)

    @property
    def is_bridge(self) -> bool:
        return self.class_code.lower().startswith("0x0604")

    @property
    def has_link(self) -> bool:
        return bool(self.max_link.speed or self.max_link.width)

    @property
    def width_reduced(self) -> bool:
        return bool(self.max_link.width and self.current_link.width
                    and self.current_link.width < self.max_link.width)

    @property
    def speed_reduced(self) -> bool:
        cur, top = self.current_link.gt, self.max_link.gt
        return cur is not None and top is not None and cur < top

    @property
    def has_aer(self) -> bool:
        return any(value is not None for value in self.aer.values())

    def aer_count(self, kind: str) -> int:
        return self.aer.get(kind) or 0

    @property
    def uncorrectable(self) -> int:
        return self.aer_count("nonfatal") + self.aer_count("fatal")


def _read(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""


def _read_int(path: Path) -> int:
    text = _read(path)
    try:
        return int(text, 0)
    except ValueError:
        return 0


def parse_aer_counter(text: str, kind: str) -> Optional[int]:
    """Gesamtzahl aus ``aer_dev_<kind>`` (Zeilen „Name Wert“, Summe in TOTAL_ERR_*)."""
    if not text:
        return None
    values = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].isdigit():
            values[parts[0]] = int(parts[1])
    total = values.get(_AER_TOTAL[kind])
    if total is None and values:
        total = sum(values.values())
    return total


def parse_aer_details(text: str) -> dict[str, int]:
    """Einzelne Fehlerarten (ohne Summenzeile) mit Wert > 0."""
    result = {}
    for line in text.splitlines():
        parts = line.split()
        if len(parts) == 2 and parts[1].isdigit() and not parts[0].startswith("TOTAL_") and int(parts[1]):
            result[parts[0]] = int(parts[1])
    return result


def _link(entry: Path, which: str) -> Link:
    """Link aus sysfs; Geräte ohne echten PCIe-Link melden „Unknown“ bzw. Breite 255."""
    speed = _read(entry / f"{which}_link_speed")
    width = _read_int(entry / f"{which}_link_width")
    if speed.lower().startswith("unknown"):
        speed = ""
    if not 0 < width <= 32:
        width = 0
    return Link(speed, width)


def _slot_names(slots_root: Path) -> dict[str, str]:
    names = {}
    try:
        entries = list(slots_root.iterdir())
    except OSError:
        return names
    for entry in entries:
        address = _read(entry / "address")
        if address:
            # Steckplatzadresse ohne Funktionsnummer, z. B. 0000:41:00
            names[address] = entry.name
    return names


def lspci_names(run: Runner = subprocess.run) -> dict[str, str]:
    """BDF → „Hersteller Gerät“ aus ``lspci -D -mm``; leer ohne lspci."""
    if not shutil.which("lspci"):
        return {}
    try:
        result = run(["lspci", "-D", "-mm"], capture_output=True, text=True, timeout=20)
    except (OSError, subprocess.SubprocessError):
        return {}
    names = {}
    for line in result.stdout.splitlines():
        try:
            fields = shlex.split(line)
        except ValueError:
            continue
        positional = [f for f in fields if not re.match(r"^-[a-z]\S*$", f)]
        if len(positional) >= 4:
            names[positional[0]] = f"{positional[2]} {positional[3]}".strip()
            names.setdefault(positional[0] + "#class", positional[1])
    return names


def list_devices(root: Path = SYSFS_PCI, slots_root: Path = SYSFS_SLOTS,
                 names: Optional[dict[str, str]] = None) -> list[PcieDevice]:
    if names is None:
        names = lspci_names()
    slots = _slot_names(slots_root)
    devices = []
    try:
        entries = sorted(root.iterdir())
    except OSError:
        return devices
    for entry in entries:
        address = entry.name
        device = PcieDevice(address=address)
        device.name = names.get(address, "") or f"{_read(entry / 'vendor')}:{_read(entry / 'device')}"
        device.device_class = names.get(address + "#class", "")
        device.class_code = _read(entry / "class")
        device.slot = slots.get(address.rsplit(".", 1)[0], "")
        try:
            parent = entry.resolve().parent.name
            device.parent = parent if re.match(r"^[0-9a-f]{4}:", parent) else ""
        except OSError:
            pass
        device.max_link = _link(entry, "max")
        device.current_link = _link(entry, "current")
        for kind in AER_KINDS:
            path = entry / f"aer_dev_{kind}"
            device.aer[kind] = parse_aer_counter(_read(path), kind) if path.exists() else None
        devices.append(device)
    return devices


def aer_snapshot(devices: list[PcieDevice]) -> dict[str, dict[str, int]]:
    return {d.address: {kind: d.aer_count(kind) for kind in AER_KINDS} for d in devices if d.has_aer}


def port_role(device: PcieDevice, by_address: dict[str, PcieDevice]) -> str:
    """Rolle im PCIe-Baum: root, downstream (zeigen nach unten), upstream, endpoint
    (zeigen nach oben), internal/rciep/other (ohne eigenen externen Link).

    sysfs nennt den Porttyp nicht; er ergibt sich aus der Topologie: Brücken ohne
    PCI-Elternteil sind Root-Ports, unter Root-/Downstream-Ports sitzt ein Gerät
    bzw. ein Switch-Upstream-Port, unter einem Upstream-Port die Downstream-Ports.
    """
    seen = set()
    chain = []
    current: Optional[PcieDevice] = device
    while current is not None and current.address not in seen:
        seen.add(current.address)
        chain.append(current)
        current = by_address.get(current.parent) if current.parent else None
    role = ""
    for node in reversed(chain):
        if not role:
            role = "root" if node.is_bridge else "rciep"
        elif role in ("root", "downstream"):
            role = "upstream" if node.is_bridge else "endpoint"
        elif role == "upstream":
            role = "downstream" if node.is_bridge else "internal"
        else:
            role = "other"
    return role


def link_limit(device: PcieDevice, by_address: dict[str, PcieDevice]) -> Optional[Link]:
    """Höchstmögliche Breite/Geschwindigkeit des Links, den ``current_link`` beschreibt.

    Ein Link hat zwei Enden; sein Maximum ist das Minimum beider Seiten. Eine x16-GPU
    an einem x8-Switch-Port läuft mit x8 also mit voller möglicher Breite.
    """
    role = port_role(device, by_address)
    ends = [device.max_link]
    if role in ("endpoint", "upstream"):
        partner = by_address.get(device.parent)
        if partner is None:
            return None
        ends.append(partner.max_link)
    elif role in ("root", "downstream"):
        children = [d for d in by_address.values() if d.parent == device.address]
        if not children:
            return None
        best_width = max(c.max_link.width for c in children)
        best = max(children, key=lambda c: c.max_link.gt or 0)
        ends.append(Link(best.max_link.speed, best_width))
    else:
        return None
    widths = [link.width for link in ends if link.width]
    speeds = [link for link in ends if link.gt is not None]
    slowest = min(speeds, key=lambda link: link.gt) if len(speeds) == len(ends) else Link()
    return Link(slowest.speed, min(widths) if len(widths) == len(ends) else 0)


def width_reduced(device: PcieDevice, by_address: dict[str, PcieDevice]) -> bool:
    """Link schmaler als beide Enden könnten (echter Breitenverlust)."""
    limit = link_limit(device, by_address) or device.max_link  # ohne Gegenstelle: eigenes Maximum
    return bool(limit.width and device.current_link.width and device.current_link.width < limit.width)


def speed_reduced(device: PcieDevice, by_address: dict[str, PcieDevice]) -> bool:
    limit = link_limit(device, by_address) or device.max_link
    top, cur = limit.gt, device.current_link.gt
    return top is not None and cur is not None and cur < top


def acs_disabled_at_boot(run: Runner = subprocess.run) -> Optional[int]:
    """Ergebnis des Live-Dienstes ``hpe-live-pcie-acs`` im aktuellen Start.

    Anzahl der PCIe-Switch-Ports, an denen ACS abgeschaltet wurde; -1, wenn ACS bewusst
    aktiv blieb (``hpe-live.keep-acs``); None, wenn der Dienst nicht existiert/lief.
    """
    if not shutil.which("journalctl"):
        return None
    try:
        result = run(["journalctl", "-b", "-u", "hpe-live-pcie-acs", "-o", "cat", "--no-pager"],
                     capture_output=True, text=True, timeout=15)
    except (OSError, subprocess.SubprocessError):
        return None
    text = result.stdout or ""
    if "hpe-live.keep-acs" in text:
        return -1
    match = re.search(r"abgeschaltetem ACS:\s*(\d+)", text)
    return int(match.group(1)) if match else None


def aer_firmware_first(kernel_lines: list[str]) -> Optional[bool]:
    """True, wenn die Plattform AER selbst behandelt (Firmware first, Standard bei HPE ProLiant).

    Der Kernel meldet beim Start z. B. ``_OSC: platform does not support [... AER ...]`` oder
    ``OS native features: ... AER-``. Dann bleiben die Linux-AER-Zähler leer; Fehler stehen im
    Firmware-/iLO-Protokoll.
    """
    verdict: Optional[bool] = None
    for line in kernel_lines:
        if re.search(r"OS native features:.*\bAER-", line) or \
                re.search(r"_OSC: platform does not support \[[^\]]*\bAER\b", line):
            verdict = True
        elif re.search(r"OS native features:.*\bAER\+", line) or re.search(r"_OSC: OS now controls \[[^\]]*\bAER\b", line):
            return False
    return verdict


def aer_delta(before: dict[str, dict[str, int]], devices: list[PcieDevice]) -> dict[str, dict[str, int]]:
    """Neue AER-Fehler je Gerät seit ``before`` (nur Geräte mit Zuwachs)."""
    delta = {}
    for device in devices:
        if not device.has_aer:
            continue
        base = before.get(device.address, {})
        grown = {kind: device.aer_count(kind) - base.get(kind, 0) for kind in AER_KINDS}
        grown = {kind: value for kind, value in grown.items() if value > 0}
        if grown:
            delta[device.address] = grown
    return delta


def aer_details(address: str, root: Path = SYSFS_PCI) -> dict[str, dict[str, int]]:
    return {kind: parse_aer_details(_read(root / address / f"aer_dev_{kind}")) for kind in AER_KINDS}


def default_runner() -> Optional[Runner]:
    """Root ohne Passwortabfrage: direkt als root, sonst ``sudo -n`` (Live-ISO)."""
    if os.geteuid() == 0:
        return subprocess.run
    if not shutil.which("sudo"):
        return None

    def run(cmd, **kwargs):
        return subprocess.run(["sudo", "-n", *cmd], **kwargs)
    return run


def kernel_messages(run: Runner = subprocess.run, root_run: Optional[Runner] = None,
                    limit: int = 400) -> tuple[list[str], str]:
    """PCIe-/AER-bezogene Kernel-Meldungen des aktuellen Starts und die Quelle."""
    commands = []
    if shutil.which("journalctl"):
        commands.append(["journalctl", "-k", "-b", "--no-pager", "-o", "short-monotonic"])
    if shutil.which("dmesg"):
        commands.append(["dmesg", "-T"])
    for runner in (run, root_run):
        if runner is None:
            continue
        for cmd in commands:
            try:
                result = runner(cmd, capture_output=True, text=True, timeout=30)
            except (OSError, subprocess.SubprocessError):
                continue
            lines = result.stdout.splitlines()
            if result.returncode == 0 and len(lines) > 1:
                matched = [line for line in lines if KERNEL_PATTERN.search(line)]
                # Die _OSC-Zeilen vom Start (Firmware first) nicht abschneiden.
                osc = [line for line in matched[:-limit] if "_OSC" in line or "OS native features" in line]
                return osc + matched[-limit:], " ".join(cmd)
    return [], ""
