"""Read-only directory walker and scan persistence.

``walk()`` is the single walker used by both the scan and the pre-scan. It never follows
symlinks or junctions, never reads file contents, and never modifies the filesystem.
``run_scan()`` persists what ``walk()`` yields into SQLite, applying the extension filter
(plan section 3.10, layer 3).

Conventions:
  * ``rel_path`` / ``abs_path`` use the OS-native normalised form (backslashes on Windows).
    The scan root itself is recorded as ``"."`` when it is the protected entry.
  * Directory reparse points and protected directories are yielded as ONE ``PROTECTED`` entry
    each and are never descended into. They are stored as ``selected=0, protected=1`` rows so
    they can be shown but never proposed.
  * Files that belong to a bundle carry a ``bundle_key``. A bundle may include whole member
    directories (``X_files/``): every file below such a directory is a member.
"""

from __future__ import annotations

import fnmatch
import mimetypes
import os
import threading
from collections.abc import Callable, Iterator
from contextvars import ContextVar
from dataclasses import dataclass, field
from enum import Enum
from typing import TYPE_CHECKING

from filesorter import agefilter
from filesorter.db import repo
from filesorter.db.connection import transaction
from filesorter.errors import RootRefused
from filesorter.extfilter import ext_of
from filesorter.fsutil import winpaths as wp
from filesorter.models import AGE_FILTER_OFF, AgeFilter, BundleKind, ExtFilter
from filesorter.scanner.bundles import Entry, detect_bundles
from filesorter.scanner.protected import protected_reason

if TYPE_CHECKING:
    import sqlite3

    from filesorter.config import Settings

BATCH_SIZE = 1000
_PROGRESS_EVERY = 200


class EntryKind(str, Enum):
    FILE = "file"
    PROTECTED = "protected"  # protected dir or reparse-point dir: one entry, not descended
    ERROR = "error"  # something could not be listed or stat'ed


@dataclass(frozen=True)
class WalkOptions:
    include_hidden: bool = True
    max_depth: int | None = None  # directories deeper than this are not entered (root = 0)
    exclude_globs: tuple[str, ...] = ()
    sorted_dir: str = "_Sorted"
    quarantine_dir: str = "_FileSorter_Quarantine"
    extra_protected_names: tuple[str, ...] = ()


@dataclass(frozen=True)
class WalkEntry:
    kind: EntryKind
    rel_path: str
    abs_path: str
    name: str
    ext: str = ""
    size: int = 0
    mtime_ns: int = 0
    ctime_ns: int = 0
    btime_ns: int | None = None  # birth time via agefilter.created_ns; None = unknown
    attributes: int = 0
    mime_guess: str | None = None
    bundle_key: str | None = None
    bundle_kind: BundleKind | None = None
    bundle_anchor: str | None = None  # rel_path of the bundle's anchor member
    protect_reason: str | None = None
    error: str | None = None


@dataclass
class ScanProgress:
    entries_seen: int = 0
    stored: int = 0
    filtered: int = 0
    age_filtered: int = 0
    skipped: int = 0
    errors: int = 0
    current: str = ""


@dataclass
class _Bundle:
    kind: BundleKind
    anchor: str
    files: list[WalkEntry] = field(default_factory=list)


@dataclass(frozen=True)
class _BundleTag:
    key: str
    kind: BundleKind
    anchor: str


# --------------------------------------------------------------------------- walker


def _excluded(rel: str, name: str, globs: tuple[str, ...]) -> bool:
    if not globs:
        return False
    rel_posix = rel.replace("\\", "/").casefold()
    n = name.casefold()
    return any(
        fnmatch.fnmatchcase(n, g.casefold()) or fnmatch.fnmatchcase(rel_posix, g.casefold())
        for g in globs
    )


def _join(rel_parts: tuple[str, ...], name: str | None = None) -> str:
    parts = rel_parts if name is None else (*rel_parts, name)
    return os.path.join(*parts) if parts else "."


SkipCallback = Callable[["_BundleTag", str, str], None]
# run_scan installs its collector here so walk() keeps its public signature (and can still be
# replaced as a plain 3-argument generator). Read when walk() is called, not when iterated.
_SKIP_CB: ContextVar[SkipCallback | None] = ContextVar("_SKIP_CB", default=None)


def walk(
    root: str | os.PathLike[str],
    options: WalkOptions | None = None,
    cancel_event: threading.Event | None = None,
) -> Iterator[WalkEntry]:
    """Yield files, protected directories and errors below ``root`` (read-only)."""
    return _walk(root, options, cancel_event, _SKIP_CB.get())


def _walk(
    root: str | os.PathLike[str],
    options: WalkOptions | None,
    cancel_event: threading.Event | None,
    on_skip: SkipCallback | None,
) -> Iterator[WalkEntry]:
    """Implementation of ``walk``; ``on_skip(tag, rel, cause)`` reports bundle members that
    the walk did not yield as stored files (hidden, excluded, too deep, unreadable...)."""
    opts = options or WalkOptions()

    def skipped(tag: _BundleTag | None, rel: str, cause: str) -> None:
        if tag is not None and on_skip is not None:
            on_skip(tag, rel, cause)

    root_abs = os.path.abspath(os.fspath(root))
    skip_top = {opts.sorted_dir.casefold(), opts.quarantine_dir.casefold()}
    extra = tuple(opts.extra_protected_names)

    # Stack items: (rel_parts, depth, inherited bundle tag)
    stack: list[tuple[tuple[str, ...], int, _BundleTag | None]] = [((), 0, None)]
    while stack:
        if cancel_event is not None and cancel_event.is_set():
            return
        rel_parts, depth, inherited = stack.pop()
        dir_abs = os.path.join(root_abs, *rel_parts) if rel_parts else root_abs
        dir_rel = _join(rel_parts)
        try:
            with os.scandir(wp.to_long(dir_abs)) as it:
                dir_entries = sorted(it, key=lambda e: e.name)
                # DirEntry stat data is cached by scandir on Windows; materialise it now
                infos = []
                for e in dir_entries:
                    try:
                        st = e.stat(follow_symlinks=False)
                        infos.append((e, st, None))
                    except OSError as exc:
                        infos.append((e, None, str(exc)))
        except OSError as exc:
            yield WalkEntry(
                kind=EntryKind.ERROR, rel_path=dir_rel, abs_path=dir_abs,
                name=os.path.basename(dir_abs), error=f"cannot list directory: {exc}",
            )
            skipped(inherited, dir_rel, "cannot list directory")
            continue

        listing = [
            Entry(e.name, _is_dir(e, st)) for e, st, _err in infos
        ]

        # The directory itself may be protected (project root, venv, app folder...).
        reason = protected_reason(rel_parts, listing, extra)
        if reason is not None:
            yield _protected_entry(dir_abs, dir_rel, reason, rel_parts)
            skipped(inherited, dir_rel, "protected directory")
            continue

        tags = _tag_bundles(rel_parts, listing) if inherited is None else {}

        subdirs: list[tuple[str, _BundleTag | None]] = []
        for e, st, err in infos:
            name = e.name
            rel = _join(rel_parts, name)
            abs_p = os.path.join(dir_abs, name)
            if err is not None or st is None:
                skipped(inherited or tags.get(name), rel, "cannot stat")
                yield WalkEntry(
                    kind=EntryKind.ERROR, rel_path=rel, abs_path=abs_p, name=name,
                    error=f"cannot stat: {err}",
                )
                continue
            attrs = getattr(st, "st_file_attributes", 0)
            is_dir = _is_dir(e, st)
            tag = inherited or tags.get(name)
            if not opts.include_hidden and wp.is_hidden(attrs):
                skipped(tag, rel, "hidden")
                continue
            if _excluded(rel, name, opts.exclude_globs):
                skipped(tag, rel, "excluded")
                continue
            if is_dir:
                if depth == 0 and name.casefold() in skip_top:
                    continue
                if wp.is_reparse(attrs):
                    yield _protected_entry(
                        abs_p, rel, "reparse point (symlink or junction); not followed",
                        (*rel_parts, name), attrs=attrs,
                    )
                    skipped(tag, rel, "reparse point")
                    continue
                name_reason = protected_reason((*rel_parts, name), (), extra)
                if name_reason is not None:
                    yield _protected_entry(abs_p, rel, name_reason, (*rel_parts, name), attrs=attrs)
                    skipped(tag, rel, "protected directory")
                    continue
                if opts.max_depth is not None and depth + 1 > opts.max_depth:
                    skipped(tag, rel, "beyond max depth")
                    continue
                subdirs.append((name, tag))
                continue
            yield WalkEntry(
                kind=EntryKind.FILE, rel_path=rel, abs_path=abs_p, name=name, ext=ext_of(name),
                size=st.st_size, mtime_ns=st.st_mtime_ns, ctime_ns=st.st_ctime_ns,
                btime_ns=agefilter.created_ns(st),
                attributes=attrs, mime_guess=mimetypes.guess_type(name)[0],
                bundle_key=tag.key if tag else None,
                bundle_kind=tag.kind if tag else None,
                bundle_anchor=tag.anchor if tag else None,
            )
        # reverse so the stack pops in sorted order
        for name, tag in reversed(subdirs):
            stack.append(((*rel_parts, name), depth + 1, tag))


def _is_dir(e: os.DirEntry, st: os.stat_result | None) -> bool:
    if st is not None:
        import stat as _stat

        return _stat.S_ISDIR(st.st_mode) or bool(
            getattr(st, "st_file_attributes", 0) & 0x10  # FILE_ATTRIBUTE_DIRECTORY
        )
    try:
        return e.is_dir(follow_symlinks=False)
    except OSError:
        return False


def _protected_entry(
    abs_p: str, rel: str, reason: str, rel_parts: tuple[str, ...], attrs: int = 0
) -> WalkEntry:
    return WalkEntry(
        kind=EntryKind.PROTECTED, rel_path=rel, abs_path=abs_p,
        name=rel_parts[-1] if rel_parts else os.path.basename(abs_p),
        attributes=attrs, protect_reason=reason,
    )


def _tag_bundles(
    rel_parts: tuple[str, ...], listing: list[Entry]
) -> dict[str, _BundleTag]:
    """Map entry name -> bundle tag for bundles detected in this directory listing."""
    by_name = {e.name: e for e in listing}
    tags: dict[str, _BundleTag] = {}
    for idx, (kind, members) in enumerate(detect_bundles(listing)):
        if kind is BundleKind.APP_FOLDER:  # whole dir is protected instead (never reached)
            continue
        files_first = sorted(members, key=lambda m: (by_name[m].is_dir, m))
        anchor = _join(rel_parts, files_first[0])
        key = f"{_join(rel_parts)}\0{idx}"
        tag = _BundleTag(key, kind, anchor)
        for m in members:
            tags[m] = tag
    return tags


# --------------------------------------------------------------------------- scan


def _snapshot(settings: Settings) -> str:
    try:
        return settings.model_dump_json()
    except Exception:  # noqa: BLE001 - snapshot is informational only
        return "{}"


def options_from_settings(settings: Settings, **overrides: object) -> WalkOptions:
    base = WalkOptions(
        sorted_dir=settings.sorted_dir,
        quarantine_dir=settings.quarantine_dir,
        extra_protected_names=tuple(settings.extra_protected_names),
    )
    if not overrides:
        return base
    from dataclasses import replace

    return replace(base, **overrides)  # type: ignore[arg-type]


def _new_file(
    e: WalkEntry, selected: bool, bundle_id: int | None = None,
    force_protect_reason: str | None = None,
) -> repo.NewFile:
    protected = e.kind is EntryKind.PROTECTED or force_protect_reason is not None
    return repo.NewFile(
        rel_path=e.rel_path, abs_path=e.abs_path, name=e.name, ext=e.ext, size=e.size,
        mtime_ns=e.mtime_ns, ctime_ns=e.ctime_ns, btime_ns=e.btime_ns, attributes=e.attributes,
        mime_guess=e.mime_guess, bundle_id=bundle_id, protected=protected,
        protect_reason=force_protect_reason or e.protect_reason, error=e.error, selected=selected,
    )


def run_scan(
    conn: sqlite3.Connection,
    root: str | os.PathLike[str],
    settings: Settings,
    ext_filter: ExtFilter,
    progress_cb: Callable[[ScanProgress], None] | None = None,
    cancel_event: threading.Event | None = None,
    options: WalkOptions | None = None,
    *,
    age_filter: AgeFilter = AGE_FILTER_OFF,
    age_spec_json: str = "{}",
) -> int:
    """Walk ``root`` and persist the result. Returns the scan id.

    A file is eligible when ``ext_filter.allows(name)`` AND ``age_filter.matches(mtime, btime)``.
    The age filter carries its own fixed reference time; the clock is never read here.
    Ineligible files are counted (``filtered_count`` for the extension, ``age_filtered_count``
    for age) and not stored, except as ``selected=0`` members of a partially eligible bundle.

    Read-only on the filesystem. Per-file errors are recorded and the scan continues.
    On cancel the status becomes ``cancelled`` and buffered bundle members (whose selection
    cannot be decided without the whole bundle) are not stored.
    """
    root_abs = os.path.abspath(os.fspath(root))
    if not os.path.isdir(root_abs):
        raise NotADirectoryError(f"scan root is not a directory: {root_abs}")
    try:
        if wp.is_reparse(wp.attributes(root_abs)):
            raise RootRefused("scan root is a symlink or junction")
        vol = str(wp.volume_id(root_abs))
    except OSError as exc:
        raise RootRefused(f"scan root cannot be inspected: {exc}") from exc

    opts = options or options_from_settings(settings)
    scan_id = repo.create_scan(
        conn, root_abs, ext_filter, root_volume_id=vol, settings_snapshot_json=_snapshot(settings),
        age_filter=age_filter, age_spec_json=age_spec_json,
    )
    prog = ScanProgress()
    pending: list[repo.NewFile] = []
    bundles: dict[str, _Bundle] = {}
    incomplete: dict[str, str] = {}  # bundle key -> reason (first skipped member)
    file_count = 0

    def on_skip(tag: _BundleTag, rel: str, cause: str) -> None:
        incomplete.setdefault(tag.key, f"bundle incomplete in scan: {rel} ({cause})")

    def flush(rows: list[repo.NewFile]) -> None:
        if rows:
            repo.insert_files(conn, scan_id, rows)
            rows.clear()

    def report() -> None:
        if progress_cb is not None:
            progress_cb(prog)

    try:
        token = _SKIP_CB.set(on_skip)
        try:
            walker = walk(root_abs, opts, cancel_event)
        finally:
            _SKIP_CB.reset(token)
        for e in walker:
            prog.entries_seen += 1
            prog.current = e.rel_path
            if e.kind is EntryKind.FILE:
                if e.bundle_key is not None:
                    b = bundles.get(e.bundle_key)
                    if b is None:
                        b = bundles[e.bundle_key] = _Bundle(
                            e.bundle_kind or BundleKind.SIDECAR, e.bundle_anchor or e.rel_path
                        )
                    b.files.append(e)
                elif not ext_filter.allows(e.name):
                    prog.filtered += 1
                elif not age_filter.matches(e.mtime_ns, e.btime_ns):
                    prog.age_filtered += 1
                else:
                    pending.append(_new_file(e, True))
                    file_count += 1
                    prog.stored += 1
            elif e.kind is EntryKind.PROTECTED:
                pending.append(_new_file(e, False))
                prog.skipped += 1
            else:
                pending.append(_new_file(e, False))
                prog.errors += 1
            if len(pending) >= BATCH_SIZE:
                flush(pending)
            if prog.entries_seen % _PROGRESS_EVERY == 0:
                report()

        cancelled = cancel_event is not None and cancel_event.is_set()
        flush(pending)
        if not cancelled:
            file_count += _store_bundles(
                conn, scan_id, bundles, ext_filter, prog, incomplete, age_filter
            )
        repo.update_scan(
            conn, scan_id,
            status="cancelled" if cancelled else "completed",
            finished_at=repo.utcnow(), file_count=file_count, skipped_count=prog.skipped,
            error_count=prog.errors, filtered_count=prog.filtered,
            age_filtered_count=prog.age_filtered,
        )
    except BaseException:
        repo.update_scan(
            conn, scan_id, status="failed", finished_at=repo.utcnow(),
            file_count=file_count, skipped_count=prog.skipped, error_count=prog.errors,
            filtered_count=prog.filtered, age_filtered_count=prog.age_filtered,
        )
        raise
    report()
    return scan_id


def _store_bundles(
    conn: sqlite3.Connection,
    scan_id: int,
    bundles: dict[str, _Bundle],
    ext_filter: ExtFilter,
    prog: ScanProgress,
    incomplete: dict[str, str] | None = None,
    age_filter: AgeFilter = AGE_FILTER_OFF,
) -> int:
    """Store bundles that have at least one eligible member; count the rest as filtered.

    Per member: eligible = extension allowed AND age matches. A partially eligible bundle is
    stored with ``partial_selection=1`` (shared by both causes) and ineligible members as
    ``selected=0``; it is never split.
    """
    stored = 0
    rows: list[repo.NewFile] = []
    incomplete = incomplete or {}
    for _key, b in sorted(bundles.items()):
        ext_ok = [ext_filter.allows(f.name) for f in b.files]
        flags = [
            ok and age_filter.matches(f.mtime_ns, f.btime_ns)
            for f, ok in zip(b.files, ext_ok, strict=True)
        ]
        if not any(flags):
            prog.filtered += sum(1 for ok in ext_ok if not ok)
            prog.age_filtered += sum(1 for ok in ext_ok if ok)
            continue
        with transaction(conn):
            bundle_id = repo.insert_bundle(
                conn, scan_id, b.kind, b.anchor, partial_selection=not all(flags)
            )
            for f, sel in zip(b.files, flags, strict=True):
                rows.append(_new_file(f, sel, bundle_id, incomplete.get(_key)))
                if sel:
                    stored += 1
                    prog.stored += 1
            repo.insert_files(conn, scan_id, rows)
            rows.clear()
    return stored


__all__ = [
    "EntryKind", "ScanProgress", "WalkEntry", "WalkOptions", "options_from_settings",
    "run_scan", "walk",
]
