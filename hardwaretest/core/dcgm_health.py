"""Bounded NVIDIA and DCGM connectivity checks for selected GPUs."""

from __future__ import annotations

import csv
import os
import re
import subprocess
import xml.etree.ElementTree as ET

from hardwaretest.core.test_runner import TestExecutionError

UUID = re.compile(r"GPU-[0-9a-fA-F]{8}(?:-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12}")


def _text(language: str, de: str, en: str) -> str:
    return en if language == "en" else de


def _run(command: list[str], language: str = "de") -> str:
    env = os.environ.copy()
    if "LD_LIBRARY_PATH_ORIG" in env:
        env["LD_LIBRARY_PATH"] = env.pop("LD_LIBRARY_PATH_ORIG")
    else:
        env.pop("LD_LIBRARY_PATH", None)
    env.pop("PYTHONHOME", None)
    env.pop("PYTHONPATH", None)
    try:
        result = subprocess.run(command, capture_output=True, text=True, errors="replace",
                                timeout=15, env=env, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        message = _text(language, "fehlgeschlagen", "failed")
        raise TestExecutionError(f"{command[0]} {message}: {exc}") from exc
    if result.returncode:
        detail = result.stderr.strip() or result.stdout.strip() or f"Exit {result.returncode}"
        message = _text(language, "fehlgeschlagen", "failed")
        raise TestExecutionError(f"{' '.join(command)} {message}: {detail}")
    return result.stdout


def check(indices: list[int], language: str = "de") -> tuple[list[str], list[str]]:
    """Return selected UUIDs and status details, or fail closed."""
    discovery_error = None
    try:
        discovery = _run(["dcgmi", "discovery", "-l"], language)
    except TestExecutionError as exc:
        discovery = ""
        discovery_error = str(exc)
    try:
        selected, details = _smi_check(indices, language)
    except TestExecutionError as exc:
        if discovery_error:
            raise TestExecutionError(f"{exc}\n{discovery_error}") from exc
        raise TestExecutionError(f"{exc}\n" + _text(
            language, "DCGM discovery antwortet.", "DCGM discovery responded.")) from exc
    if discovery_error:
        raise TestExecutionError(discovery_error + "\n" + "\n".join(details))
    found = {uuid.lower() for uuid in UUID.findall(discovery)}
    missing = [uuid for uuid in selected if uuid.lower() not in found]
    if missing:
        raise TestExecutionError(_text(language, "Ausgewählte GPUs fehlen in DCGM discovery: ",
                                       "Selected GPUs are missing from DCGM discovery: ") + ", ".join(missing)
                                 + "\n" + "\n".join(details))
    return selected, [_text(language, "nvidia-smi und DCGM discovery: alle ausgewählten GPUs erreichbar.",
                            "nvidia-smi and DCGM discovery: all selected GPUs are reachable."), *details]


def _smi_check(indices: list[int], language: str) -> tuple[list[str], list[str]]:
    inventory = _run(["nvidia-smi", "--query-gpu=index,uuid", "--format=csv,noheader,nounits"], language)
    devices: dict[int, str] = {}
    for row in csv.reader(inventory.splitlines(), skipinitialspace=True):
        if len(row) != 2 or not row[0].strip().isdigit() or not UUID.fullmatch(row[1].strip()):
            raise TestExecutionError(_text(language, "nvidia-smi lieferte eine ungültige GPU-Liste.",
                                            "nvidia-smi returned an invalid GPU list."))
        index, uuid = int(row[0]), row[1].strip()
        if index in devices:
            raise TestExecutionError(_text(language, f"GPU-Index {index} ist mehrfach vorhanden.",
                                            f"GPU index {index} occurs more than once."))
        if uuid.lower() in {value.lower() for value in devices.values()}:
            raise TestExecutionError(_text(language, f"GPU-UUID {uuid} ist mehrfach vorhanden.",
                                            f"GPU UUID {uuid} occurs more than once."))
        devices[index] = uuid
    if not indices or any(index not in devices for index in indices):
        raise TestExecutionError(_text(language, "Ausgewählte GPUs fehlen in der aktuellen nvidia-smi-Liste.",
                                        "Selected GPUs are missing from the current nvidia-smi list."))
    selected = [devices[index] for index in indices]
    try:
        xml = ET.fromstring(_run(["nvidia-smi", "-q", "-x"], language))
    except ET.ParseError as exc:
        raise TestExecutionError(_text(language, f"nvidia-smi lieferte ungültiges XML: {exc}",
                                        f"nvidia-smi returned invalid XML: {exc}")) from exc
    gpus = {}
    for gpu in xml.findall("gpu"):
        uuid = gpu.findtext("uuid", "").strip().lower()
        if uuid in gpus:
            raise TestExecutionError(_text(language, f"GPU-UUID {uuid} ist in XML mehrfach vorhanden.",
                                            f"GPU UUID {uuid} occurs more than once in XML."))
        gpus[uuid] = gpu
    missing = [uuid for uuid in selected if uuid.lower() not in gpus]
    if missing:
        raise TestExecutionError(_text(language, "Ausgewählte GPUs fehlen in nvidia-smi: ",
                                        "Selected GPUs are missing from nvidia-smi: ") + ", ".join(missing))
    details = []
    for uuid in selected:
        gpu = gpus[uuid.lower()]
        sections = []
        for name in ("clocks", "applications_clocks", "fb_memory_usage", "processes"):
            element = gpu.find(name)
            sections.append(ET.tostring(element, encoding="unicode").strip()
                            if element is not None else f"{name}: " + _text(language, "nicht verfügbar", "unavailable"))
        details.append(f"{uuid}: " + " | ".join(sections))
    return selected, details
