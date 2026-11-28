"""App-wide exclusive instance lock (``<app_home>/filesorter.lock``).

Held for the process lifetime so that a second ``serve`` or ``recover`` can never run crash
recovery while another process is mid-batch. Re-entrant within one process (module registry keyed
by normalized path), so several ``create_app`` calls in one test process work.
"""

from __future__ import annotations

import atexit
import os
import sys
import threading
from pathlib import Path

LOCK_NAME = "filesorter.lock"
MESSAGE = "another File Sorter instance is running"


class InstanceLocked(Exception):
    """Another process holds the instance lock."""


class LockHandle:
    def __init__(self, path: Path, handle: object) -> None:
        self.path = path
        self._handle = handle
        self._closed = False

    def release(self) -> None:
        if self._closed:
            return
        self._closed = True
        if sys.platform == "win32":
            import ctypes

            ctypes.windll.kernel32.CloseHandle(self._handle)
        else:
            try:
                self._handle.close()  # type: ignore[attr-defined]
            except OSError:
                pass


_registry: dict[str, LockHandle] = {}
_registry_lock = threading.Lock()


def _key(app_home: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.realpath(os.fspath(app_home)))


def _open_exclusive(path: Path) -> LockHandle:
    if sys.platform == "win32":
        import ctypes
        from ctypes import wintypes

        k32 = ctypes.WinDLL("kernel32", use_last_error=True)
        k32.CreateFileW.restype = wintypes.HANDLE
        k32.CreateFileW.argtypes = [
            wintypes.LPCWSTR, wintypes.DWORD, wintypes.DWORD, ctypes.c_void_p,
            wintypes.DWORD, wintypes.DWORD, wintypes.HANDLE,
        ]
        GENERIC_READ, GENERIC_WRITE = 0x80000000, 0x40000000
        OPEN_ALWAYS, FILE_ATTRIBUTE_NORMAL = 4, 0x80
        invalid = wintypes.HANDLE(-1).value
        h = k32.CreateFileW(
            str(path), GENERIC_READ | GENERIC_WRITE, 0, None, OPEN_ALWAYS,
            FILE_ATTRIBUTE_NORMAL, None,
        )
        if h is None or h == invalid:
            err = ctypes.get_last_error()
            if err in (5, 32, 33):  # access denied / sharing / lock violation
                raise InstanceLocked(MESSAGE)
            raise OSError(err, f"cannot open lock file {path}")
        return LockHandle(path, h)
    import fcntl

    f = open(path, "a+")  # noqa: SIM115 - held for the process lifetime
    try:
        fcntl.flock(f.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError as exc:
        f.close()
        raise InstanceLocked(MESSAGE) from exc
    return LockHandle(path, f)


def acquire(app_home: str | os.PathLike[str]) -> LockHandle:
    """Take the exclusive lock for ``app_home`` or raise ``InstanceLocked``."""
    home = Path(app_home)
    home.mkdir(parents=True, exist_ok=True)
    key = _key(home)
    with _registry_lock:
        existing = _registry.get(key)
        if existing is not None and not existing._closed:
            return existing
        handle = _open_exclusive(Path(os.path.realpath(home)) / LOCK_NAME)
        _registry[key] = handle
        return handle


def release(app_home: str | os.PathLike[str]) -> None:
    with _registry_lock:
        handle = _registry.pop(_key(app_home), None)
    if handle is not None:
        handle.release()


def _release_all() -> None:
    with _registry_lock:
        handles = list(_registry.values())
        _registry.clear()
    for h in handles:
        h.release()


atexit.register(_release_all)
