"""Scan root validation (plan section 3.2). Also used for the pre-scan."""

from __future__ import annotations

import os
from pathlib import Path

from filesorter import config
from filesorter.errors import RootRefused
from filesorter.fsutil import winpaths as wp


def _env_path(*names: str) -> str | None:
    for n in names:
        v = os.environ.get(n)
        if v:
            return v
    return None


def _same(a: str, b: str) -> bool:
    return wp.norm(a) == wp.norm(b)


def _inside_or_equal(child: str, parent: str) -> bool:
    c, p = wp.norm(child), wp.norm(parent)
    try:
        return os.path.commonpath([c, p]) == p
    except ValueError:
        return False


def check_scan_root(
    path: str | os.PathLike[str], app_home: Path | None = None, settings: object | None = None
) -> list[str]:
    """Return refusal reasons for ``path`` (empty list means the root is acceptable)."""
    raw = os.fspath(path) if path is not None else ""
    if not isinstance(raw, str) or not raw.strip():
        return ["path is empty"]
    raw = raw.strip()
    if raw.startswith("\\\\") and not (
        raw.startswith("\\\\?\\") and not raw.startswith("\\\\?\\UNC\\")
    ):
        return ["network (UNC) paths are not supported"]
    stripped = wp._strip_long(raw)
    if not os.path.isabs(stripped):
        return ["path must be absolute"]
    p = os.path.abspath(stripped)
    reasons: list[str] = []

    if not os.path.exists(wp.to_long(p)):
        return ["path does not exist"]
    if not os.path.isdir(wp.to_long(p)):
        return ["path is not a folder"]
    try:
        if wp.is_reparse(wp.attributes(p)):
            return ["folder is a symlink, junction or other reparse point"]
    except OSError as e:
        return [f"cannot inspect folder: {e}"]

    real = os.path.realpath(p)
    drive, tail = os.path.splitdrive(real)
    if not tail.strip("\\/"):
        reasons.append("drive roots are not allowed")

    sysdrive = os.environ.get("SystemDrive", "C:")
    windir = _env_path("WINDIR", "SystemRoot") or sysdrive + "\\Windows"
    if _inside_or_equal(real, windir):
        reasons.append("the Windows folder is not allowed")

    program_dirs = {
        v
        for v in (
            _env_path("ProgramFiles"),
            _env_path("ProgramFiles(x86)"),
            _env_path("ProgramW6432"),
            sysdrive + "\\Program Files",
            sysdrive + "\\Program Files (x86)",
        )
        if v
    }
    if any(_inside_or_equal(real, d) for d in program_dirs):
        reasons.append("Program Files folders are not allowed")

    programdata = _env_path("ProgramData") or sysdrive + "\\ProgramData"
    if _inside_or_equal(real, programdata):
        reasons.append("ProgramData is not allowed")

    profile = _env_path("USERPROFILE") or str(Path.home())
    users_dir = os.path.dirname(os.path.abspath(profile))
    if _same(real, profile):
        reasons.append("the user profile folder itself is not allowed (choose a subfolder)")
    elif _same(real, users_dir):
        reasons.append("the Users folder is not allowed")
    elif _same(os.path.dirname(real), users_dir):
        reasons.append("a user profile folder is not allowed (choose a subfolder)")

    appdata_dirs = {os.path.join(profile, "AppData")}
    for env_name in ("APPDATA", "LOCALAPPDATA"):
        v = _env_path(env_name)
        if v:
            appdata_dirs.add(v)
            appdata_dirs.add(os.path.dirname(os.path.abspath(v)))  # ...\AppData
    for sub in ("Local", "Roaming", "LocalLow"):
        appdata_dirs.add(os.path.join(profile, "AppData", sub))
    appdata_hit = False
    for d in appdata_dirs:
        if _inside_or_equal(real, d) or _inside_or_equal(d, real):
            # Only a Temp folder directly under this AppData tree is exempt (scratch space).
            temp_dirs = {os.path.join(d, "Local", "Temp"), os.path.join(d, "Temp")}
            for t in (os.environ.get("TEMP"), os.environ.get("TMP")):
                if t and _inside_or_equal(os.path.realpath(t), os.path.realpath(d)):
                    temp_dirs.add(t)
            if any(
                _inside_or_equal(real, os.path.realpath(t)) for t in temp_dirs
            ) and not _inside_or_equal(d, real):
                continue
            appdata_hit = True
            break
    if appdata_hit:
        reasons.append("AppData is not allowed")

    home = app_home if app_home is not None else config.app_home()
    home_s = os.fspath(home)
    if _inside_or_equal(real, home_s):
        reasons.append("the application data folder is not allowed")
    elif _inside_or_equal(os.path.realpath(home_s), real):
        reasons.append("the folder contains the application data folder")

    names = {"_sorted", "_filesorter_quarantine"}
    if settings is not None:
        names.add(str(settings.sorted_dir).casefold())
        names.add(str(settings.quarantine_dir).casefold())
    parts = [c.casefold() for c in tail.replace("/", "\\").split("\\") if c]
    if any(c in names for c in parts):
        reasons.append("the folder is or is inside a File Sorter output folder (sorted/quarantine)")

    return reasons


def validate_scan_root(
    path: str | os.PathLike[str], app_home: Path | None = None, settings: object | None = None
) -> Path:
    """Return the normalized (real) root path or raise ``RootRefused`` with clear reasons.

    The exception carries the individual messages in ``.reasons``.
    """
    reasons = check_scan_root(path, app_home, settings)
    if reasons:
        err = RootRefused("; ".join(reasons))
        err.reasons = reasons  # type: ignore[attr-defined]
        raise err
    return Path(os.path.realpath(wp._strip_long(os.fspath(path).strip())))
