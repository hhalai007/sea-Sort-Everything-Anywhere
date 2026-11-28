"""Protected-location and project-marker detection (pure, no filesystem access).

``protected_reason(rel_parts, dir_entries, extra_names, ancestor_entries)`` answers: is this
directory (identified by its path components relative to the scan root) protected, and why?

A directory is protected when:
  * any component of ``rel_parts`` is a protected name (``.git``, ``node_modules``, ...),
    case-insensitively, or one of ``extra_names``;
  * it contains ``pyvenv.cfg`` (virtualenv);
  * it contains a project marker (``package.json``, ``*.sln``, ``.git``, ...), i.e. it is a
    project root;
  * ``appfolder.app_folder_reason`` flags it (``.exe`` + ``.dll`` with app evidence, a
    program-file majority, or a small folder: application folder);
  * any ancestor directory (``ancestor_entries``, listings of the directories between the
    root and this directory) is itself a project root, venv or app folder, so every
    descendant of a project is protected.

Returns a short reason string, or ``None`` when the directory is not protected.
"""

from __future__ import annotations

import fnmatch
import unicodedata
from collections.abc import Iterable, Sequence
from functools import lru_cache

from filesorter.scanner.appfolder import app_folder_reason
from filesorter.scanner.bundles import Entry

PROTECTED_NAMES = (
    ".git", ".svn", ".hg", "node_modules", ".venv", "venv", "env", "__pycache__",
    "site-packages", ".idea", ".vscode", "$Recycle.Bin", "System Volume Information",
    "AppData", "Program Files", "Program Files (x86)", "ProgramData", "Windows",
)  # fmt: skip

PROJECT_MARKERS = (
    "package.json", "pyproject.toml", "setup.py", "*.sln", "*.csproj", "Cargo.toml",
    "go.mod", "pom.xml", "build.gradle", "CMakeLists.txt", "Makefile", ".git",
)  # fmt: skip

_PROTECTED_KEYS = frozenset(n.casefold() for n in PROTECTED_NAMES)
_MARKER_PATTERNS = tuple(m.casefold() for m in PROJECT_MARKERS)


def _fold(s: str) -> str:
    return unicodedata.normalize("NFC", s).casefold()


def _names(entries: Iterable[Entry | tuple[str, bool] | str]) -> list[str]:
    out = []
    for e in entries:
        out.append(e if isinstance(e, str) else e[0])
    return out


def project_marker(dir_entries: Iterable[Entry | tuple[str, bool] | str]) -> str | None:
    """Return the marker name found in this listing (project root), else None."""
    names = _names(dir_entries)
    folded = [(_fold(n), n) for n in names]
    for pat in _MARKER_PATTERNS:
        for fn, orig in folded:
            if fnmatch.fnmatchcase(fn, pat):
                return orig
    return None


def _own_reason(dir_entries: Sequence[Entry | tuple[str, bool] | str]) -> str | None:
    return _own_reason_cached(tuple(_names(dir_entries)))


@lru_cache(maxsize=512)
def _own_reason_cached(names_t: tuple[str, ...]) -> str | None:
    names = {_fold(n) for n in names_t}
    if "pyvenv.cfg" in names:
        return "virtualenv (pyvenv.cfg)"
    marker = project_marker(names_t)
    if marker:
        return f"project root (contains {marker})"
    return app_folder_reason(names_t)


def protected_reason(
    rel_parts: Sequence[str],
    dir_entries: Iterable[Entry | tuple[str, bool] | str] = (),
    extra_names: Iterable[str] = (),
    ancestor_entries: Iterable[Iterable[Entry | tuple[str, bool] | str]] = (),
) -> str | None:
    extra = {_fold(n) for n in extra_names}
    for part in rel_parts:
        k = _fold(part)
        if k in _PROTECTED_KEYS:
            return f"protected folder name: {part}"
        if k in extra:
            return f"protected by settings: {part}"
    own = _own_reason(list(dir_entries))
    if own:
        return own
    for ancestor in ancestor_entries:
        reason = _own_reason(list(ancestor))
        if reason:
            return f"inside {reason}"
    return None
