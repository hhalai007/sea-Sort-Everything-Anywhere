"""Batch execution, history, undo and the attention list (plan section 4).

The API never takes a path: everything is addressed by DB id. Execution and undo are jobs on the
single worker thread, so two mutating jobs cannot overlap; a second request while a job is queued
or running is refused with 409 (the ops-level mutation lock is a second line of defence).
"""

from __future__ import annotations

import sqlite3
import threading
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException

from filesorter.api.deps import get_conn, get_db_path, get_jobs, get_settings
from filesorter.api.jobs import Job, JobRunner
from filesorter.api.schemas import BatchCreate, BatchCreated, JobRef
from filesorter.config import Settings
from filesorter.db import repo
from filesorter.db.connection import connect
from filesorter.models import GuardStatus, JournalState, UserStatus
from filesorter.ops import quarantine as quarantine_ops
from filesorter.ops.batch import run_batch
from filesorter.ops.mover import NEEDS_ATTENTION
from filesorter.ops.undo import undo_batch, undo_entry

router = APIRouter()

# Serialises "check busy + submit" so two simultaneous requests cannot both pass the check.
_SUBMIT_LOCK = threading.Lock()

_FILE_OPS = ("move", "quarantine")


def _submit_exclusive(jobs: JobRunner, kind: str, fn: Any) -> Job:
    with _SUBMIT_LOCK:
        if jobs.busy():
            raise HTTPException(status_code=409, detail="another job is already running or queued")
        return jobs.submit(kind, fn)


def _sync_manifests(conn: sqlite3.Connection, settings: Settings) -> list[str]:
    """run_batch / undo do not write quarantine manifests; do it here. Failures are reported."""
    try:
        quarantine_ops.sync_manifests(conn, settings)
    except Exception as e:  # noqa: BLE001 - the file operations already happened; report it
        return [f"quarantine manifest sync failed: {type(e).__name__}: {e}"]
    return []


# ---------------------------------------------------------------- execute


@router.post("/api/batches", response_model=BatchCreated, status_code=202)
def execute_batch(
    body: BatchCreate,
    conn: Annotated[sqlite3.Connection, Depends(get_conn)],
    jobs: Annotated[JobRunner, Depends(get_jobs)],
    settings: Annotated[Settings, Depends(get_settings)],
    db_path: Annotated[Any, Depends(get_db_path)],
) -> BatchCreated:
    scan = repo.get_scan(conn, body.scan_id)
    if scan is None:
        raise HTTPException(status_code=404, detail="scan not found")
    if scan["status"] == "running":
        raise HTTPException(status_code=409, detail="scan is still running")
    approved = repo.proposals_for_scan_status(conn, body.scan_id, UserStatus.APPROVED.value)
    if not approved:
        raise HTTPException(status_code=409, detail="no approved proposals to execute")
    blocked = [p["id"] for p in approved if p["guard_status"] == GuardStatus.BLOCKED.value]
    if blocked:
        # A blocked proposal must never run (the guard re-checks too, this is the first gate).
        raise HTTPException(
            status_code=409,
            detail={
                "message": "blocked proposals cannot be executed; reject or edit them first",
                "blocked_proposal_ids": blocked[:200],
            },
        )
    scan_id = body.scan_id

    def work(job: Job) -> dict[str, Any]:
        c = connect(db_path)
        try:
            res = run_batch(c, scan_id, settings, progress=job.progress, cancel=job.cancel_event)
            warnings = _sync_manifests(c, settings)
            return {
                "batch_id": res.batch_id,
                "executed": res.executed,
                "failed": res.failed,
                "stale": res.stale,
                "kept": res.kept,
                "cancelled": res.cancelled,
                "errors": {str(k): v for k, v in res.errors.items()},
                "warnings": warnings,
            }
        finally:
            c.close()

    job = _submit_exclusive(jobs, "execute", work)
    return BatchCreated(batch_id=None, job_id=job.id)


# ---------------------------------------------------------------- history


def _row_view(row: dict[str, Any], proposals: dict[int, str]) -> dict[str, Any]:
    out = dict(row)
    undone = row["state"] == JournalState.UNDONE.value
    out["undone"] = undone
    pid = row.get("proposal_id")
    out["proposal_status"] = proposals.get(pid) if pid is not None else None
    # Proposals stay `executed` after an undo; the journal is the source of truth.
    out["effective_status"] = (
        "undone" if undone else (out["proposal_status"] or row["state"])
    )
    out["undoable"] = (
        row["op"] in _FILE_OPS
        and row["state"] == JournalState.COMMITTED.value
        and bool(row["reversible"])
        and not (row.get("error") or "").startswith(NEEDS_ATTENTION)
    )
    return out


def _proposal_statuses(conn: sqlite3.Connection, ids: set[int]) -> dict[int, str]:
    out: dict[int, str] = {}
    for pid in ids:
        p = repo.get_proposal(conn, pid)
        if p is not None:
            out[pid] = p["user_status"]
    return out


def _batch_summary(conn: sqlite3.Connection, batch: dict[str, Any]) -> dict[str, Any]:
    rows = repo.list_journal(conn, batch["id"])
    counts: dict[str, int] = {}
    undoable = 0
    for r in rows:
        counts[r["state"]] = counts.get(r["state"], 0) + 1
        if (
            r["op"] in _FILE_OPS
            and r["state"] == JournalState.COMMITTED.value
            and r["reversible"]
            and not (r["error"] or "").startswith(NEEDS_ATTENTION)
        ):
            undoable += 1
    return {**batch, "journal_count": len(rows), "state_counts": counts, "undoable_count": undoable}


@router.get("/api/batches")
def list_batches(conn: Annotated[sqlite3.Connection, Depends(get_conn)]) -> list[dict[str, Any]]:
    return [_batch_summary(conn, b) for b in repo.list_batches(conn)]


@router.get("/api/batches/{batch_id}")
def get_batch(
    batch_id: int, conn: Annotated[sqlite3.Connection, Depends(get_conn)]
) -> dict[str, Any]:
    batch = repo.get_batch(conn, batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="batch not found")
    rows = repo.list_journal(conn, batch_id)
    statuses = _proposal_statuses(conn, {r["proposal_id"] for r in rows if r["proposal_id"]})
    return {**_batch_summary(conn, batch), "journal": [_row_view(r, statuses) for r in rows]}


# ---------------------------------------------------------------- undo


def _undo_result(res: Any, warnings: list[str]) -> dict[str, Any]:
    return {
        "batch_id": res.batch_id,
        "undone": res.undone,
        "failed": res.failed,
        "skipped": res.skipped,
        "dirs_removed": res.dirs_removed,
        # Reported faithfully: undo of a bundle is not all-or-nothing (known gap).
        "errors": {str(k): v for k, v in res.errors.items()},
        "warnings": warnings,
    }


@router.post("/api/batches/{batch_id}/undo", response_model=JobRef, status_code=202)
def undo_batch_route(
    batch_id: int,
    conn: Annotated[sqlite3.Connection, Depends(get_conn)],
    jobs: Annotated[JobRunner, Depends(get_jobs)],
    settings: Annotated[Settings, Depends(get_settings)],
    db_path: Annotated[Any, Depends(get_db_path)],
) -> JobRef:
    batch = repo.get_batch(conn, batch_id)
    if batch is None:
        raise HTTPException(status_code=404, detail="batch not found")
    if batch["kind"] != "execute":
        raise HTTPException(status_code=409, detail=f"a {batch['kind']} batch cannot be undone")
    if not repo.committed_rows_for_batch(conn, batch_id):
        raise HTTPException(status_code=409, detail="nothing to undo in this batch")

    def work(job: Job) -> dict[str, Any]:
        c = connect(db_path)
        try:
            res = undo_batch(c, batch_id, settings)
            return _undo_result(res, _sync_manifests(c, settings))
        finally:
            c.close()

    return JobRef(job_id=_submit_exclusive(jobs, "undo", work).id)


@router.post("/api/journal/{journal_id}/undo", response_model=JobRef, status_code=202)
def undo_entry_route(
    journal_id: int,
    conn: Annotated[sqlite3.Connection, Depends(get_conn)],
    jobs: Annotated[JobRunner, Depends(get_jobs)],
    settings: Annotated[Settings, Depends(get_settings)],
    db_path: Annotated[Any, Depends(get_db_path)],
) -> JobRef:
    row = repo.get_journal(conn, journal_id)
    if row is None:
        raise HTTPException(status_code=404, detail="journal entry not found")
    if row["state"] != JournalState.COMMITTED.value or not row["reversible"]:
        raise HTTPException(
            status_code=409,
            detail=f"journal entry is {row['state']} and cannot be undone",
        )

    def work(job: Job) -> dict[str, Any]:
        c = connect(db_path)
        try:
            res = undo_entry(c, journal_id, settings)
            return _undo_result(res, _sync_manifests(c, settings))
        finally:
            c.close()

    return JobRef(job_id=_submit_exclusive(jobs, "undo", work).id)


# ---------------------------------------------------------------- attention


@router.get("/api/attention")
def attention(conn: Annotated[sqlite3.Connection, Depends(get_conn)]) -> list[dict[str, Any]]:
    """Journal rows a person must resolve (error starts with ``needs_attention``)."""
    rows = [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM journal WHERE error LIKE ? ORDER BY id",
            (f"{NEEDS_ATTENTION}%",),
        )
    ]
    return rows
