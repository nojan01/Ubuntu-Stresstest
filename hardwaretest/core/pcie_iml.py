"""Auswertung von PCIe-Fehlern aus dem HPE Integrated Management Log (IML).

HPE ProLiant arbeiten „Firmware first“: PCIe-Fehler fängt die Firmware ab und
schreibt sie ins IML, Linux sieht keine AER-Zähler. Dieses Modul liest die
IML-Texte, ordnet Slot/Adresse den Linux-Geräten zu, übersetzt die
AER-Statusbits und leitet einen Verdacht ab (z. B. gemeinsamer PCIe-Switch).
"""

from __future__ import annotations

from dataclasses import dataclass, field
import re
from typing import Iterable, Optional, Sequence

from hardwaretest.core import pcie

_LOCATION = re.compile(
    r"(?:Slot\s+(?P<slot>\d+)\s*)?\(\s*Segment\s+0x(?P<seg>[0-9a-f]+),\s*Bus\s+0x(?P<bus>[0-9a-f]+),\s*"
    r"Device\s+0x(?P<dev>[0-9a-f]+),\s*Function\s+0x(?P<fn>[0-9a-f]+)\s*\)",
    re.IGNORECASE)
_UE_STATUS = re.compile(r"Uncorrectable\s+Error\s+Status:?\s*0x(?P<v>[0-9a-f]+)", re.IGNORECASE)
_CE_STATUS = re.compile(r"Correctable\s+Error\s+Status:?\s*0x(?P<v>[0-9a-f]+)", re.IGNORECASE)
_SWITCH_MISSING = re.compile(r"PCIe\s+switch\s+(?P<sw>\S+)\s+was\s+not\s+detected", re.IGNORECASE)
_PCIE_WORDS = re.compile(r"PCI\s*Express|PCIe|PCI Bus", re.IGNORECASE)

# PCIe Base Specification, AER Uncorrectable / Correctable Error Status Register.
UNCORRECTABLE_BITS = {
    4: ("Data Link Protocol Error", "Protokollfehler auf der Verbindungsschicht", "link"),
    5: ("Surprise Down", "Link ist unerwartet abgebrochen", "link"),
    12: ("Poisoned TLP", "fehlerhafte (vergiftete) Daten empfangen", "device"),
    13: ("Flow Control Protocol Error", "Flusssteuerungsfehler", "link"),
    14: ("Completion Timeout", "Gerät hat nicht rechtzeitig geantwortet", "timeout"),
    15: ("Completer Abort", "Gerät hat eine Anfrage abgebrochen", "device"),
    16: ("Unexpected Completion", "unerwartete (verspätete) Antwort", "timeout"),
    17: ("Receiver Overflow", "Empfangspuffer übergelaufen", "link"),
    18: ("Malformed TLP", "fehlerhaft aufgebautes Datenpaket", "device"),
    19: ("ECRC Error", "Prüfsummenfehler (ECRC)", "signal"),
    20: ("Unsupported Request", "nicht unterstützte Anfrage", "device"),
    21: ("ACS Violation", "ACS-Regel verletzt", "device"),
    22: ("Uncorrectable Internal Error", "interner Fehler im Gerät", "device"),
}
CORRECTABLE_BITS = {
    0: ("Receiver Error", "Empfangsfehler (Signalqualität)", "signal"),
    6: ("Bad TLP", "beschädigtes Datenpaket (Signalqualität)", "signal"),
    7: ("Bad DLLP", "beschädigtes Steuerpaket (Signalqualität)", "signal"),
    8: ("Replay Num Rollover", "zu viele Wiederholungen", "signal"),
    12: ("Replay Timer Timeout", "Wiederholung nach Zeitüberschreitung", "signal"),
    13: ("Advisory Non-Fatal Error", "Hinweis auf nicht-fatalen Fehler", "device"),
    14: ("Corrected Internal Error", "korrigierter interner Fehler", "device"),
    15: ("Header Log Overflow", "Fehlerprotokoll übergelaufen", "device"),
}


def decode(status: Optional[int], table: dict) -> list[tuple[str, str, str]]:
    """Gesetzte Bits als (englischer Name, deutsche Erklärung, Kategorie)."""
    if not status:
        return []
    return [table[bit] for bit in sorted(table) if status & (1 << bit)]


@dataclass
class PcieImlEvent:
    number: str
    created: str
    count: str
    severity: str
    repaired: bool
    message: str
    slot: str = ""
    address: str = ""          # 0000:94:00.0
    uncorrectable: Optional[int] = None
    correctable: Optional[int] = None
    switch: str = ""           # „SW1“ bei „PCIe switch SW1 was not detected“

    @property
    def kind(self) -> str:
        if self.switch:
            return "switch"
        if self.uncorrectable is not None or "uncorrectable" in self.message.lower():
            return "uncorrectable"
        if self.correctable is not None or "correctable" in self.message.lower():
            return "correctable"
        return "other"


def parse_events(entries: Iterable) -> list[PcieImlEvent]:
    """PCIe-bezogene IML-Einträge (``ipmi.ImlEntry``) mit Adresse/Status."""
    events = []
    for entry in entries or []:
        message = entry.message or ""
        location = _LOCATION.search(message)
        switch = _SWITCH_MISSING.search(message)
        if not (location or switch or (_PCIE_WORDS.search(message + " " + (entry.category or ""))
                                       and re.search(r"error|fehler", message, re.IGNORECASE))):
            continue
        event = PcieImlEvent(entry.number, entry.created, entry.count, entry.severity,
                             bool(entry.repaired), message)
        if location:
            event.slot = location.group("slot") or ""
            event.address = "{:04x}:{:02x}:{:02x}.{:x}".format(
                int(location.group("seg"), 16), int(location.group("bus"), 16),
                int(location.group("dev"), 16), int(location.group("fn"), 16))
        if switch:
            event.switch = switch.group("sw").rstrip(".,")
        ue = _UE_STATUS.search(message)
        if ue:
            event.uncorrectable = int(ue.group("v"), 16)
        else:
            ce = _CE_STATUS.search(message)
            if ce:
                event.correctable = int(ce.group("v"), 16)
        events.append(event)
    return events


def _ancestors(address: str, by_address: dict[str, pcie.PcieDevice]) -> list[str]:
    """Kette übergeordneter PCIe-Brücken (nächste zuerst)."""
    chain, seen = [], set()
    current = by_address.get(address)
    while current is not None and current.parent and current.parent not in seen:
        seen.add(current.parent)
        chain.append(current.parent)
        current = by_address.get(current.parent)
    return chain


def _bus_matches(address: str, by_address: dict[str, pcie.PcieDevice]) -> Optional[pcie.PcieDevice]:
    device = by_address.get(address)
    if device is not None:
        return device
    # Manche Meldungen nennen nur Bus/Device; Funktion 0 als Ersatz.
    return by_address.get(address.rsplit(".", 1)[0] + ".0")


@dataclass
class DeviceFinding:
    address: str
    slot: str
    events: list[PcieImlEvent] = field(default_factory=list)
    device: Optional[pcie.PcieDevice] = None
    categories: set[str] = field(default_factory=set)


@dataclass
class Analysis:
    devices: list[DeviceFinding]
    switch_events: list[PcieImlEvent]
    common_bridge: str = ""        # gemeinsamer PCIe-Switch/Port aller betroffenen Geräte
    common_is_switch: bool = False
    behind_switch: bool = False    # mindestens ein betroffenes Gerät hängt hinter einem PCIe-Switch
    acs_disabled: Optional[int] = None
    lines_de: list[str] = field(default_factory=list)
    lines_en: list[str] = field(default_factory=list)

    def text(self, language: str = "de") -> str:
        return "\n".join(self.lines_en if language == "en" else self.lines_de)


def analyze(events: Sequence[PcieImlEvent], devices: Sequence[pcie.PcieDevice],
            acs_disabled: Optional[int] = None) -> Analysis:
    """``acs_disabled``: Ergebnis von ``pcie.acs_disabled_at_boot`` (None = unbekannt)."""
    by_address = {d.address: d for d in devices}
    findings: dict[str, DeviceFinding] = {}
    for event in events:
        if not event.address:
            continue
        finding = findings.setdefault(event.address, DeviceFinding(event.address, event.slot))
        finding.slot = finding.slot or event.slot
        finding.events.append(event)
        for _name, _de, category in decode(event.uncorrectable, UNCORRECTABLE_BITS) + \
                decode(event.correctable, CORRECTABLE_BITS):
            finding.categories.add(category)
    for finding in findings.values():
        finding.device = _bus_matches(finding.address, by_address)
    switch_events = [e for e in events if e.switch]
    result = Analysis(sorted(findings.values(), key=lambda f: f.address), switch_events)
    result.acs_disabled = acs_disabled

    located = [f for f in result.devices if f.device is not None]
    # Hinter einem Switch: über dem Gerät liegen Downstream-, Upstream- und Root-Port.
    result.behind_switch = any(len(_ancestors(f.device.address, by_address)) >= 3 for f in located)
    if len(located) >= 2:
        chains = [_ancestors(f.device.address, by_address) for f in located]
        shared = [bridge for bridge in chains[0] if all(bridge in chain for chain in chains[1:])]
        if shared:
            result.common_bridge = shared[0]
            # Ein Root-Port hat keine übergeordnete PCIe-Brücke; alles darunter ist ein Switch.
            result.common_is_switch = bool(_ancestors(shared[0], by_address))
    _describe(result, by_address)
    return result


def _describe(result: Analysis, by_address: dict[str, pcie.PcieDevice]) -> None:
    de, en = result.lines_de, result.lines_en

    def add(text_de: str, text_en: str) -> None:
        de.append(text_de)
        en.append(text_en)

    if not result.devices and not result.switch_events:
        add("Keine PCIe-Fehler im IML gefunden.", "No PCIe errors found in the IML.")
        return

    for finding in result.devices:
        slot = f"Slot {finding.slot}, " if finding.slot else ""
        name = finding.device.name if finding.device else ""
        add(f"■ {slot}Adresse {finding.address}" + (f" – {name}" if name else ""),
            f"■ {slot}address {finding.address}" + (f" – {name}" if name else ""))
        if finding.device is None:
            add("  Gerät ist unter Linux nicht sichtbar (ausgefallen, abgeschaltet oder andere Adresse).",
                "  Device is not visible in Linux (failed, disabled or different address).")
        for event in finding.events:
            state_de = "behoben" if event.repaired else "offen"
            state_en = "repaired" if event.repaired else "open"
            kind_de = {"uncorrectable": "nicht korrigierbarer Fehler", "correctable": "korrigierbarer Fehler"}.get(
                event.kind, "PCIe-Ereignis")
            kind_en = {"uncorrectable": "uncorrectable error", "correctable": "correctable error"}.get(
                event.kind, "PCIe event")
            count = f", {event.count}×" if event.count and event.count not in ("1", "") else ""
            add(f"  IML #{event.number} ({event.created}{count}, {state_de}): {kind_de}",
                f"  IML #{event.number} ({event.created}{count}, {state_en}): {kind_en}")
            status = event.uncorrectable if event.uncorrectable is not None else event.correctable
            table = UNCORRECTABLE_BITS if event.uncorrectable is not None else CORRECTABLE_BITS
            for bit_name, bit_de, _cat in decode(status, table):
                add(f"    – {bit_name}: {bit_de}", f"    – {bit_name}")
        device = finding.device
        if device is not None and device.has_link:
            limit = effective_max(device, by_address)
            current = device.current_link.text() or "?"
            if limit and device.current_link.width and device.current_link.width < limit.width:
                add(f"  Link jetzt {current}, möglich {limit.text()} – Link läuft nicht mit voller Breite.",
                    f"  Link now {current}, possible {limit.text()} – link is not at full width.")
            else:
                add(f"  Link jetzt {current} (unauffällig).", f"  Link now {current} (normal).")

    for event in result.switch_events:
        add(f"■ IML #{event.number} ({event.created}): PCIe-Switch {event.switch} wurde beim Start nicht erkannt.",
            f"■ IML #{event.number} ({event.created}): PCIe switch {event.switch} was not detected at boot.")

    add("", "")
    add("Einschätzung (Verdacht, keine Gewissheit):", "Assessment (suspicion, not certainty):")
    categories = set().union(*(f.categories for f in result.devices)) if result.devices else set()
    slots = {f.slot or f.address for f in result.devices}
    if result.switch_events:
        names = ", ".join(sorted({e.switch for e in result.switch_events}))
        add(f"• Die Firmware hat den PCIe-Switch {names} beim Start nicht gefunden: Switch-Platine oder "
            "deren Kabel/Uplink zur Hauptplatine prüfen (Stecker neu setzen, Kabel tauschen).",
            f"• Firmware did not find PCIe switch {names} at boot: check the switch board or its "
            "cable/uplink to the system board (reseat connectors, replace cable).")
    if len(slots) >= 2 and result.common_bridge:
        bridge = by_address.get(result.common_bridge)
        label = bridge.name if bridge else result.common_bridge
        if result.common_is_switch:
            add(f"• Alle betroffenen Geräte hängen am selben PCIe-Switch ({result.common_bridge}, {label}). "
                "Ein Defekt mehrerer Karten gleichzeitig ist unwahrscheinlich – eher Switch, Riser oder "
                "Uplink-Kabel.",
                f"• All affected devices sit behind the same PCIe switch ({result.common_bridge}, {label}). "
                "Several cards failing at once is unlikely – rather switch, riser or uplink cable.")
        else:
            add(f"• Die betroffenen Geräte teilen nur den Root-Port {result.common_bridge}: Riser/Kabel "
                "dieses Ports prüfen.",
                f"• The affected devices only share root port {result.common_bridge}: check riser/cable "
                "of this port.")
    elif len(slots) >= 2 and sum(f.device is not None for f in result.devices) < 2:
        add("• Mehrere Slots betroffen; die Geräte sind unter Linux nicht (alle) sichtbar, daher ist nicht "
            "erkennbar, ob sie an einem gemeinsamen PCIe-Switch hängen. Zuordnung im Server-Handbuch prüfen.",
            "• Several slots affected; the devices are not (all) visible in Linux, so a shared PCIe switch "
            "cannot be determined. Check the mapping in the server manual.")
    elif len(slots) >= 2:
        add("• Mehrere Slots auf verschiedenen PCIe-Pfaden betroffen: eher übergreifende Ursache "
            "(Firmware-Stand, gemeinsame Platine/Stromversorgung) als eine einzelne Karte. "
            "Firmware aktualisieren, AHS-Log an HPE.",
            "• Several slots on different PCIe paths affected: rather a shared cause (firmware level, "
            "common board/power) than a single card. Update firmware, send AHS log to HPE.")
    elif len(slots) == 1:
        add("• Nur ein Slot betroffen: Karte neu stecken. Tritt der Fehler wieder auf, Karte in einen "
            "anderen Slot setzen – wandert der Fehler mit, ist die Karte defekt, sonst Slot/Riser.",
            "• Only one slot affected: reseat the card. If it recurs, move the card to another slot – "
            "if the error follows the card, the card is faulty, otherwise slot/riser.")
    if "timeout" in categories:
        add("• Completion Timeout/Unexpected Completion: Das Gerät antwortete nicht rechtzeitig – typisch für "
            "eine kurz unterbrochene Verbindung oder ein hängendes Gerät (bei NVIDIA oft mit Xid 79 im "
            "Kernel-Protokoll).",
            "• Completion Timeout/Unexpected Completion: the device did not answer in time – typical for a "
            "briefly interrupted connection or a hung device (NVIDIA: often Xid 79 in the kernel log).")
    if "timeout" in categories and (result.behind_switch or result.switch_events or not located_any(result)):
        if result.acs_disabled and result.acs_disabled > 0:
            add(f"• ACS wurde in diesem Start an {result.acs_disabled} PCIe-Ports abgeschaltet "
                "(hpe-live-pcie-acs, Empfehlung von HPE und NVIDIA). Laufen GPU-Tests jetzt ohne neue IML-Einträge durch, "
                "war die ACS-Umleitung die Ursache – kein Hardwaredefekt. Im späteren Betriebssystem ACS "
                "ebenfalls abschalten, sonst kehren die Fehler unter GPU-Last zurück.",
                f"• ACS was disabled on {result.acs_disabled} PCIe ports in this boot "
                "(hpe-live-pcie-acs, HPE and NVIDIA recommendation). If GPU tests now run without new IML entries, "
                "ACS redirection was the cause – no hardware defect. Disable ACS in the production OS as "
                "well, otherwise the errors return under GPU load.")
        elif result.acs_disabled == -1:
            add("• ACS blieb in diesem Start bewusst aktiv (hpe-live.keep-acs). Zum Vergleich ohne diesen "
                "Startparameter neu starten und den GPU-Test wiederholen.",
                "• ACS was deliberately kept active in this boot (hpe-live.keep-acs). For comparison reboot "
                "without this parameter and repeat the GPU test.")
        elif result.acs_disabled == 0:
            add("• ACS war an den PCIe-Ports bereits aus – ACS als Ursache ist unwahrscheinlich.",
                "• ACS was already off on the PCIe ports – ACS is an unlikely cause.")
        else:
            add("• Hinter PCIe-Switches kann aktive ACS-Umleitung bei GPU-zu-GPU-Verkehr (NVIDIA P2P/NCCL) "
                "genau solche Timeouts auslösen. Test mit abgeschaltetem ACS wiederholen (Empfehlung von HPE "
                "und NVIDIA; bei HPE XD685: Advisory a00148040en_us, Notice a00159239en_us).",
                "• Behind PCIe switches, active ACS redirection can cause exactly such timeouts during GPU "
                "peer-to-peer traffic (NVIDIA P2P/NCCL). Repeat the test with ACS disabled (HPE and NVIDIA "
                "recommendation; HPE XD685: Advisory a00148040en_us, Notice a00159239en_us).")
    if "signal" in categories:
        add("• Empfangs-/Paketfehler deuten auf Signalqualität: Kontakte, Riser oder Kabel.",
            "• Receiver/packet errors point to signal quality: contacts, riser or cable.")
    if "link" in categories:
        add("• Link-Abbrüche: Stecker, Riser, Kabel oder Stromversorgung der Karte prüfen.",
            "• Link drops: check connectors, riser, cable or card power.")
    if "device" in categories:
        add("• Fehler aus dem Gerät selbst (z. B. interne Fehler, fehlerhafte Pakete): Firmware der Karte "
            "prüfen; bei Wiederholung Karte tauschen.",
            "• Errors from the device itself (e.g. internal errors, malformed packets): check card firmware; "
            "replace the card if it recurs.")
    add("Nächster Schritt: Fehler löschen, Gerät unter Last testen (z. B. DCGM Stufe 3) und prüfen, ob "
        "neue IML-Einträge entstehen.",
        "Next step: clear the log, test the device under load (e.g. DCGM level 3) and check whether new "
        "IML entries appear.")


def located_any(result: Analysis) -> bool:
    return any(f.device is not None for f in result.devices)


def effective_max(device: pcie.PcieDevice, by_address: dict[str, pcie.PcieDevice]) -> Optional[pcie.Link]:
    """Höchste mögliche Linkbreite/-geschwindigkeit des Links dieses Geräts (beide Enden)."""
    return pcie.link_limit(device, by_address)
