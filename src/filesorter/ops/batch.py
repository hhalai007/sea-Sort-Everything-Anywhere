"""Run an approved batch (plan sections 3.1 and 3.3).

Only ``approved`` proposals run. The extension filter and the age/date filter are both read
from the SCAN row (``repo.get_scan_ext_filter`` / ``repo.get_scan_age_filter``), the stored
file records are pre-checked against the age filter (AGE_OUT_OF_RANGE / BUNDLE_PARTIAL_AGE,
nothing on disk changes), the mover's guard re-checks live timestamps, bundle members come
from the ``files`` table (including ``selected=0`` rows), and nothing is taken from the
proposal other than the DB ids and ``dest_rel_path`` (re-validated here, re-checked by the guard).

"""

from __future__ import annotations

import os
import threading
from collections.abc import Callable
from dataclasses import dataclass, field
from pathlib import Path, PureWindowsPath
from typing import Any

from filesorter.db import repo
from filesorter.fsutil.probe import FsProbe, RealFsProbe
from filesorter.models import (
    Action,
    ActionRequest,
    FileRecord,
    GuardCode,
    JournalOp,
    UserStatus,
)
from filesorter.ops.mover import MUTATION_LOCK, BatchAlreadyRunning, move_group

__all__ = ["BATCH_LOCK", "BatchAlreadyRunning", "BatchResult", "run_batch"]

#: Alias of the process-wide mutation lock (one mutating batch at a time).
BATCH_LOCK = MUTATION_LOCK


@dataclass
class BatchResult:
    batch_id: int
    executed: int = 0
    failed: int = 0
    stale: int = 0
    kept: int = 0
    cancelled: bool = False
    errors: dict[int, str] = field(default_factory=dict)  # proposal id -> error


def _safe_rel(rel: str | None) -> Path | None:
    """A relative destination without drive, root, ``..`` or empty parts; else None."""
    if not rel or not rel.strip():
        return None
    p = PureWindowsPath(rel.replace("/", "\\"))
    if p.is_absolute() or p.drive or p.root:
        return None
    if any(part in ("..", "", ".") for part in p.parts) or not p.parts:
        return None
    return Path(*p.parts)


def _build_request(
    conn: Any, root: Path, ext_filter: Any, age_filter: Any, settings: Any, batch_id: int,
    prop: dict[str, Any], rec: FileRecord,
) -> ActionRequest | str:
    """An ``ActionRequest`` for one proposal, or an error string."""
    action = Action(prop["action"])
    if action is Action.MOVE:
        rel = _safe_rel(prop["dest_rel_path"])
        if rel is None:
            return "invalid or missing dest_rel_path"
        dst = root / rel
        op = JournalOp.MOVE
    else:  # quarantine
        qrel = _safe_rel(rec.rel_path)
        if qrel is None:
            return "invalid source rel_path"
        dst = root / settings.quarantine_dir / str(batch_id) / qrel
        op = JournalOp.QUARANTINE
    members = repo.bundle_member_paths(conn, rec.bundle_id) if rec.bundle_id is not None else ()
    return ActionRequest(
        op=op,
        src=Path(rec.abs_path),
        dst=dst,
        root=root,
        size=rec.size,
        expected_mtime_ns=rec.mtime_ns,
        bundle_members=tuple(members),
        ext_filter=ext_filter,
        age_filter=age_filter,
    )


def run_batch(
    conn: Any,
    scan_id: int,
    settings: Any,
    progress: Callable[[int, int], None] | None = None,
    cancel: threading.Event | None = None,
    probe: FsProbe | None = None,
) -> BatchResult:
    """Execute every ``approved`` proposal of ``scan_id`` as one batch.

    Raises ``BatchAlreadyRunning`` if another batch holds the lock. ``cancel`` is honoured
    between groups only, never in the middle of a file.
    """
    if not BATCH_LOCK.acquire(blocking=False):
        raise BatchAlreadyRunning("batch already running")
    try:
        return _run_locked(conn, scan_id, settings, progress, cancel, probe or RealFsProbe())
    finally:
        BATCH_LOCK.release()


def _run_locked(
    conn: Any,
    scan_id: int,
    settings: Any,
    progress: Callable[[int, int], None] | None,
    cancel: threading.Event | None,
    probe: FsProbe,
) -> BatchResult:
    scan = repo.get_scan(conn, scan_id)
    if scan is None:
        raise LookupError(f"scan {scan_id} not found")
    root = Path(scan["root_path"])
    ext_filter = repo.get_scan_ext_filter(conn, scan_id)  # never from the proposal
    age_filter = repo.get_scan_age_filter(conn, scan_id)  # never from the proposal
    all_props, _ = repo.list_proposals(conn, scan_id, page_size=2**31 - 1)
    approved = [p for p in all_props if p["user_status"] == UserStatus.APPROVED.value]

    batch_id = repo.create_batch(conn, scan_id, "execute")
    res = BatchResult(batch_id=batch_id)

    def mark(pid: int, status: UserStatus, error: str | None = None) -> None:
        repo.update_proposal(conn, pid, user_status=status.value)
        if status is UserStatus.EXECUTED:
            res.executed += 1
        elif status is UserStatus.STALE:
            res.stale += 1
            res.errors[pid] = error or ""
        else:
            res.failed += 1
            res.errors[pid] = error or ""

    # keep proposals never touch the filesystem
    groups: dict[str, list[dict[str, Any]]] = {}
    for p in approved:
        if p["action"] == Action.KEEP.value:
            repo.update_proposal(conn, p["id"], user_status=UserStatus.EXECUTED.value)
            res.kept += 1
            continue
        groups.setdefault(p["group_key"], []).append(p)

    # a bundle group runs only if EVERY moving member of it was approved
    expected: dict[str, int] = {}
    for p in all_props:
        if p["action"] != Action.KEEP.value:
            expected[p["group_key"]] = expected.get(p["group_key"], 0) + 1

    total = sum(len(g) for g in groups.values())
    done = 0
    if progress:
        progress(0, total)

    for key, props in groups.items():
        if cancel is not None and cancel.is_set():
            res.cancelled = True
            break
        try:
            _run_group(conn, batch_id, root, ext_filter, age_filter, settings, probe, props,
                       len(props) == expected.get(key, len(props)), mark)
        except Exception as e:  # noqa: BLE001 - one bad group must not stop the batch
            for p in props:
                if repo.get_proposal(conn, p["id"])["user_status"] == UserStatus.APPROVED.value:
                    mark(p["id"], UserStatus.FAILED, f"unexpected error: {e}")
        done += len(props)
        if progress:
            progress(done, total)

    if res.failed or res.stale:
        status = "failed" if not res.executed and not res.kept else "partial"
    elif res.cancelled:
        status = "partial"
    else:
        status = "completed"
    repo.update_batch(conn, batch_id, status=status, finished_at=repo.utcnow())
    return res


def _norm(p: str | Path) -> str:
    return os.path.normcase(os.path.normpath(str(p)))


def _bundle_group_violation(
    conn: Any, records: list[FileRecord], requests: list[ActionRequest]
) -> str:
    """Why this bundle group may not run (empty string if it is intact).

    The group must be one bundle, cover exactly the bundle's members, be all ``move``, and
    keep the bundle's relative layout under one shared destination folder.
    """
    ids = {r.bundle_id for r in records}
    if len(ids) != 1 or None in ids:
        return "group mixes bundle and non-bundle files or several bundles"
    bundle_id = next(iter(ids))
    assert bundle_id is not None
    src_keys = [_norm(q.src) for q in requests]
    member_keys = {_norm(p) for p in repo.bundle_member_paths(conn, bundle_id)}
    # Members the scan stored as not selected have no proposal by design; the guard blocks
    # such a bundle with BUNDLE_PARTIAL_SELECTION, so they are not a mismatch here.
    unselected = {
        _norm(m.abs_path) for m in repo.bundle_members(conn, bundle_id) if not m.selected
    }
    if (
        len(set(src_keys)) != len(src_keys)
        or not set(src_keys) <= member_keys
        or (member_keys - set(src_keys)) - unselected
    ):
        return "approved members do not match the bundle's full member set"
    if any(q.op is not JournalOp.MOVE for q in requests):
        return "a bundle member is not a plain move (bundles are never quarantined or split)"
    members = repo.bundle_members(conn, bundle_id)
    anchor_rel = (repo.get_bundle(conn, bundle_id) or {}).get("anchor_rel_path")
    anchor_rec = next((m for m in members if m.rel_path == anchor_rel), members[0])
    anchor_req = next(
        (q for q in requests if _norm(q.src) == _norm(anchor_rec.abs_path)), None
    )
    if anchor_req is None or anchor_req.dst is None:
        return "bundle anchor has no destination"
    anchor_dir = Path(anchor_rec.abs_path).parent
    try:
        anchor_parts = Path(os.path.relpath(anchor_req.src, anchor_dir)).parts
    except ValueError:
        return "bundle members do not share a folder"
    dst_parts = anchor_req.dst.parts
    if len(dst_parts) <= len(anchor_parts):
        return "bundle destination layout is invalid"
    dest_dir = Path(*dst_parts[: len(dst_parts) - len(anchor_parts)])
    for q in requests:
        try:
            rel = os.path.relpath(q.src, anchor_dir)
        except ValueError:
            return "bundle members do not share a folder"
        if rel.split(os.sep)[0] == ".." or q.dst is None:
            return "bundle members do not share a folder"
        if _norm(q.dst) != _norm(dest_dir / rel):
            return "bundle members are not going to one shared destination with the same layout"
    return ""


def _age_violation(conn: Any, age_filter: Any, records: list[FileRecord]) -> str:
    """Why the stored records fail the scan's age filter (empty string if they pass).

    Stored-record pre-check only; the mover's guard re-checks LIVE timestamps. Bundle members
    (including ``selected=0`` ones) are all checked, so a bundle is never partially moved.
    """
    for r in records:
        if not age_filter.matches(r.mtime_ns, r.btime_ns):
            return (
                "AGE_OUT_OF_RANGE: file record does not match this scan's age/date filter"
            )
    for bid in {r.bundle_id for r in records if r.bundle_id is not None}:
        for m in repo.bundle_members(conn, bid):
            if not age_filter.matches(m.mtime_ns, m.btime_ns):
                return (
                    "BUNDLE_PARTIAL_AGE: a bundle member does not match this scan's "
                    "age/date filter; a bundle is never split"
                )
    return ""


def _run_group(
    conn: Any,
    batch_id: int,
    root: Path,
    ext_filter: Any,
    age_filter: Any,
    settings: Any,
    probe: FsProbe,
    props: list[dict[str, Any]],
    complete: bool,
    mark: Callable[..., None],
) -> None:
    requests: list[ActionRequest] = []
    records: list[FileRecord] = []
    for p in props:
        rec = repo.get_file(conn, p["file_id"])
        if rec is None or not rec.selected:
            mark(p["id"], UserStatus.FAILED, "file record missing or not selected")
            err = "group member invalid"
            break
        built = _build_request(conn, root, ext_filter, age_filter, settings, batch_id, p, rec)
        if isinstance(built, str):
            mark(p["id"], UserStatus.FAILED, built)
            err = "group member invalid"
            break
        requests.append(built)
        records.append(rec)
    else:
        err = ""
    if err:
        for p in props:
            if repo.get_proposal(conn, p["id"])["user_status"] == UserStatus.APPROVED.value:
                mark(p["id"], UserStatus.FAILED, f"group aborted: {err}")
        return
    age_why = _age_violation(conn, age_filter, records)
    if age_why:
        for p in props:
            mark(p["id"], UserStatus.FAILED, age_why)
        return
    if any(r.bundle_id is not None for r in records):
        why = _bundle_group_violation(conn, records, requests)
        if why:
            for p in props:
                mark(p["id"], UserStatus.FAILED, f"BUNDLE_BREAK: {why}")
            return
    if not complete:
        for p in props:
            mark(p["id"], UserStatus.FAILED, "group aborted: not every bundle member is approved")
        return

    results = move_group(conn, batch_id, requests, probe, settings, [p["id"] for p in props])
    for p, r, req in zip(props, results, requests, strict=True):
        if r.ok:
            mark(p["id"], UserStatus.EXECUTED)
            if req.op is JournalOp.QUARANTINE:
                assert req.dst is not None
                repo.insert_quarantine(
                    conn, r.journal_id, str(req.src), str(req.dst), req.size,
                    (repo.get_journal(conn, r.journal_id) or {}).get("sha256"),
                )
        else:
            msg = r.error or "failed"
            if GuardCode.CHANGED_SINCE_SCAN.value in msg and not msg.startswith("group "):
                mark(p["id"], UserStatus.STALE, msg)
            else:
                mark(p["id"], UserStatus.FAILED, msg)
