from hardwaretest.core import ipmi, pcie, pcie_iml


def _iml(number, message, category="PCI Bus", repaired=False, count="1"):
    return ipmi.ImlEntry(number, "2026-12-12 10:00:00", "2026-12-12 10:00:00", count, "error", category,
                         message, repaired)


# Wortlaut aus dem IML eines HPE ProLiant XD685 (HGX H200).
SLOT21 = ("Uncorrectable PCI Express Error Detected. Slot 21 (Segment 0x0, Bus 0x94, Device 0x0, Function 0x0). "
          "Uncorrectable Error Status: 0x14000")
SLOT17 = ("Uncorrectable PCI Express Error Detected. Slot 17 (Segment 0x0, Bus 0x14, Device 0x0, Function 0x0). "
          "Uncorrectable Error Status: 0x14000")
SWITCH = ("PCIe Switch Error - PCIe switch SW1 was not detected on the LP uplink. Some or all devices connected "
          "to this switch are unavailable.")


def _dev(address, parent="", bridge=False, name="NVIDIA H200"):
    return pcie.PcieDevice(address=address, name=name, parent=parent, class_code="0x060400" if bridge else "0x030200",
                           max_link=pcie.Link("32.0 GT/s PCIe", 16), current_link=pcie.Link("32.0 GT/s PCIe", 16))


def test_parse_iml_pcie_entries():
    entries = [_iml("346", SLOT21), _iml("344", "Intel(R) Eth E810 Connectivity status changed to OK", "Network"),
               _iml("340", SLOT17, repaired=True), _iml("335", SWITCH, "UEFI"),
               _iml("345", "Unrecoverable I/O Error has occurred.", "System Error")]
    events = pcie_iml.parse_events(entries)
    assert [e.number for e in events] == ["346", "340", "335"]
    slot21 = events[0]
    assert slot21.slot == "21" and slot21.address == "0000:94:00.0" and slot21.uncorrectable == 0x14000
    assert [name for name, _de, _cat in pcie_iml.decode(slot21.uncorrectable, pcie_iml.UNCORRECTABLE_BITS)] == [
        "Completion Timeout", "Unexpected Completion"]
    assert events[2].switch == "SW1" and events[2].kind == "switch"


def test_analysis_points_to_shared_switch():
    devices = [_dev("0000:13:00.0", bridge=True, name="root"), _dev("0000:14:00.0", "0000:13:00.0", True, "PEX up"),
               _dev("0000:15:00.0", "0000:14:00.0", True, "PEX down"), _dev("0000:15:01.0", "0000:14:00.0", True),
               _dev("0000:16:00.0", "0000:15:00.0"), _dev("0000:17:00.0", "0000:15:01.0")]
    msg_a = SLOT17.replace("Bus 0x14", "Bus 0x16")
    msg_b = SLOT21.replace("Bus 0x94", "Bus 0x17")
    analysis = pcie_iml.analyze(pcie_iml.parse_events([_iml("1", msg_a), _iml("2", msg_b)]), devices)
    assert analysis.common_bridge == "0000:14:00.0" and analysis.common_is_switch
    text = analysis.text("de")
    assert "selben PCIe-Switch" in text and "Completion Timeout" in text


def test_analysis_separate_paths_and_missing_switch():
    devices = [_dev("0000:13:00.0", bridge=True), _dev("0000:14:00.0", "0000:13:00.0"),
               _dev("0000:93:00.0", bridge=True), _dev("0000:94:00.0", "0000:93:00.0")]
    events = pcie_iml.parse_events([_iml("346", SLOT21), _iml("340", SLOT17), _iml("335", SWITCH, "UEFI")])
    analysis = pcie_iml.analyze(events, devices)
    assert not analysis.common_bridge
    text = analysis.text("de")
    assert "verschiedenen PCIe-Pfaden" in text and "PCIe-Switch SW1" in text and "Slot 21" in text
    assert "Assessment" in analysis.text("en")


def test_analysis_device_missing_in_linux():
    analysis = pcie_iml.analyze(pcie_iml.parse_events([_iml("346", SLOT21)]), [])
    assert "nicht sichtbar" in analysis.text("de") and "Nur ein Slot" in analysis.text("de")


def test_analysis_without_visible_devices_does_not_claim_separate_paths():
    events = pcie_iml.parse_events([_iml("346", SLOT21), _iml("340", SLOT17)])
    text = pcie_iml.analyze(events, []).text("de")
    assert "verschiedenen PCIe-Pfaden" not in text and "nicht erkennbar" in text


def _switch_tree():
    return [_dev("0000:10:01.1", bridge=True, name="root"), _dev("0000:11:00.0", "0000:10:01.1", True, "Broadcom up"),
            _dev("0000:12:01.0", "0000:11:00.0", True, "Broadcom down"), _dev("0000:14:00.0", "0000:12:01.0")]


def test_acs_hint_when_disabled_at_boot():
    events = pcie_iml.parse_events([_iml("340", SLOT17)])
    analysis = pcie_iml.analyze(events, _switch_tree(), acs_disabled=31)
    assert analysis.behind_switch and "an 31 PCIe-Ports abgeschaltet" in analysis.text("de")


def test_acs_hint_unknown_and_kept():
    events = pcie_iml.parse_events([_iml("340", SLOT17)])
    assert "Test mit abgeschaltetem ACS" in pcie_iml.analyze(events, _switch_tree()).text("de")
    assert "bewusst aktiv" in pcie_iml.analyze(events, _switch_tree(), acs_disabled=-1).text("de")


def test_acs_service_result_parsing(monkeypatch):
    import subprocess
    monkeypatch.setattr(pcie.shutil, "which", lambda name: "/usr/bin/" + name)
    out = "0000:12:01.0 (0x1000): ACS-Steuerung 001d -> 0000\nPCIe-Ports mit abgeschaltetem ACS: 31\n"
    def run(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 0, out, "")
    assert pcie.acs_disabled_at_boot(run) == 31
    def kept(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 0, "ACS unverändert (hpe-live.keep-acs)\n", "")
    assert pcie.acs_disabled_at_boot(kept) == -1
    def none(cmd, **kw):
        return subprocess.CompletedProcess(cmd, 0, "-- No entries --\n", "")
    assert pcie.acs_disabled_at_boot(none) is None
