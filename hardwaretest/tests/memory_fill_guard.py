"""Advisory RAM-test gate for controlled test/application start points (Linux)."""
from contextlib import contextmanager
import fcntl
import os
from pathlib import Path
import stat


def lock_path() -> Path:
    return Path('/tmp/hardwaretest-ram-fill.lock')


class RamFillBusy(RuntimeError):
    pass


def _open_gate() -> int:
    path = lock_path()
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(path, flags | os.O_CREAT | os.O_EXCL, 0o644)
        os.fchmod(fd, 0o644)  # Only a newly-created empty file; never chmod an existing path.
    except FileExistsError:
        fd = os.open(path, flags)
    if not stat.S_ISREG(os.fstat(fd).st_mode):
        os.close(fd)
        raise OSError('RAM-test gate is not a regular file')
    return fd


def acquire_gate(*, exclusive: bool, inherited: int | None = None) -> int:
    fd = _open_gate() if inherited is None else os.dup(inherited)
    try:
        if inherited is not None and not os.path.samestat(os.fstat(fd), lock_path().stat()):
            raise RamFillBusy("Ungültige RAM-Sperre.")
        mode = fcntl.LOCK_EX if exclusive else fcntl.LOCK_SH
        fcntl.flock(fd, mode | fcntl.LOCK_NB)
        return fd
    except BlockingIOError as exc:
        os.close(fd)
        raise RamFillBusy("RAM-Fülltest, RAM-Lasttest und Swap-Deaktivierung benötigen exklusiven Zugriff. Bitte laufende Vorgänge beenden.") from exc
    except BaseException:
        os.close(fd)
        raise


@contextmanager
def ram_fill_lock(inherited=None):
    fd = acquire_gate(exclusive=True, inherited=inherited)
    try:
        yield fd
    finally:
        os.close(fd)


def ram_fill_active() -> bool:
    flags = os.O_RDONLY | os.O_NONBLOCK | getattr(os, 'O_NOFOLLOW', 0) | getattr(os, 'O_CLOEXEC', 0)
    try:
        fd = os.open(lock_path(), flags)
    except FileNotFoundError:
        return False
    except OSError:
        return True
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_SH | fcntl.LOCK_NB)
            return False
        except BlockingIOError:
            return True
    finally:
        os.close(fd)
