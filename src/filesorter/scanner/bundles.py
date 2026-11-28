"""Bundle detection (pure, no filesystem access).

A bundle is a set of sibling entries in ONE directory that belong together and must move
all-or-nothing. Detection always runs on the full directory listing, independent of any
extension filter.

Input: ``dir_listing`` is an iterable of ``Entry(name, is_dir)`` (plain ``(name, is_dir)``
tuples are accepted too). Output: ``list[(BundleKind, members)]`` where ``members`` is a
tuple of entry names (not paths) from that listing, in sorted order. An entry belongs to at
most one bundle.

``APP_FOLDER`` is special: a directory that ``appfolder.app_folder_reason`` flags (``.exe`` +
``.dll`` plus app evidence, a program-file majority, or a small folder) is
reported with its exe/dll names as members, and callers must treat the whole directory as
protected (see ``protected.protected_reason``) rather than as a movable bundle.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from typing import NamedTuple

from filesorter.models import BundleKind
from filesorter.scanner.appfolder import app_folder_reason


class Entry(NamedTuple):
    name: str
    is_dir: bool = False


SIDECAR_EXTS = frozenset({".xmp", ".aae", ".srt", ".ass", ".sub", ".idx", ".thm", ".lrv"})
MEDIA_EXTS = frozenset(
    {
        ".jpg", ".jpeg", ".png", ".heic", ".heif", ".tif", ".tiff", ".dng", ".cr2", ".cr3",
        ".nef", ".arw", ".raw", ".orf", ".rw2", ".gif", ".webp", ".bmp",
        ".mp4", ".mov", ".mkv", ".avi", ".wmv", ".m4v", ".mts", ".m2ts", ".mpg", ".mpeg",
        ".flv", ".webm", ".3gp",
        ".mp3", ".wav", ".flac", ".m4a", ".aac", ".ogg", ".wma",
    }
)
SHAPEFILE_EXTS = frozenset({".shp", ".shx", ".dbf", ".prj", ".cpg"})
HTML_EXTS = frozenset({".html", ".htm"})

_SPLIT_NUM = re.compile(r"^(?P<base>.+\.(?:7z|zip|rar|tar|gz|xz|bz2))\.(?P<n>\d{3})$")
_ZIP_Z = re.compile(r"^(?P<stem>.+)\.z(?P<n>\d{2})$")
_PART_RAR = re.compile(r"^(?P<stem>.+)\.part(?P<n>\d+)\.rar$")
_RAR_R = re.compile(r"^(?P<stem>.+)\.r(?P<n>\d{2})$")


def _key(s: str) -> str:
    return unicodedata.normalize("NFC", s).casefold()


def _split(name: str) -> tuple[str, str]:
    """(stem, ext) on the last dot; dotfiles have no extension. Keys are folded."""
    k = _key(name)
    i = k.rfind(".")
    if i <= 0:
        return k, ""
    return k[:i], k[i:]


def _norm(listing: Iterable[Entry | tuple[str, bool]]) -> list[Entry]:
    out: list[Entry] = []
    for e in listing:
        if isinstance(e, Entry):
            out.append(e)
        elif isinstance(e, str):
            out.append(Entry(e, False))
        else:
            out.append(Entry(e[0], bool(e[1])))
    return out


def is_app_folder(dir_listing: Iterable[Entry | tuple[str, bool]]) -> bool:
    """True if the listing is an application folder (see ``appfolder.app_folder_reason``).

    Names only: ``is_dir`` is ignored, so scanner and guard listings agree.
    """
    return app_folder_reason(dir_listing) is not None


def detect_bundles(
    dir_listing: Iterable[Entry | tuple[str, bool]],
) -> list[tuple[BundleKind, tuple[str, ...]]]:
    entries = _norm(dir_listing)
    files = [e for e in entries if not e.is_dir]
    dirs = [e for e in entries if e.is_dir]
    claimed: set[str] = set()  # exact names already in a bundle
    result: list[tuple[BundleKind, tuple[str, ...]]] = []

    def emit(kind: BundleKind, names: Iterable[str]) -> None:
        members = tuple(sorted(set(names)))
        if len(members) < 2 and kind is not BundleKind.APP_FOLDER:
            return
        if any(m in claimed for m in members):
            return
        claimed.update(members)
        result.append((kind, members))

    # --- html + assets dir ---
    dir_by_key = {_key(d.name): d.name for d in dirs}
    for f in sorted(files, key=lambda e: e.name):
        stem, ext = _split(f.name)
        if ext not in HTML_EXTS:
            continue
        names = [f.name]
        for suffix in ("_files", ".files"):
            if stem + suffix in dir_by_key:
                names.append(dir_by_key[stem + suffix])
        emit(BundleKind.HTML_ASSETS, names)

    # --- cue + bin ---
    by_stem: dict[str, list[Entry]] = {}
    for f in files:
        by_stem.setdefault(_split(f.name)[0], []).append(f)
    for _stem, group in sorted(by_stem.items()):
        exts = {_split(g.name)[1] for g in group}
        if ".cue" in exts and ".bin" in exts:
            emit(
                BundleKind.CUE_BIN,
                [g.name for g in group if _split(g.name)[1] in (".cue", ".bin")],
            )

    # --- shapefile set (needs .shp plus at least one companion) ---
    for _stem, group in sorted(by_stem.items()):
        shp = [g for g in group if _split(g.name)[1] in SHAPEFILE_EXTS]
        if any(_split(g.name)[1] == ".shp" for g in shp) and len(shp) >= 2:
            emit(BundleKind.SHAPEFILE, [g.name for g in shp])

    # --- split archives ---
    split_groups: dict[str, list[str]] = {}
    names_by_key = {_key(f.name): f.name for f in files}
    for f in files:
        k = _key(f.name)
        m = _SPLIT_NUM.match(k)
        if m:
            split_groups.setdefault("n:" + m["base"], []).append(f.name)
            continue
        m = _ZIP_Z.match(k)
        if m:
            split_groups.setdefault("z:" + m["stem"], []).append(f.name)
            base = names_by_key.get(m["stem"] + ".zip")
            if base:
                split_groups["z:" + m["stem"]].append(base)
            continue
        m = _PART_RAR.match(k)
        if m:
            split_groups.setdefault("p:" + m["stem"], []).append(f.name)
            continue
        m = _RAR_R.match(k)
        if m:
            split_groups.setdefault("r:" + m["stem"], []).append(f.name)
            base = names_by_key.get(m["stem"] + ".rar")
            if base:
                split_groups["r:" + m["stem"]].append(base)
    for _, group_names in sorted(split_groups.items()):
        emit(BundleKind.SPLIT_ARCHIVE, group_names)

    # --- sidecars: same stem as a media file, or "<media full name>.<sidecar ext>" ---
    media = [f for f in files if _split(f.name)[1] in MEDIA_EXTS and f.name not in claimed]
    media_by_stem: dict[str, list[str]] = {}
    media_by_full: dict[str, str] = {}
    for f in media:
        media_by_stem.setdefault(_split(f.name)[0], []).append(f.name)
        media_by_full[_key(f.name)] = f.name
    sidecar_groups: dict[str, list[str]] = {}
    for f in sorted(files, key=lambda e: e.name):
        stem, ext = _split(f.name)
        if ext not in SIDECAR_EXTS or f.name in claimed:
            continue
        if stem in media_by_full:
            anchor = media_by_full[stem]
            sidecar_groups.setdefault(_key(anchor), [anchor]).append(f.name)
        elif stem in media_by_stem:
            for anchor in media_by_stem[stem]:
                sidecar_groups.setdefault(_key(anchor), [anchor]).append(f.name)
    for _, group_names in sorted(sidecar_groups.items()):
        emit(BundleKind.SIDECAR, group_names)

    # --- app folder (whole directory is protected; see protected.py) ---
    if is_app_folder(entries):
        emit(
            BundleKind.APP_FOLDER,
            [f.name for f in files if _split(f.name)[1] in (".exe", ".dll")],
        )

    return result
