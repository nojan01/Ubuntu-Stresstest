"""Linux process checks for standalone hardware-test helpers."""

from __future__ import annotations

import os
import threading


def can_fork_workers() -> bool:
    """Only fork from the single-threaded supervisor, before driver initialization.

    Python's threading module cannot see all native threads (e.g. Qt or Mesa).
    The supervisor itself must never start threads while launching children.
    """
    if not hasattr(os, "fork") or threading.current_thread() is not threading.main_thread():
        return False
    try:
        return os.listdir("/proc/self/task") == [str(os.getpid())]
    except OSError:
        return False
