"""Individual guard rules: pure functions ``(req, probe, settings) -> GuardFinding | None``.

All filesystem queries go through the ``FsProbe``. Rules fail closed: when the probe cannot
answer (OSError), the rule blocks instead of passing.

``RULES`` lists every rule with the operations it applies to. The three v2 rules
(EXTENSION_NOT_SELECTED, BUNDLE_PARTIAL_SELECTION, EXTENSION_CHANGED) never apply to
``undo_move``, ``restore`` or ``purge``: returning a file to where it came from must always be
possible, and purge is confined to the quarantine root. The same holds for the two age/date
rules (AGE_OUT_OF_RANGE, BUNDLE_PARTIAL_AGE, ``move``/``quarantine`` only). They compare the
LIVE timestamp read through ``probe.stat`` with the scan's stored window and reference; they
never read the clock, and fail closed on unreadable, missing, zero, negative or future ones.

PATH_TOO_LONG uses the hard 32 000 limit for ``undo_move`` and ``restore`` (the original path
may exceed 259 characters and the mover uses ``\\\\?\\`` paths); ``move``, ``quarantine`` and
``mkdir`` keep ``settings.max_path``.
"""

from __future__ import annotations

import os
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from filesorter.agefilter import created_ns, timestamp_matches
from filesorter.extfilter import ext_of
from filesorter.fsutil import winpaths as wp
from filesorter.fsutil.probe import FsProbe
from filesorter.models import (
    ActionRequest,
    AgeFilter,
    AgeFilterMode,
    GuardCode,
    GuardFinding,
    JournalOp,
    TimeField,
)
from filesorter.scanner.protected import protected_reason

RuleFn = Callable[[ActionRequest, FsProbe, Any], "GuardFinding | None"]

_MOVEQ = frozenset({JournalOp.MOVE, JournalOp.QUARANTINE})
_RESTORE_OPS = frozenset({JournalOp.UNDO_MOVE, JournalOp.RESTORE})
_FILEOPS = _MOVEQ | _RESTORE_OPS
_ALL_OPS = frozenset(JournalOp)

_GIB = 1024**3
_MAX_PATH_LONG = 32_000
_MAX_PATH_SHORT = 259


def _block(code: GuardCode, msg: str) -> GuardFinding:
    return GuardFinding(code, "block", msg)


def _warn(code: GuardCode, msg: str) -> GuardFinding:
    return GuardFinding(code, "warn", msg)


def _target(req: ActionRequest) -> Path:
    return req.dst if req.dst is not None else req.src


def _clean(p: Path | str) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(wp._strip_long(os.fspath(p)))))


def _quarantine_root(req: ActionRequest, settings: Any) -> Path:
    return req.root / settings.quarantine_dir


def _rel_parts(path: Path, root: Path) -> tuple[str, ...] | None:
    """Lexical path components of ``path`` below ``root`` (None if not below)."""
    pp = Path(os.path.abspath(wp._strip_long(os.fspath(path)))).parts
    rp = Path(os.path.abspath(wp._strip_long(os.fspath(root)))).parts
    if len(pp) < len(rp):
        return None
    if [os.path.normcase(x) for x in pp[: len(rp)]] != [os.path.normcase(x) for x in rp]:
        return None
    return tuple(pp[len(rp) :])


# ---- rules ------------------------------------------------------------------------------


def outside_root(req: ActionRequest, probe: FsProbe, settings: Any) -> GuardFinding | None:
    paths = [p for p in (req.src, req.dst, *req.bundle_members) if p is not None]
    for p in paths:
        try:
            ok = probe.is_within(p, req.root)
        except OSError:
            ok = False
        if not ok:
            return _block(GuardCode.OUTSIDE_ROOT, f"path is outside the scan root: {p}")
    if req.op is JournalOp.PURGE:
        qroot = _quarantine_root(req, settings)
        try:
            ok = probe.is_within(req.src, qroot)
        except OSError:
            ok = False
        if not ok:
            return _block(GuardCode.OUTSIDE_ROOT, "purge is confined to the quarantine folder")
    return None


def reparse_point(req: ActionRequest, probe: FsProbe, settings: Any) -> GuardFinding | None:
    paths = [p for p in (req.src, req.dst, *req.bundle_members) if p is not None]
    for p in paths:
        try:
            bad = probe.has_reparse_ancestor(p, req.root)
        except OSError:
            bad = True
        if bad:
            return _block(
                GuardCode.REPARSE_POINT, f"path is or passes through a link/junction: {p}"
            )
    return None


def locked(req: ActionRequest, probe: FsProbe, settings: Any) -> GuardFinding | None:
    try:
        if probe.is_locked(req.src):
            return _block(GuardCode.LOCKED, "file is locked by another process")
        if probe.office_owner_file_exists(req.src):
            return _block(GuardCode.LOCKED, "an Office owner file (~$) exists; file is open")
    except OSError as e:
        return _block(GuardCode.LOCKED, f"cannot check lock state: {e}")
    return None


def system_file(req: ActionRequest, probe: FsProbe, settings: Any) -> GuardFinding | None:
    try:
        attrs = probe.attributes(req.src)
    except OSError as e:
        return _block(GuardCode.SYSTEM_FILE, f"cannot read file attributes: {e}")
    if wp.is_system(attrs):
        return _block(GuardCode.SYSTEM_FILE, "file has the SYSTEM attribute")
    if req.op in _MOVEQ and wp.is_hidden(attrs):
        if getattr(settings, "block_hidden", False):
            return _block(GuardCode.SYSTEM_FILE, "file is hidden and hidden files are blocked")
        return _warn(GuardCode.SYSTEM_FILE, "file is hidden")
    return None


def _check_dirs_protected(
    path: Path, req: ActionRequest, probe: FsProbe, settings: Any, *, tolerate_missing: bool
) -> str | None:
    """Reason if the directory holding ``path`` is a protected location, else None."""
    parts = _rel_parts(path.parent, req.root)
    if parts is None:
        return None  # OUTSIDE_ROOT reports this
    extra = tuple(getattr(settings, "extra_protected_names", ()) or ())
    # Directories from the root down to path.parent (inclusive).
    dirs = [req.root]
    cur = req.root
    for part in parts:
        cur = cur / part
        dirs.append(cur)
    listings: list[list[str]] = []
    for d in dirs:
        try:
            listings.append(list(probe.listdir(d)))
        except FileNotFoundError:
            if tolerate_missing:
                listings.append([])
            else:
                return f"cannot inspect directory {d}: not found"
        except OSError as e:
            return f"cannot inspect directory {d}: {e}"
    return protected_reason(parts, listings[-1], extra, listings[:-1])


def protected_location(req: ActionRequest, probe: FsProbe, settings: Any) -> GuardFinding | None:
    reason = _check_dirs_protected(req.src, req, probe, settings, tolerate_missing=False)
    if reason:
        return _block(GuardCode.PROTECTED_LOCATION, f"source is in a protected location: {reason}")
    return None


def cloud_placeholder(req: ActionRequest, probe: FsProbe, settings: Any) -> GuardFinding | None:
    try:
        attrs = probe.attributes(req.src)
    except OSError as e:
        return _block(GuardCode.CLOUD_PLACEHOLDER, f"cannot read file attributes: {e}")
    if wp.is_cloud_placeholder(attrs):
        return _block(
            GuardCode.CLOUD_PLACEHOLDER,
            "cloud placeholder (online-only file); moving would recall it",
        )
    return None


def dest_exists(req: ActionRequest, probe: FsProbe, settings: Any) -> GuardFinding | None:
    if req.dst is None:
        return None
    try:
        exists = probe.exists(req.dst)
    except OSError as e:
        return _block(GuardCode.DEST_EXISTS, f"cannot check destination: {e}")
    if exists:
        return _block(GuardCode.DEST_EXISTS, f"destination already exists: {req.dst}")
    return None


def disk_space(req: ActionRequest, probe: FsProbe, settings: Any) -> GuardFinding | None:
    if req.dst is None:
        return None
    try:
        free = probe.free_bytes(req.dst)
        total = probe.total_bytes(req.dst)
    except OSError as e:
        return _block(GuardCode.DISK_SPACE, f"cannot read free disk space: {e}")
    needed = req.size + max(_GIB, total // 20)
    if free < needed:
        return _block(
            GuardCode.DISK_SPACE, f"not enough free space: need {needed} bytes, have {free}"
        )
    return None


def path_too_long(req: ActionRequest, probe: FsProbe, settings: Any) -> GuardFinding | None:
    if req.op in _RESTORE_OPS:
        # Returning a file to its origin must always be possible: the original path may be
        # longer than 259 characters (it existed), and the mover uses \\?\ paths for every
        # file operation. Only a pathological target beyond the hard limit is blocked.
        limit = _MAX_PATH_LONG
    else:
        try:
            long_ok = (
                bool(getattr(settings, "allow_long_paths", False)) and probe.long_paths_enabled()
            )
        except OSError:
            long_ok = False
        limit = _MAX_PATH_LONG if long_ok else min(int(settings.max_path), _MAX_PATH_SHORT)
    target = _target(req)
    n = len(wp._strip_long(os.path.abspath(os.fspath(target))))
    if n > limit:
        return _block(GuardCode.PATH_TOO_LONG, f"path is {n} characters, limit is {limit}")
    return None


def _raw_components(target: Path, root: Path) -> tuple[str, ...]:
    """Components of ``target`` below ``root`` WITHOUT normalisation.

    ``os.path.abspath`` silently strips trailing dots/spaces on Windows, which would hide
    exactly the names this rule must catch, so the raw ``Path.parts`` are used.
    """
    tp, rp = target.parts, root.parts
    if len(tp) >= len(rp) and [os.path.normcase(x) for x in tp[: len(rp)]] == [
        os.path.normcase(x) for x in rp
    ]:
        return tuple(tp[len(rp) :])
    return tuple(tp[1:])


def illegal_name(req: ActionRequest, probe: FsProbe, settings: Any) -> GuardFinding | None:
    for part in _raw_components(_target(req), req.root):
        reason = wp.illegal_name_reason(part)
        if reason:
            return _block(GuardCode.ILLEGAL_NAME, f"illegal name {part!r}: {reason}")
    return None


def bundle_break(req: ActionRequest, probe: FsProbe, settings: Any) -> GuardFinding | None:
    """A bundle member request must contain src and every member must still be present."""
    if not req.bundle_members:
        return None
    members = {_clean(m) for m in req.bundle_members}
    if _clean(req.src) not in members:
        return _block(GuardCode.BUNDLE_BREAK, "source is not part of the supplied bundle members")
    for m in req.bundle_members:
        try:
            present = probe.exists(m)
        except OSError:
            present = False
        if not present:
            return _block(GuardCode.BUNDLE_BREAK, f"bundle member is missing: {m}")
    if req.dst is not None:
        # Same relative layout: each member lands at dst.parent / (member relative to src.parent).
        src_dir = Path(_clean(req.src)).parent
        for m in req.bundle_members:
            if _clean(m) == _clean(req.src):
                continue
            try:
                rel = Path(_clean(m)).relative_to(src_dir)
            except ValueError:
                continue  # member lives outside src's folder; moved with its own relative path
            try:
                clash = probe.exists(req.dst.parent / rel)
            except OSError:
                clash = True
            if clash:
                return _block(
                    GuardCode.BUNDLE_BREAK, f"bundle member destination already exists: {rel}"
                )
    return None


def changed_since_scan(req: ActionRequest, probe: FsProbe, settings: Any) -> GuardFinding | None:
    try:
        st = probe.stat(req.src)
    except OSError as e:
        return _block(GuardCode.CHANGED_SINCE_SCAN, f"cannot stat source: {e}")
    if st.st_size != req.size or st.st_mtime_ns != req.expected_mtime_ns:
        return _block(GuardCode.CHANGED_SINCE_SCAN, "size or modification time changed since scan")
    return None


def recently_modified(req: ActionRequest, probe: FsProbe, settings: Any) -> GuardFinding | None:
    minutes = int(getattr(settings, "recent_minutes", 0))
    if minutes <= 0:
        return None
    try:
        mtime_ns = probe.stat(req.src).st_mtime_ns
    except OSError:
        return None  # CHANGED_SINCE_SCAN blocks an unreadable source
    age_ns = time.time_ns() - mtime_ns
    if age_ns < minutes * 60 * 1_000_000_000:
        msg = f"file was modified within the last {minutes} minutes"
        if getattr(settings, "block_recent", False):
            return _block(GuardCode.RECENTLY_MODIFIED, msg)
        return _warn(GuardCode.RECENTLY_MODIFIED, msg)
    return None


def same_path(req: ActionRequest, probe: FsProbe, settings: Any) -> GuardFinding | None:
    if req.dst is None:
        return None
    if _clean(req.src) == _clean(req.dst) or wp.norm(req.src) == wp.norm(req.dst):
        return _block(GuardCode.SAME_PATH, "source and destination are the same path")
    return None


def dest_protected(req: ActionRequest, probe: FsProbe, settings: Any) -> GuardFinding | None:
    if req.dst is None:
        return None
    if req.op is JournalOp.MOVE:
        try:
            in_quarantine = probe.is_within(req.dst, _quarantine_root(req, settings))
        except OSError:
            in_quarantine = True
        if in_quarantine:
            return _block(GuardCode.DEST_PROTECTED, "destination is inside the quarantine folder")
    reason = _check_dirs_protected(req.dst, req, probe, settings, tolerate_missing=True)
    if reason:
        return _block(GuardCode.DEST_PROTECTED, f"destination is in a protected location: {reason}")
    return None


def read_only(req: ActionRequest, probe: FsProbe, settings: Any) -> GuardFinding | None:
    try:
        attrs = probe.attributes(req.src)
    except OSError:
        return None  # other rules block unreadable sources
    if wp.is_readonly(attrs):
        return _warn(GuardCode.READ_ONLY, "file is read-only (attribute is preserved)")
    return None


# ---- v2 extension-filter rules ------------------------------------------------------------


def extension_not_selected(
    req: ActionRequest, probe: FsProbe, settings: Any
) -> GuardFinding | None:
    if req.op not in _MOVEQ:
        return None
    if not req.ext_filter.allows(req.src.name):
        return _block(
            GuardCode.EXTENSION_NOT_SELECTED,
            f"extension {ext_of(req.src.name) or '(none)'} was not selected for this scan",
        )
    return None


def bundle_partial_selection(
    req: ActionRequest, probe: FsProbe, settings: Any
) -> GuardFinding | None:
    if req.op not in _MOVEQ or not req.ext_filter.allows(req.src.name):
        return None
    for m in req.bundle_members:
        if not req.ext_filter.allows(m.name):
            return _block(
                GuardCode.BUNDLE_PARTIAL_SELECTION,
                f"bundle member {m.name!r} is not selected; a bundle is never split",
            )
    return None


def extension_changed(req: ActionRequest, probe: FsProbe, settings: Any) -> GuardFinding | None:
    if req.op is not JournalOp.MOVE or req.dst is None:
        return None
    if ext_of(req.dst.name) != ext_of(req.src.name):
        return _block(
            GuardCode.EXTENSION_CHANGED,
            "the destination name has a different extension than the source",
        )
    return None


# ---- v3 age / date filter rules ------------------------------------------------------------


def _iso(ns: int | None) -> str:
    """UTC ISO text of an epoch-ns value (never raises; for messages only)."""
    if ns is None:
        return "none"
    try:
        dt = datetime.fromtimestamp(ns // 1_000_000_000, tz=timezone.utc)
    except (OverflowError, OSError, ValueError, TypeError):
        return f"{ns} ns"
    return dt.strftime("%Y-%m-%dT%H:%M:%SZ")


def _live_timestamp(st: Any, age: AgeFilter) -> int | None:
    """The live timestamp the filter looks at (per ``time_field``), None if unavailable."""
    if age.time_field is TimeField.MODIFIED:
        return getattr(st, "st_mtime_ns", None)
    return created_ns(st)


def _age_bounds_text(age: AgeFilter) -> str:
    return f"[{_iso(age.lo_ns)}, {_iso(age.hi_ns)}) reference {_iso(age.reference_ns)}"


def age_out_of_range(req: ActionRequest, probe: FsProbe, settings: Any) -> GuardFinding | None:
    """Live timestamp of the source must satisfy the scan's stored age filter (never the clock)."""
    age = req.age_filter
    if req.op not in _MOVEQ or age.mode is not AgeFilterMode.ON:
        return None
    try:
        ts = _live_timestamp(probe.stat(req.src), age)
    except OSError as e:
        return _block(GuardCode.AGE_OUT_OF_RANGE, f"cannot read the file's timestamp: {e}")
    if timestamp_matches(ts, age.lo_ns, age.hi_ns, age.reference_ns):  # type: ignore[arg-type]
        return None
    shown = "unknown" if ts is None else _iso(ts) if isinstance(ts, int) else "invalid"
    return _block(
        GuardCode.AGE_OUT_OF_RANGE,
        f"file {age.time_field.value} time {shown} is outside the scan's age/date filter "
        f"{_age_bounds_text(age)}",
    )


def bundle_partial_age(req: ActionRequest, probe: FsProbe, settings: Any) -> GuardFinding | None:
    """A bundle is never split: every member must satisfy the age filter on live timestamps."""
    age = req.age_filter
    if req.op not in _MOVEQ or age.mode is not AgeFilterMode.ON:
        return None
    try:
        src_ts = _live_timestamp(probe.stat(req.src), age)
    except OSError:
        return None  # AGE_OUT_OF_RANGE blocks an unreadable source
    if not timestamp_matches(src_ts, age.lo_ns, age.hi_ns, age.reference_ns):  # type: ignore[arg-type]
        return None  # AGE_OUT_OF_RANGE reports the source itself
    for m in req.bundle_members:
        try:
            ts = _live_timestamp(probe.stat(m), age)
        except OSError as e:
            return _block(
                GuardCode.BUNDLE_PARTIAL_AGE,
                f"bundle member {m.name!r} cannot be checked ({e}); a bundle is never split",
            )
        if not timestamp_matches(ts, age.lo_ns, age.hi_ns, age.reference_ns):  # type: ignore[arg-type]
            return _block(
                GuardCode.BUNDLE_PARTIAL_AGE,
                f"bundle member {m.name!r} is outside the age/date filter; "
                "a bundle is never split",
            )
    return None


# ---- registry -------------------------------------------------------------------------------

_PATHOPS = _FILEOPS | {JournalOp.MKDIR}

RULES: tuple[tuple[GuardCode, frozenset[JournalOp], RuleFn], ...] = (
    (GuardCode.OUTSIDE_ROOT, _ALL_OPS, outside_root),
    (GuardCode.REPARSE_POINT, _ALL_OPS, reparse_point),
    (GuardCode.LOCKED, _FILEOPS | {JournalOp.PURGE}, locked),
    (GuardCode.SYSTEM_FILE, _FILEOPS, system_file),
    (GuardCode.PROTECTED_LOCATION, _MOVEQ, protected_location),
    (GuardCode.CLOUD_PLACEHOLDER, _FILEOPS, cloud_placeholder),
    (GuardCode.DEST_EXISTS, _FILEOPS, dest_exists),
    (GuardCode.DISK_SPACE, _FILEOPS, disk_space),
    (GuardCode.PATH_TOO_LONG, _PATHOPS, path_too_long),
    (GuardCode.ILLEGAL_NAME, _PATHOPS, illegal_name),
    (GuardCode.BUNDLE_BREAK, _MOVEQ, bundle_break),
    (GuardCode.CHANGED_SINCE_SCAN, _FILEOPS, changed_since_scan),
    (GuardCode.RECENTLY_MODIFIED, _MOVEQ, recently_modified),
    (GuardCode.SAME_PATH, _FILEOPS, same_path),
    (GuardCode.DEST_PROTECTED, _MOVEQ, dest_protected),
    (GuardCode.READ_ONLY, _MOVEQ, read_only),
    (GuardCode.EXTENSION_NOT_SELECTED, _MOVEQ, extension_not_selected),
    (GuardCode.BUNDLE_PARTIAL_SELECTION, _MOVEQ, bundle_partial_selection),
    (GuardCode.EXTENSION_CHANGED, frozenset({JournalOp.MOVE}), extension_changed),
    (GuardCode.AGE_OUT_OF_RANGE, _MOVEQ, age_out_of_range),
    (GuardCode.BUNDLE_PARTIAL_AGE, _MOVEQ, bundle_partial_age),
)
