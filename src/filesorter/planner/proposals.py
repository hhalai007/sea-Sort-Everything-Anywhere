"""Build proposals from classifier suggestions plus a guard preview (dry run, read-only).

Only ``selected=1`` files are ever classified or proposed. The guard preview of every proposal
uses the scan's stored extension filter and the full bundle membership (including
``selected=0`` members), so a selected member of a partially selected bundle is previewed as
blocked (``BUNDLE_PARTIAL_SELECTION``).

Age / date filter (plan 05): every candidate is re-checked against the scan's stored
``AgeFilter`` (read from the scan row only); files that do not match are skipped and counted in
``PlanResult.skipped_age``. Duplicate detection considers ONLY eligible files (selected, extension
allowed, age matching): a non-eligible file is never a duplicate candidate nor a keeper, and if an
eligible file's only identical twin is non-eligible, no duplicate proposal is made for either.
Within the eligible set the keeper is the oldest mtime, then the shortest path.
"""

from __future__ import annotations

import os
import sqlite3
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from filesorter.classifier.base import Classifier
from filesorter.classifier.registry import classify_records
from filesorter.db import repo
from filesorter.db.connection import transaction
from filesorter.fsutil.hashing import sha256_file
from filesorter.fsutil.probe import CachingProbe, FsProbe
from filesorter.guard.guard import evaluate
from filesorter.models import (
    Action,
    ActionRequest,
    AgeFilter,
    ExtFilter,
    FileRecord,
    GuardCode,
    GuardStatus,
    JournalOp,
    Suggestion,
)
from filesorter.planner.destinations import (
    DestinationAllocator,
    category_dir_parts,
    rel_key,
    rel_str,
)
from filesorter.planner.duplicates import find_duplicate_sets

DUPLICATE_CATEGORY = "Duplicates"
SOURCE_DUPLICATE = "duplicate"
PREVIEW_QUARANTINE_BATCH = "_preview"

ProgressCb = Callable[[int, int], None]


@dataclass
class PlanResult:
    scan_id: int
    proposals_created: int = 0
    replaced_pending: int = 0
    by_action: dict[str, int] = field(default_factory=dict)
    by_guard_status: dict[str, int] = field(default_factory=dict)
    duplicate_sets: int = 0
    skipped_not_selected: int = 0
    skipped_age: int = 0
    provider_used: str = ""
    fallback_count: int = 0
    warnings: list[str] = field(default_factory=list)
    classifier_report: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "scan_id": self.scan_id,
            "proposals_created": self.proposals_created,
            "replaced_pending": self.replaced_pending,
            "by_action": dict(self.by_action),
            "by_guard_status": dict(self.by_guard_status),
            "duplicate_sets": self.duplicate_sets,
            "skipped_age": self.skipped_age,
            "provider_used": self.provider_used,
            "fallback_count": self.fallback_count,
            "warnings": list(self.warnings),
        }


@dataclass
class _Entry:
    file: FileRecord
    group_key: str
    action: Action
    category: str
    dest_parts: tuple[str, ...] | None
    confidence: float
    source: str
    rationale: str
    bundle_id: int | None = None


def _group_key(f: FileRecord) -> str:
    # Prefixed so a bundle id can never collide with a file id.
    return f"bundle:{f.bundle_id}" if f.bundle_id is not None else f"file:{f.id}"


def _finding_dict(f: Any) -> dict[str, str]:
    return {"code": f.code.value, "severity": f.severity, "message": f.message}


def _safe_hash(f: FileRecord) -> str | None:
    try:
        return sha256_file(Path(f.abs_path))
    except OSError:
        return None


_HASH_THREADS = 8


def _prehash(files: list[FileRecord]) -> Callable[[FileRecord], str | None]:
    """Hash, in parallel, only the files whose size is shared (the only ones that can match).

    Opening many small files is latency bound (antivirus, NTFS), so threads help a lot. The
    returned function is a plain lookup; reads stay read-only.
    """
    by_size: dict[int, list[FileRecord]] = {}
    for f in files:
        if f.size > 0:
            by_size.setdefault(f.size, []).append(f)
    todo = [f for g in by_size.values() if len(g) > 1 for f in g]
    done: dict[int, str | None] = {}
    if len(todo) > 16:
        with ThreadPoolExecutor(max_workers=_HASH_THREADS) as ex:
            for f, h in zip(todo, ex.map(_safe_hash, todo), strict=True):
                done[f.id] = h
    return lambda f: done[f.id] if f.id in done else _safe_hash(f)


def build_proposals(
    conn: sqlite3.Connection,
    scan_id: int,
    settings: Any,
    classifier: Classifier,
    probe: FsProbe,
    progress_cb: ProgressCb | None = None,
) -> PlanResult:
    """Classify the scan's selected files and store guard-checked proposals (all ``pending``).

    Re-planning replaces only ``pending`` proposals; files that already have a decided
    (approved/rejected/executed/...) proposal are left alone.
    """
    scan = repo.get_scan(conn, scan_id)
    if scan is None:
        raise LookupError(f"scan {scan_id} not found")
    root = Path(scan["root_path"])
    ext_filter: ExtFilter = repo.get_scan_ext_filter(conn, scan_id)
    age_filter: AgeFilter = repo.get_scan_age_filter(conn, scan_id)  # from the scan row only
    result = PlanResult(scan_id=scan_id, provider_used=classifier.name)

    # Decided proposals survive a re-plan: their files and destinations are not reused.
    decided = conn.execute(
        "SELECT file_id, dest_rel_path FROM proposals"
        " WHERE scan_id = ? AND user_status != 'pending'",
        (scan_id,),
    ).fetchall()
    decided_files = {r["file_id"] for r in decided}
    reserved = [r["dest_rel_path"] for r in decided if r["dest_rel_path"]]

    # ---- candidate files: selected only, and re-checked against the stored filter ----------
    files: list[FileRecord] = []
    for f in repo.list_files(conn, scan_id, selected_only=True):
        if f.id in decided_files:
            continue
        if not ext_filter.allows(f.name):
            result.skipped_not_selected += 1
            continue
        if not age_filter.matches(f.mtime_ns, f.btime_ns):
            result.skipped_age += 1
            continue
        files.append(f)
    eligible_ids = {f.id for f in files}

    bundle_cache: dict[int, list[FileRecord]] = {}

    def members_of(bid: int) -> list[FileRecord]:
        if bid not in bundle_cache:
            bundle_cache[bid] = repo.bundle_members(conn, bid)  # includes selected=0 rows
        return bundle_cache[bid]

    protected_bundles = {
        f.bundle_id
        for f in files
        if f.bundle_id is not None and any(m.protected for m in members_of(f.bundle_id))
    }

    entries: list[_Entry] = []
    handled: set[int] = set()

    # ---- protected files: keep only, never classified ---------------------------------------
    for f in files:
        if f.protected or (f.bundle_id is not None and f.bundle_id in protected_bundles):
            reason = f.protect_reason or "part of a bundle that contains protected files"
            entries.append(_Entry(f, _group_key(f), Action.KEEP, "Other", None, 1.0,
                                  "classifier:planner", f"protected: {reason}", f.bundle_id))
            handled.add(f.id)

    # ---- exact duplicates (selected, unprotected, not in a bundle) --------------------------
    candidates = [f for f in files if f.id not in handled and f.bundle_id is None]
    dup_sets = find_duplicate_sets(candidates, _prehash(candidates))
    result.duplicate_sets = len(dup_sets)
    for ds in dup_sets:
        for f in (ds.keeper, *ds.duplicates):
            repo.set_file_sha256(conn, f.id, ds.sha256)
        for dup in ds.duplicates:
            entries.append(_Entry(
                dup, _group_key(dup), Action.QUARANTINE, DUPLICATE_CATEGORY, None, 1.0,
                SOURCE_DUPLICATE, f"exact duplicate of {ds.keeper.rel_path}", None,
            ))
            handled.add(dup.id)

    # ---- classification: one representative per bundle --------------------------------------
    reps: list[FileRecord] = []
    rep_of_bundle: dict[int, int] = {}
    for f in files:
        if f.id in handled:
            continue
        if f.bundle_id is None:
            reps.append(f)
        elif f.bundle_id not in rep_of_bundle:
            anchor_rel = (repo.get_bundle(conn, f.bundle_id) or {}).get("anchor_rel_path")
            sel = [m for m in members_of(f.bundle_id)
                   if m.selected and m.id in eligible_ids and m.id not in handled]
            rep = next((m for m in sel if m.rel_path == anchor_rel), sel[0] if sel else f)
            rep_of_bundle[f.bundle_id] = rep.id
            reps.append(rep)
    suggestions: dict[int, Suggestion] = {}
    if reps:
        for s in classify_records(
            classifier, reps, settings, list(settings.taxonomy),
            settings.quarantine_min_confidence,
        ):
            suggestions[s.file_id] = s
    report = getattr(classifier, "last_run_report", None)
    if isinstance(report, dict):
        result.classifier_report = dict(report)
        result.provider_used = str(report.get("provider_used") or classifier.name)
        result.warnings.extend(str(w) for w in report.get("warnings", []) or [])

    def suggestion_for(rep: FileRecord) -> Suggestion:
        s = suggestions.get(rep.id)
        if s is not None:
            return s
        return Suggestion(rep.id, "Other", Action.KEEP, 0.0, "classifier returned no suggestion",
                          f"classifier:{classifier.name}")

    def src_label(s: Suggestion) -> str:
        return s.source if s.source.startswith("classifier:") else f"classifier:{classifier.name}"

    alloc = DestinationAllocator(root, probe, reserved)
    for f in files:
        if f.id in handled:
            continue
        if f.bundle_id is None:
            s = suggestion_for(f)
            _plan_single(entries, handled, alloc, settings, f, s, src_label(s))
        else:
            sel = [m for m in members_of(f.bundle_id)
                   if m.selected and m.id in eligible_ids and m.id not in handled]
            rep = next(m for m in sel if m.id == rep_of_bundle[f.bundle_id])
            s = suggestion_for(rep)
            _plan_bundle(conn, entries, handled, alloc, settings, f.bundle_id, sel, s,
                         src_label(s))

    # ---- guard preview (before any DB write) ------------------------------------------------
    # The preview uses a per-run caching probe (discarded here); the allocator above and the
    # execution-time guard always use the real, uncached probe.
    verdicts = _guard_all(entries, root, ext_filter, age_filter, settings, CachingProbe(probe),
                          conn, progress_cb)

    # ---- persist: replace pending, insert new ----------------------------------------------
    with transaction(conn):
        cur = conn.execute(
            "DELETE FROM proposals WHERE scan_id = ? AND user_status = 'pending'", (scan_id,)
        )
        result.replaced_pending = cur.rowcount
        for e, (status, findings) in zip(entries, verdicts, strict=True):
            repo.insert_proposal(
                conn, scan_id, e.file.id, e.group_key, e.action, e.category,
                rel_str(e.dest_parts) if e.dest_parts else None, e.confidence, e.source,
                e.rationale, status, findings,
            )
            result.proposals_created += 1
            result.by_action[e.action.value] = result.by_action.get(e.action.value, 0) + 1
            result.by_guard_status[status] = result.by_guard_status.get(status, 0) + 1
            if "(fallback:" in e.source:
                result.fallback_count += 1
    return result


def _plan_single(
    entries: list[_Entry],
    handled: set[int],
    alloc: DestinationAllocator,
    settings: Any,
    f: FileRecord,
    s: Suggestion,
    source: str,
) -> None:
    handled.add(f.id)
    gk = _group_key(f)
    if s.action is Action.QUARANTINE:
        entries.append(_Entry(f, gk, Action.QUARANTINE, s.category, None, s.confidence, source,
                              s.rationale))
        return
    if s.action is Action.KEEP:
        entries.append(_Entry(f, gk, Action.KEEP, s.category, None, s.confidence, source,
                              s.rationale))
        return
    dir_parts = category_dir_parts(settings, s.category, f.ext)
    if rel_key((*dir_parts, f.name)) == os.path.normcase(f.rel_path):
        entries.append(_Entry(f, gk, Action.KEEP, s.category, None, s.confidence, source,
                              "already in the right place"))
        return
    dest = alloc.allocate_file(dir_parts, f.name, current_rel=f.rel_path)
    if rel_key(dest) == os.path.normcase(f.rel_path):
        entries.append(_Entry(f, gk, Action.KEEP, s.category, None, s.confidence, source,
                              "already in the right place"))
        return
    entries.append(_Entry(f, gk, Action.MOVE, s.category, dest, s.confidence, source,
                          s.rationale))


def _plan_bundle(
    conn: sqlite3.Connection,
    entries: list[_Entry],
    handled: set[int],
    alloc: DestinationAllocator,
    settings: Any,
    bundle_id: int,
    selected: list[FileRecord],
    s: Suggestion,
    source: str,
) -> None:
    """One shared destination dir for the bundle's selected members, layout preserved."""
    for m in selected:
        handled.add(m.id)
    gk = f"bundle:{bundle_id}"

    def keep(why: str) -> None:
        for m in selected:
            entries.append(_Entry(m, gk, Action.KEEP, s.category, None, s.confidence, source,
                                  why, bundle_id))

    if s.action is not Action.MOVE:
        # A bundle is never quarantined or split; only whole-bundle moves are proposed.
        keep(s.rationale or "bundle kept together")
        return
    all_members = repo.bundle_members(conn, bundle_id)
    anchor_rel = (repo.get_bundle(conn, bundle_id) or {}).get("anchor_rel_path")
    anchor = next((m for m in all_members if m.rel_path == anchor_rel), all_members[0])
    anchor_dir = os.path.dirname(anchor.abs_path)
    layouts: list[tuple[str, ...]] = []
    for m in selected:
        rel = os.path.relpath(m.abs_path, anchor_dir)
        parts = tuple(p for p in rel.split(os.sep) if p)
        if not parts or parts[0] == ".." or os.path.isabs(rel):
            keep("bundle members do not share a common folder; left in place")
            return
        layouts.append(parts)
    dir_parts = category_dir_parts(settings, s.category, anchor.ext)
    flat = [(*dir_parts, *lay) for lay in layouts]
    if all(rel_key(p) == os.path.normcase(m.rel_path) for p, m in zip(flat, selected,
                                                                      strict=True)):
        keep("already in the right place")
        return
    base = os.path.splitext(anchor.name)[0] or anchor.name
    dests = alloc.allocate_group(dir_parts, layouts, base)
    for m, d in zip(selected, dests, strict=True):
        entries.append(_Entry(m, gk, Action.MOVE, s.category, d, s.confidence, source,
                              s.rationale, bundle_id))


def _guard_all(
    entries: list[_Entry],
    root: Path,
    ext_filter: ExtFilter,
    age_filter: AgeFilter,
    settings: Any,
    probe: FsProbe,
    conn: sqlite3.Connection,
    progress_cb: ProgressCb | None,
) -> list[tuple[str, list[dict[str, str]]]]:
    total = len(entries)
    out: list[tuple[str, list[dict[str, str]]]] = []
    member_paths: dict[int, tuple[Path, ...]] = {}
    for i, e in enumerate(entries):
        out.append(_preview(e, root, ext_filter, age_filter, settings, probe, conn,
                             member_paths))
        if progress_cb is not None:
            progress_cb(i + 1, total)
    # A bundle moves as a unit: if any member is blocked, every member is blocked.
    blocked_groups = {
        e.group_key
        for e, (st, _) in zip(entries, out, strict=True)
        if e.bundle_id is not None
        and st == GuardStatus.BLOCKED.value
        and e.action is not Action.KEEP
    }
    for i, e in enumerate(entries):
        if (e.group_key in blocked_groups and e.action is not Action.KEEP
                and out[i][0] != GuardStatus.BLOCKED.value):
            finding = {
                "code": GuardCode.BUNDLE_BREAK.value,
                "severity": "block",
                "message": "another member of this bundle is blocked; the bundle moves as a unit",
            }
            out[i] = (GuardStatus.BLOCKED.value, [finding, *out[i][1]])
    return out


def _preview(
    e: _Entry,
    root: Path,
    ext_filter: ExtFilter,
    age_filter: AgeFilter,
    settings: Any,
    probe: FsProbe,
    conn: sqlite3.Connection,
    member_paths: dict[int, tuple[Path, ...]] | None = None,
) -> tuple[str, list[dict[str, str]]]:
    if e.action is Action.KEEP:
        return GuardStatus.OK.value, []
    src = Path(e.file.abs_path)
    if e.action is Action.MOVE:
        assert e.dest_parts is not None
        op = JournalOp.MOVE
        # RAW destination: no normalisation, so trailing dots/spaces reach the guard intact.
        dst = root.joinpath(*e.dest_parts)
    else:
        op = JournalOp.QUARANTINE
        dst = root / settings.quarantine_dir / PREVIEW_QUARANTINE_BATCH / e.file.rel_path
    members: tuple[Path, ...] = ()
    if e.bundle_id is not None:
        if member_paths is None:
            member_paths = {}
        if e.bundle_id not in member_paths:
            member_paths[e.bundle_id] = repo.bundle_member_paths(conn, e.bundle_id)
        members = member_paths[e.bundle_id]
    req = ActionRequest(
        op=op, src=src, dst=dst, root=root, size=e.file.size,
        expected_mtime_ns=e.file.mtime_ns, bundle_members=members, ext_filter=ext_filter,
        age_filter=age_filter,
    )
    verdict = evaluate(req, probe, settings)
    return verdict.status.value, [_finding_dict(f) for f in verdict.findings]
