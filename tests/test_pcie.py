import subprocess
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from hardwaretest.core import ipmi, pcie
from hardwaretest.core.report import STATUS_FAILED, STATUS_PASSED, STATUS_WARNING
from hardwaretest.ui.i18n import language_manager

AER_COR = "RxErr {rx}\nBadTLP 0\nBadDLLP {dllp}\nRollover 0\nTimeout 0\nNonFatalErr 0\nCorrIntErr 0\nHeaderOF 0\nTOTAL_ERR_COR {total}\n"
AER_UNCOR = "Undefined 0\nDLP 0\nSDES 0\nTLP 0\nFCP 0\nCmpltTO {cto}\nCmpltAbrt 0\nUnxCmplt 0\nRxOF 0\nMalfTLP 0\nECRC 0\nUnsupReq 0\nACSViol 0\nTOTAL_ERR_{kind} {total}\n"


def _device(root: Path, address: str, max_link=("16.0 GT/s PCIe", 16), cur=("16.0 GT/s PCIe", 16),
            cor=0, nonfatal=0, fatal=0, aer=True):
    d = root / address
    d.mkdir(parents=True)
    (d / "vendor").write_text("0x10de\n")
    (d / "device").write_text("0x2335\n")
    (d / "max_link_speed").write_text(max_link[0] + "\n")
    (d / "max_link_width").write_text(f"{max_link[1]}\n")
    (d / "current_link_speed").write_text(cur[0] + "\n")
    (d / "current_link_width").write_text(f"{cur[1]}\n")
    if aer:
        (d / "aer_dev_correctable").write_text(AER_COR.format(rx=cor, dllp=0, total=cor))
        (d / "aer_dev_nonfatal").write_text(AER_UNCOR.format(cto=nonfatal, kind="NONFATAL", total=nonfatal))
        (d / "aer_dev_fatal").write_text(AER_UNCOR.format(cto=0, kind="FATAL", total=fatal))
    return d


@pytest.fixture
def sysfs(tmp_path):
    root = tmp_path / "devices"
    slots = tmp_path / "slots"
    _device(root, "0000:41:00.0")
    _device(root, "0000:42:00.0", cur=("8.0 GT/s PCIe", 8), cor=7)
    _device(root, "0000:43:00.0", nonfatal=2)
    _device(root, "0000:44:00.0", cur=("2.5 GT/s PCIe", 16), aer=False)
    (slots / "3").mkdir(parents=True)
    (slots / "3" / "address").write_text("0000:42:00\n")
    return root, slots


def test_link_text_and_generation():
    link = pcie.Link("32.0 GT/s PCIe", 16)
    assert link.generation == 5
    assert link.text() == "Gen5 x16"
    assert pcie.Link("", 0).text() == ""


def test_devices_without_real_link_have_no_link(tmp_path):
    root = tmp_path / "devices"
    _device(root, "0000:00:02.0", max_link=("Unknown", 255), cur=("Unknown", 255), aer=False)
    device = pcie.list_devices(root, tmp_path / "slots", names={})[0]
    assert not device.has_link and device.max_link.text() == "" and not device.speed_reduced


def test_parse_aer_counter_uses_total_line():
    assert pcie.parse_aer_counter(AER_COR.format(rx=3, dllp=2, total=5), "correctable") == 5
    assert pcie.parse_aer_counter("", "fatal") is None
    assert pcie.parse_aer_details(AER_COR.format(rx=3, dllp=2, total=5)) == {"RxErr": 3, "BadDLLP": 2}


def test_list_devices_reads_links_slots_and_aer(sysfs):
    root, slots = sysfs
    devices = {d.address: d for d in pcie.list_devices(root, slots, names={"0000:42:00.0": "NVIDIA H200"})}
    gpu = devices["0000:42:00.0"]
    assert gpu.name == "NVIDIA H200"
    assert gpu.slot == "3"
    assert gpu.width_reduced and gpu.speed_reduced
    assert gpu.max_link.text() == "Gen4 x16" and gpu.current_link.text() == "Gen3 x8"
    assert gpu.aer == {"correctable": 7, "nonfatal": 0, "fatal": 0}
    assert devices["0000:43:00.0"].uncorrectable == 2
    no_aer = devices["0000:44:00.0"]
    assert not no_aer.has_aer and no_aer.speed_reduced and not no_aer.width_reduced
    assert devices["0000:41:00.0"].name == "0x10de:0x2335"


def test_aer_delta_reports_only_growth(sysfs):
    root, slots = sysfs
    before = pcie.aer_snapshot(pcie.list_devices(root, slots, names={}))
    (root / "0000:41:00.0" / "aer_dev_correctable").write_text(AER_COR.format(rx=4, dllp=0, total=4))
    (root / "0000:43:00.0" / "aer_dev_fatal").write_text(AER_UNCOR.format(cto=0, kind="FATAL", total=1))
    delta = pcie.aer_delta(before, pcie.list_devices(root, slots, names={}))
    assert delta == {"0000:41:00.0": {"correctable": 4}, "0000:43:00.0": {"fatal": 1}}


def test_lspci_names_parses_machine_readable_output(monkeypatch):
    monkeypatch.setattr(pcie.shutil, "which", lambda name: "/usr/bin/lspci")
    out = ('0000:41:00.0 "3D controller" "NVIDIA Corporation" "GH100 [H200 SXM 141GB]" -ra1 -p00 "NVIDIA" "Device 1996"\n'
           '0000:00:01.0 "PCI bridge" "Advanced Micro Devices, Inc. [AMD]" "Device 14ab" -p00 "" ""\n')
    names = pcie.lspci_names(lambda *a, **k: subprocess.CompletedProcess(a, 0, out, ""))
    assert names["0000:41:00.0"] == "NVIDIA Corporation GH100 [H200 SXM 141GB]"
    assert names["0000:41:00.0#class"] == "3D controller"
    assert names["0000:00:01.0"].startswith("Advanced Micro Devices")


def test_kernel_messages_filters_and_falls_back_to_root(monkeypatch):
    monkeypatch.setattr(pcie.shutil, "which", lambda name: f"/usr/bin/{name}")
    log = ("[ 1.0] usb 1-1: new device\n"
           "[ 2.0] pcieport 0000:40:01.1: AER: Corrected error received: 0000:41:00.0\n"
           "[ 3.0] pci 0000:41:00.0: PCIe Bus Error: severity=Corrected, type=Physical Layer\n")
    def denied(*a, **k):
        return subprocess.CompletedProcess(a, 1, "", "permission denied")
    def root(cmd, **k):
        return subprocess.CompletedProcess(cmd, 0, log, "")
    lines, source = pcie.kernel_messages(denied, root)
    assert len(lines) == 2 and source.startswith("journalctl")
    assert pcie.kernel_messages(denied, None) == ([], "")


@pytest.fixture
def panel(monkeypatch, sysfs):
    QApplication.instance() or QApplication([])
    monkeypatch.setattr(language_manager, "_language", "de")
    monkeypatch.setattr(ipmi, "is_proliant", lambda: False)
    from hardwaretest.ui.widgets import pcie_panel
    widget = pcie_panel.PciePanel()
    root, slots = sysfs
    widget.set_devices(pcie.list_devices(root, slots, names={}))
    yield widget, root, slots
    widget.timer.stop()
    widget.close()
    widget.deleteLater()


def test_panel_rates_devices_and_overall(panel):
    widget, _root, _slots = panel
    by_address = {d.address: d for d in widget._devices}
    assert widget.findings(by_address["0000:41:00.0"])[0] == STATUS_PASSED
    assert widget.findings(by_address["0000:42:00.0"])[0] == STATUS_WARNING
    assert widget.findings(by_address["0000:43:00.0"])[0] == STATUS_FAILED
    status, text = widget.overall()
    assert status == STATUS_FAILED and "4 PCIe-Geräte" in text
    assert widget.table.rowCount() == 4
    widget.only_issues.setChecked(True)
    assert widget.table.rowCount() == 3


@pytest.mark.parametrize("is_proliant", [False, True])
def test_firmware_first_hint_is_proliant_only(panel, is_proliant):
    widget, _, _ = panel
    widget._is_proliant = is_proliant
    widget._firmware_first = True

    _, text = widget.overall()

    assert ("Firmware first" in text) is is_proliant
    assert ("iLO-Protokoll" in text) is is_proliant


def test_missing_aer_on_non_proliant_does_not_mention_ilo(panel):
    widget, _, _ = panel
    widget._devices = [
        pcie.PcieDevice(
            address="0000:01:00.0",
            max_link=pcie.Link("16.0 GT/s PCIe", 16),
            current_link=pcie.Link("16.0 GT/s PCIe", 16),
            aer={},
        )
    ]

    _, text = widget.overall()

    assert "keine AER-Zähler verfügbar" in text
    assert "iLO" not in text


def test_panel_monitoring_shows_new_errors_and_report(panel, monkeypatch):
    widget, root, slots = panel
    widget.toggle_monitor()
    assert widget._baseline is not None and widget.timer.isActive()
    (root / "0000:41:00.0" / "aer_dev_correctable").write_text(AER_COR.format(rx=2, dllp=0, total=2))
    widget.set_devices(pcie.list_devices(root, slots, names={}))
    assert widget._delta == {"0000:41:00.0": {"correctable": 2}}
    assert "2 neue Fehler" in widget.overall()[1]
    real_details = pcie.aer_details
    monkeypatch.setattr(pcie, "aer_details", lambda address: real_details(address, root))
    report = widget.build_report()
    devices = report.sections[0]
    assert len(devices.rows) == 4
    assert any("RxErr" in row for row in report.sections[1].rows)
    widget.toggle_monitor()
    assert widget._baseline is None and not widget.timer.isActive()


def _tree(tmp_path, gpu_cur=8, port_max=8):
    """Root-Port → PLX-Upstream → Downstream-Port → GPU, wie bei 4× T4 hinter PEX8747."""
    root = tmp_path / "devices"
    root.mkdir()
    chain = [("0000:5b:00.0", "0x060400", ("8.0 GT/s PCIe", 16), ("8.0 GT/s PCIe", 16)),
             ("0000:5c:00.0", "0x060400", ("8.0 GT/s PCIe", 16), ("8.0 GT/s PCIe", 16)),
             ("0000:5d:08.0", "0x060400", ("8.0 GT/s PCIe", port_max), ("8.0 GT/s PCIe", gpu_cur)),
             ("0000:5e:00.0", "0x030200", ("8.0 GT/s PCIe", 16), ("8.0 GT/s PCIe", gpu_cur))]
    path = tmp_path / "sys" / "pci0000:5b"
    for address, cls, max_link, cur in chain:
        path = path / address
        _device(path.parent, address, max_link=max_link, cur=cur, aer=False)
        (path / "class").write_text(cls + "\n")
        (root / address).symlink_to(path)
    devices = pcie.list_devices(root, tmp_path / "slots", names={})
    return {d.address: d for d in devices}


def test_port_roles_follow_topology(tmp_path):
    by = _tree(tmp_path)
    assert [pcie.port_role(by[a], by) for a in sorted(by)] == ["root", "upstream", "downstream", "endpoint"]


def test_gpu_limited_by_switch_port_is_not_reduced(tmp_path):
    by = _tree(tmp_path, gpu_cur=8, port_max=8)
    gpu = by["0000:5e:00.0"]
    assert pcie.link_limit(gpu, by).width == 8
    assert not pcie.width_reduced(gpu, by) and not pcie.width_reduced(by["0000:5d:08.0"], by)


def test_link_narrower_than_both_ends_is_reduced(tmp_path):
    by = _tree(tmp_path, gpu_cur=8, port_max=16)
    assert pcie.width_reduced(by["0000:5e:00.0"], by)
    assert pcie.width_reduced(by["0000:5d:08.0"], by)


def test_firmware_first_detection():
    hpe = ["acpi PNP0A08:00: _OSC: platform does not support [SHPCHotplug AER LTR DPC]",
           "acpi PNP0A08:00: OS native features: SHPCHotplug- PCIeHotplug+ PME+ AER- DPC- LTR-"]
    native = ["acpi PNP0A08:00: _OSC: OS now controls [PCIeHotplug PME AER PCIeCapability LTR]"]
    assert pcie.aer_firmware_first(hpe) is True
    assert pcie.aer_firmware_first(native) is False
    assert pcie.aer_firmware_first(["pcieport 0000:00:01.1: PME: Signaling with IRQ 30"]) is None
