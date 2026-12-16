"""Run finite fio passes in a private directory on the selected filesystem."""
from __future__ import annotations

import json
from pathlib import Path
import signal
import subprocess
import tempfile
import time

from hardwaretest.core.paths import system_tool_env


def checked_bytes(payload, jobs, size, mode):
    rows = payload["jobs"]
    if len(rows) != jobs:
        raise ValueError("fio: unvollständige Jobliste")
    written = 0
    for row in rows:
        read = row["read"]["io_bytes"]
        count = row["write"]["io_bytes"]
        if row["error"] or row.get("total_err", 0) or read != size:
            raise ValueError(f"fio: Rücklesen unvollständig ({read}/{size} Byte)")
        if not (0 < count <= size) or (mode != "randrw" and count != size):
            raise ValueError(f"fio: Schreiben unvollständig ({count}/{size} Byte)")
        written += count
    return written


def main(args):
    directory, duration, jobs, size, mode, *options = args
    child = None
    stopped = False

    def cancel(*_):
        nonlocal stopped
        stopped = True
        if child is not None and child.poll() is None:
            child.terminate()

    signal.signal(signal.SIGTERM, cancel)
    signal.signal(signal.SIGINT, cancel)
    deadline = time.monotonic() + int(duration)
    verified = 0
    with tempfile.TemporaryDirectory(prefix=".hardwaretest-", dir=Path(directory)) as work:
        while not stopped:
            child = subprocess.Popen(
                ["/usr/bin/setpriv", "--pdeathsig", "TERM", "--", "fio", *options],
                cwd=work, env=system_tool_env(), stdout=subprocess.PIPE, stderr=subprocess.STDOUT,
                stdin=subprocess.DEVNULL, text=True, errors="replace",
            )
            if stopped:
                child.terminate()
            output, _ = child.communicate()
            if stopped:
                return 130
            if child.returncode:
                print(output[-4096:], flush=True)
                return 1
            if mode in {"read", "randread"}:
                print(output, flush=True)
                return 0
            try:
                payload = json.loads(output)
                verified += checked_bytes(payload, int(jobs), int(size), mode)
            except (ValueError, KeyError, TypeError) as exc:
                print(f"FATAL: fio verification: {exc}", flush=True)
                return 1
            print(f"CRC32C: {verified} Byte verifiziert", flush=True)
            if time.monotonic() >= deadline:
                return 0
    return 130
