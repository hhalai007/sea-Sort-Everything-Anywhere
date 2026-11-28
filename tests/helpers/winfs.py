"""Windows-only filesystem helpers for tests (ctypes, no pywin32)."""
from __future__ import annotations

import contextlib
import ctypes
import os
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest

IS_WINDOWS = sys.platform == "win32"

FILE_ATTRIBUTE_READONLY = 0x1
FILE_ATTRIBUTE_HIDDEN = 0x2
FILE_ATTRIBUTE_SYSTEM = 0x4
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
FILE_ATTRIBUTE_OFFLINE = 0x1000
FILE_ATTRIBUTE_NORMAL = 0x80

_GENERIC_READ = 0x80000000
_OPEN_EXISTING = 3
_INVALID_HANDLE = ctypes.c_void_p(-1).value


def _require_windows() -> None:
    if not IS_WINDOWS:
        pytest.skip("Windows only")


def make_junction(link: Path, target: Path) -> None:
    """Create directory junction ``link`` -> ``target`` (no privilege needed)."""
    _require_windows()
    import _winapi

    _winapi.CreateJunction(str(target), str(link))


def make_symlink(link: Path, target: Path, is_dir: bool = False) -> None:
    """Create a symlink; skips the test if the privilege is missing."""
    try:
        os.symlink(target, link, target_is_directory=is_dir)
    except OSError as e:
        pytest.skip(f"cannot create symlink: {e}")


def set_attributes(path: Path, attrs: int) -> None:
    _require_windows()
    if not ctypes.windll.kernel32.SetFileAttributesW(str(path), attrs):
        raise ctypes.WinError()


def get_attributes(path: Path) -> int:
    _require_windows()
    k32 = ctypes.windll.kernel32
    k32.GetFileAttributesW.restype = ctypes.c_uint32
    val = k32.GetFileAttributesW(str(path))
    if val == 0xFFFFFFFF:
        raise ctypes.WinError()
    return int(val)


@contextlib.contextmanager
def hold_exclusive_lock(path: Path) -> Iterator[None]:
    """Hold the file open with share mode 0 so other opens fail (sharing violation)."""
    _require_windows()
    k32 = ctypes.windll.kernel32
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CreateFileW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
    ]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    h = k32.CreateFileW(
        str(path), _GENERIC_READ, 0, None, _OPEN_EXISTING, FILE_ATTRIBUTE_NORMAL, None
    )
    if h is None or h == _INVALID_HANDLE:
        raise ctypes.WinError()
    try:
        yield
    finally:
        k32.CloseHandle(h)
