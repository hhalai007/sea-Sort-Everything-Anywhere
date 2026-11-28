"""Application-folder predicate (pure, names only, no filesystem access).

``app_folder_reason(listing)`` is the single source of truth for "is this directory an
installed/portable application folder?" (see plan 06, section 1). It looks only at the NAMES
in one directory listing (``is_dir`` is ignored so the scanner's ``Entry`` listings and the
guard's plain-name listings always agree) and is independent of listing order.

A directory needs at least one ``.exe`` and one ``.dll``. It is then an application folder
when it has strong app evidence (A), when program files are the majority and the executables
are not just installers (B), or when it is small and therefore ambiguous (C). When in doubt it
protects.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from functools import lru_cache

IGNORED_NAMES = frozenset({"desktop.ini", "thumbs.db"})

_SAME_STEM_SUFFIXES = (
    ".dll", ".ini", ".cfg", ".dat", ".pck", ".pdb", ".exe.config", ".exe.manifest",
    ".visualelementsmanifest.xml", "_data",
)  # fmt: skip
_UNINSTALL_RE = re.compile(r"^unins\d{3}\.(?:exe|dat)$")
_UNINSTALL_NAMES = frozenset({"uninstall.exe", "uninst.exe"})
_METADATA_SUFFIXES = (
    ".exe.config", ".exe.manifest", ".dll.config", ".deps.json", ".runtimeconfig.json",
)  # fmt: skip
_CHROMIUM_NAMES = frozenset({
    "resources.pak", "chrome_100_percent.pak", "chrome_200_percent.pak", "icudtl.dat",
    "v8_context_snapshot.bin", "snapshot_blob.bin", "libcef.dll", "chrome_elf.dll",
    "app.asar",
})  # fmt: skip
SUPPORT_EXTS = frozenset({
    ".dll", ".ocx", ".sys", ".cpl", ".ax", ".drv", ".mui", ".tlb", ".pak", ".asar", ".dat",
    ".bin", ".config", ".manifest", ".pdb", ".ini", ".cfg", ".node", ".pyd", ".pck",
})  # fmt: skip
SMALL_FOLDER_MAX = 8

_PREFIX = "application folder (contains .exe and .dll; "


def _fold(s: str) -> str:
    return unicodedata.normalize("NFC", s).casefold()


def _name_of(e: object) -> str:
    return e if isinstance(e, str) else e[0]  # type: ignore[index]


def _ext(folded: str) -> str:
    i = folded.rfind(".")
    return "" if i <= 0 else folded[i:]


def app_folder_reason(listing: Iterable[object]) -> str | None:
    """Reason string if the listing is an application folder, else None."""
    return _evaluate(tuple(_name_of(e) for e in listing))


@lru_cache(maxsize=512)
def _evaluate(names: tuple[str, ...]) -> str | None:
    # folded name -> smallest original spelling (deterministic under any ordering)
    orig: dict[str, str] = {}
    for n in names:
        k = _fold(n)
        if k in IGNORED_NAMES:
            continue
        if k not in orig or n < orig[k]:
            orig[k] = n
    # Count unique folded names; duplicates cannot exist on a case-insensitive FS and
    # counting each folded name once keeps the result order independent.
    exes = D = S = F = 0
    exe_stems: set[str] = set()
    dll_stems: set[str] = set()
    for k in orig:
        ext = _ext(k)
        if not ext:
            continue
        F += 1
        if ext == ".exe":
            exes += 1
            exe_stems.add(k[:-4])
        elif ext == ".dll":
            D += 1
            dll_stems.add(k[:-4])
        if ext in SUPPORT_EXTS:
            S += 1
    if exes == 0 or D == 0:
        return None
    E = exes

    # A1: same stem as an .exe
    for stem in sorted(exe_stems):
        for suf in _SAME_STEM_SUFFIXES:
            other = stem + suf
            if other in orig:
                return f"{_PREFIX}{orig[stem + '.exe']} with {orig[other]})"

    # A2..A5: smallest folded match per clause
    def first(pred) -> str | None:
        hits = [k for k in orig if pred(k)]
        return orig[min(hits)] if hits else None

    hit = first(lambda k: bool(_UNINSTALL_RE.match(k)) or k in _UNINSTALL_NAMES)
    if hit:
        return f"{_PREFIX}uninstaller {hit})"
    both = exe_stems | dll_stems
    hit = first(
        lambda k: k.endswith(_METADATA_SUFFIXES)
        or (k.endswith(".pdb") and k[:-4] in both)
    )
    if hit:
        return f"{_PREFIX}app metadata {hit})"
    hit = first(lambda k: k in _CHROMIUM_NAMES)
    if hit:
        return f"{_PREFIX}Chromium/Electron runtime {hit})"
    if "qt.conf" in orig:
        return f"{_PREFIX}Qt configuration {orig['qt.conf']})"

    # B: program files are the majority and exes are not just installers
    if 2 * (E + S) >= F and 2 * S >= E:
        return f"{_PREFIX}{E + S} of {F} files are program files)"
    # C: small ambiguous folder
    if F <= SMALL_FOLDER_MAX:
        return f"{_PREFIX}small folder with {F} files)"
    return None
