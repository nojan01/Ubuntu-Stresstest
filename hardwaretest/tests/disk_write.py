"""Whole-disk inventory and destructive worker. Never reopen a validated target."""
from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from dataclasses import dataclass
import fcntl
import json
import mmap
import os
from pathlib import Path
import re
import select
import signal
import stat
import struct
import subprocess
import sys
import time


@dataclass(frozen=True)
class BlockDevice:
    name: str
    path: str
    size_bytes: int
    model: str
    read_only: bool
    removable: bool
    busy: bool
    serial: str
    wwn: str
    devno: str
    diskseq: int

    @property
    def display_size(self) -> str:
        return f"{self.size_bytes / 1024**3:.2f} GiB"

    @property
    def writable(self) -> bool:
        return bool(
            not self.read_only and not self.busy and (self.serial or self.wwn)
            and self.diskseq > 0 and self.size_bytes > 0 and self.devno
            and self.path == f"/dev/{self.name}" and DEVICE.fullmatch(self.name)
        )


DEVICE = re.compile(r"(?:sd[a-z]+|nvme[0-9]+n[0-9]+|[vh]d[a-z]+|mmcblk[0-9]+)")
BUSY = {"zfs_member", "linux_raid_member", "LVM2_member", "crypto_LUKS", "swap"}


def _busy(node):
    if node.get("type") not in {"disk", "part"} or node.get("fstype") in BUSY:
        return True
    if "mountpoints" not in node or "fstype" not in node or any(node["mountpoints"] or []):
        return True
    return any(_busy(child) for child in node.get("children") or [])


def scan_devices(sys_block=Path("/sys/class/block")):
    result = subprocess.run(
        ["/usr/bin/lsblk", "-J", "-b", "-o",
         "NAME,TYPE,SIZE,MODEL,RO,RM,SERIAL,WWN,MAJ:MIN,MOUNTPOINTS,FSTYPE"],
        check=True, capture_output=True, text=True, timeout=10,
    )
    devices = []
    for node in json.loads(result.stdout)["blockdevices"]:
        name = node["name"]
        if node["type"] != "disk" or not DEVICE.fullmatch(name):
            continue
        try:
            seq = int((sys_block / name / "diskseq").read_text())
        except (OSError, ValueError):
            seq = 0
        devices.append(BlockDevice(
            name, f"/dev/{name}", int(node["size"] or 0), (node["model"] or "").strip(),
            node.get("ro") not in (False, 0, "0"), node.get("rm") in (True, 1, "1"),
            _busy(node), (node["serial"] or "").strip(), (node["wwn"] or "").strip(),
            node["maj:min"], seq,
        ))
    return devices


def validate_targets(selected, fresh):
    by_path = {d.path: d for d in fresh}
    if not selected or len({d.path for d in selected}) != len(selected):
        raise ValueError("Keine eindeutige Geräteauswahl")
    for d in selected:
        if not d.writable or d != by_path.get(d.path):
            raise ValueError(f"{d.path}: belegt, schreibgeschützt oder Identität nicht bestätigt")


def _open_target(stack, device):
    # Linux UAPI linux/fs.h, BLKGETDISKSEQ and BLKGETSIZE64 (64-bit Linux).
    fd = os.open(device.path, os.O_RDWR | os.O_EXCL | os.O_NOFOLLOW | os.O_DIRECT)
    stack.callback(os.close, fd)
    info = os.fstat(fd)
    if not stat.S_ISBLK(info.st_mode) or f"{os.major(info.st_rdev)}:{os.minor(info.st_rdev)}" != device.devno:
        raise ValueError(f"{device.path}: falsches Gerät")
    for request, expected in ((0x80081280, device.diskseq), (0x80081272, device.size_bytes)):
        if struct.unpack("=Q", fcntl.ioctl(fd, request, bytes(8)))[0] != expected:
            raise ValueError(f"{device.path}: Gerät wurde ausgetauscht")
    return fd


def _transfer(fd, offset, length, pattern, verify):
    # Aligned buffers for O_DIRECT. Include the byte offset to detect misdirected writes.
    with mmap.mmap(-1, length) as buf:
        header = struct.pack("=Q", offset)
        if verify:
            if (os.preadv(fd, [buf], offset) != length or buf[:8] != header
                    or buf[8:] != pattern[8:length]):
                raise OSError(f"Rücklesen fehlgeschlagen bei Byte {offset}")
        else:
            buf[:] = pattern[:length]
            buf[:8] = header
            if os.pwritev(fd, [buf], offset) != length:
                raise OSError(f"Unvollständiger Schreibzugriff bei Byte {offset}")


def run(selected, block, depth, passes, cancelled):
    if block not in {512 * 1024, 1 << 20, 2 << 20, 4 << 20} or not 1 <= depth <= 1024 or not 1 <= passes <= 10:
        raise ValueError("Ungültige Parameter")
    validate_targets(selected, scan_devices())
    with ExitStack() as stack:
        targets = [(d, _open_target(stack, d)) for d in selected]
        validate_targets(selected, scan_devices())
        total = sum(d.size_bytes for d in selected) * passes * 2
        done = 0
        last = 0
        print("@@HARDWARETEST-AUTHORIZED@@", flush=True)
        # Limit outstanding buffers and check the control pipe before every batch.
        workers = min(depth, 16)
        with ThreadPoolExecutor(max_workers=workers) as pool:
            for d, fd in targets:
                print(f"{d.path}: {d.size_bytes} Byte", flush=True)
                for _ in range(passes):
                    pattern = os.urandom(block)
                    for verify in (False, True):
                        for start in range(0, d.size_bytes, block * workers):
                            if cancelled():
                                return 130
                            end = min(start + block * workers, d.size_bytes)
                            pending = [pool.submit(_transfer, fd, pos, min(block, end - pos), pattern, verify)
                                       for pos in range(start, end, block)]
                            for task in pending:
                                task.result()
                            done += end - start
                            if time.monotonic() - last >= 0.3:
                                last = time.monotonic()
                                print(f"Jobs: [{100 * done / total:.2f}%]", flush=True)
                        if not verify:
                            os.fsync(fd)
        print(f"OK: {done // 2} Byte verifiziert", flush=True)
        return 0


def main(args):
    stopped = False

    def stop(*_):
        nonlocal stopped
        stopped = True

    signal.signal(signal.SIGTERM, stop)
    signal.signal(signal.SIGINT, stop)
    try:
        selected = [BlockDevice(**d) for d in json.loads(args[0])]
        return run(selected, *map(int, args[1:]), lambda: stopped or bool(select.select([sys.stdin], [], [], 0)[0]))
    except Exception as exc:
        print(f"FATAL: {exc}", flush=True)
        return 1
