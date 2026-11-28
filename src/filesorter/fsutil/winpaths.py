"""Windows path and attribute utilities (ctypes, no pywin32).

Everything is read-only except ``set_attributes`` and ``clear_attributes``, which change
attribute bits of a single file (used on our own temp copies only).
"""
from __future__ import annotations

import ctypes
import os
import re
import shutil
import sys
from pathlib import Path

FILE_ATTRIBUTE_READONLY = 0x1
FILE_ATTRIBUTE_HIDDEN = 0x2
FILE_ATTRIBUTE_SYSTEM = 0x4
FILE_ATTRIBUTE_ARCHIVE = 0x20
FILE_ATTRIBUTE_NORMAL = 0x80
FILE_ATTRIBUTE_REPARSE_POINT = 0x400
FILE_ATTRIBUTE_NOT_CONTENT_INDEXED = 0x2000
# Bits copied from source to destination. Everything else (directory, reparse point,
# compressed, encrypted, sparse, temporary, offline, recall, pinned, cloud bits) is excluded.
PRESERVED_ATTRIBUTES = (
    FILE_ATTRIBUTE_READONLY
    | FILE_ATTRIBUTE_HIDDEN
    | FILE_ATTRIBUTE_SYSTEM
    | FILE_ATTRIBUTE_ARCHIVE
    | FILE_ATTRIBUTE_NOT_CONTENT_INDEXED
)
FILE_ATTRIBUTE_OFFLINE = 0x1000
FILE_ATTRIBUTE_RECALL_ON_OPEN = 0x40000
FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS = 0x400000
_CLOUD_MASK = (
    FILE_ATTRIBUTE_OFFLINE | FILE_ATTRIBUTE_RECALL_ON_OPEN | FILE_ATTRIBUTE_RECALL_ON_DATA_ACCESS
)

_RESERVED = (
    {"CON", "PRN", "AUX", "NUL"}
    | {f"COM{i}" for i in range(1, 10)}
    | {f"LPT{i}" for i in range(1, 10)}
)
_ILLEGAL_CHARS = set('<>:"/\\|?*')
_IS_WINDOWS = sys.platform == "win32"
_ERROR_FILE_NOT_FOUND = 2
_ERROR_PATH_NOT_FOUND = 3


def _k32():
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.CreateFileW.restype = ctypes.c_void_p
    k32.CreateFileW.argtypes = [
        ctypes.c_wchar_p, ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
        ctypes.c_uint32, ctypes.c_uint32, ctypes.c_void_p,
    ]
    k32.CloseHandle.argtypes = [ctypes.c_void_p]
    return k32


# ---- paths -------------------------------------------------------------------

def to_long(path: str | os.PathLike[str]) -> str:
    """Return an absolute path with the long-path prefix (UNC aware)."""
    p = os.path.abspath(os.fspath(path))
    if p.startswith("\\\\?\\"):
        return p
    if p.startswith("\\\\"):
        return "\\\\?\\UNC\\" + p[2:]
    return "\\\\?\\" + p


def _strip_long(p: str) -> str:
    if p.startswith("\\\\?\\UNC\\"):
        return "\\\\" + p[8:]
    if p.startswith("\\\\?\\"):
        return p[4:]
    return p


def norm(path: str | os.PathLike[str]) -> str:
    """realpath + normcase (without any long-path prefix)."""
    return os.path.normcase(os.path.realpath(_strip_long(os.fspath(path))))


def _has_dotdot(path: str | os.PathLike[str]) -> bool:
    return ".." in re.split(r"[\\/]+", os.fspath(path))


def is_within(child: str | os.PathLike[str], root: str | os.PathLike[str]) -> bool:
    """True if child is root or inside root (after realpath + normcase).

    A raw ``..`` component in either input is rejected (False) before resolution.
    """
    if _has_dotdot(child) or _has_dotdot(root):
        return False
    c, r = norm(child), norm(root)
    try:
        return os.path.commonpath([c, r]) == r
    except ValueError:  # different drives
        return False


# ---- attributes --------------------------------------------------------------

def attributes(path: str | os.PathLike[str]) -> int:
    """Windows attribute bitmask (lstat: does not follow the final reparse point)."""
    return os.lstat(to_long(path)).st_file_attributes  # type: ignore[attr-defined]


def set_attributes(path: str | os.PathLike[str], attrs: int) -> None:
    """Set the preservable attribute bits of path (masked to PRESERVED_ATTRIBUTES).

    A result of 0 is written as NORMAL. Raises OSError on failure. No-op off Windows.
    """
    if not _IS_WINDOWS:
        return
    value = attrs & PRESERVED_ATTRIBUTES or FILE_ATTRIBUTE_NORMAL
    k32 = ctypes.WinDLL("kernel32", use_last_error=True)
    k32.SetFileAttributesW.restype = ctypes.c_int
    k32.SetFileAttributesW.argtypes = [ctypes.c_wchar_p, ctypes.c_uint32]
    if not k32.SetFileAttributesW(to_long(path), value):
        raise ctypes.WinError(ctypes.get_last_error())


def clear_attributes(path: str | os.PathLike[str]) -> None:
    """Set NORMAL so the file can be deleted. For failure paths only; swallows OSError."""
    try:
        set_attributes(path, 0)
    except OSError:
        pass


def is_hidden(attrs: int) -> bool:
    return bool(attrs & FILE_ATTRIBUTE_HIDDEN)


def is_system(attrs: int) -> bool:
    return bool(attrs & FILE_ATTRIBUTE_SYSTEM)


def is_readonly(attrs: int) -> bool:
    return bool(attrs & FILE_ATTRIBUTE_READONLY)


def is_reparse(attrs: int) -> bool:
    return bool(attrs & FILE_ATTRIBUTE_REPARSE_POINT)


def is_cloud_placeholder(attrs: int) -> bool:
    return bool(attrs & _CLOUD_MASK)


def has_reparse_ancestor(path: str | os.PathLike[str], root: str | os.PathLike[str]) -> bool:
    """True if path itself or any directory between root (exclusive) and path is a reparse point.

    Works on the given (unresolved) path so links are not silently followed. The root itself
    is not checked (guard/roots.py refuses reparse roots). Non-existent trailing components
    are skipped (a destination may not exist yet). A path not under root fails closed (True).
    """
    p = Path(os.path.abspath(_strip_long(os.fspath(path))))
    r = Path(os.path.abspath(_strip_long(os.fspath(root))))
    try:
        rel = Path(os.path.normcase(p)).relative_to(Path(os.path.normcase(r)))
    except ValueError:
        return True
    cur = r
    for part in rel.parts:
        cur = cur / part
        try:
            if is_reparse(attributes(cur)):
                return True
        except FileNotFoundError:
            break
        except OSError:
            return True  # cannot inspect: fail closed
    return False


# ---- locks -------------------------------------------------------------------

def is_locked(path: str | os.PathLike[str]) -> bool:
    """True if the file cannot be opened exclusively (share mode 0). Fails closed on odd errors."""
    if not _IS_WINDOWS:
        return False
    k32 = _k32()
    h = k32.CreateFileW(to_long(path), 0x80000000, 0, None, 3, 0x80, None)
    if h is None or h == ctypes.c_void_p(-1).value:
        err = ctypes.get_last_error()
        if err in (_ERROR_FILE_NOT_FOUND, _ERROR_PATH_NOT_FOUND):
            return False
        return True
    k32.CloseHandle(h)
    return False


def office_owner_file_exists(path: str | os.PathLike[str]) -> bool:
    """True if an Office owner file ``~$<name>`` exists next to path."""
    p = Path(_strip_long(os.fspath(path)))
    name = p.name
    # Office replaces the first 1-2 characters of the name with ~$ for long names.
    candidates = {f"~${name}", f"~${name[1:]}", f"~${name[2:]}"}
    try:
        return any(os.path.lexists(to_long(p.parent / c)) for c in candidates if len(c) > 2)
    except OSError:
        return False


# ---- volume info -------------------------------------------------------------

def _existing_ancestor(path: str | os.PathLike[str]) -> str:
    p = os.path.abspath(_strip_long(os.fspath(path)))
    while not os.path.exists(p):
        parent = os.path.dirname(p)
        if parent == p:
            break
        p = parent
    return p


def free_bytes(path: str | os.PathLike[str]) -> int:
    """Free bytes on the volume holding path (nearest existing ancestor)."""
    return shutil.disk_usage(_existing_ancestor(path)).free


def total_bytes(path: str | os.PathLike[str]) -> int:
    return shutil.disk_usage(_existing_ancestor(path)).total


def volume_id(path: str | os.PathLike[str]) -> int:
    """Volume serial number (st_dev on Windows) of the nearest existing ancestor."""
    return os.stat(_existing_ancestor(path)).st_dev


# ---- names -------------------------------------------------------------------

def illegal_name_reason(name: str) -> str | None:
    """Reason string if ``name`` (one path component) is illegal on Windows, else None."""
    if not name:
        return "empty name"
    for ch in name:
        if ch in _ILLEGAL_CHARS:
            return f"illegal character {ch!r}"
        if ord(ch) < 32:
            return "control character"
    if name.endswith(".") or name.endswith(" "):
        return "trailing dot or space"
    stem = name.split(".", 1)[0].rstrip(" ")
    if stem.upper() in _RESERVED:
        return f"reserved name {stem.upper()}"
    return None


def long_paths_enabled() -> bool:
    """Read-only registry check of LongPathsEnabled."""
    if not _IS_WINDOWS:
        return False
    try:
        import winreg

        with winreg.OpenKey(
            winreg.HKEY_LOCAL_MACHINE, r"SYSTEM\CurrentControlSet\Control\FileSystem"
        ) as k:
            val, _ = winreg.QueryValueEx(k, "LongPathsEnabled")
            return bool(val)
    except OSError:
        return False
