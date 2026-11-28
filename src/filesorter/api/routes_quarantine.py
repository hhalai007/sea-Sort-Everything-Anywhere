"""Quarantine routes: list, restore (job), purge (job, exact typed confirmation).

The API only ever refers to quarantine ids; no raw path is accepted. Restore and purge run as
jobs on the single worker. The purge confirmation phrase is validated *before* a job is queued, so
a wrong phrase changes nothing and answers 400.
"""

from __future__ import annotations

from pathlib import Path
from typing import Annotated, Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from filesorter.api.deps import get_conn, get_jobs
from filesorter.api.jobs import Job, JobRunner
from filesorter.api.schemas import (
    JobRef,
    QuarantinePurgeRequest,
    QuarantineRestoreRequest,
)
from filesorter.db import repo
from filesorter.db.connection import connect
from filesorter.ops import quarantine as q
from filesorter.ops.mover import MUTATION_LOCK

router = APIRouter()


def _item(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "id": row["id"],
        "journal_id": row["journal_id"],
        "original_path": row["original_path"],  # display only
        "quarantine_path": row["quarantine_path"],  # display only
        "name": Path(row["original_path"]).name,
        "size": row["size"],
        "sha256": row["sha256"],
        "quarantined_at": row["quarantined_at"],
        "restored_at": row.get("restored_at"),
        "purged_at": row.get("purged_at"),
        "state": q._state_of(row),
    }


@router.get("/api/quarantine")
def list_quarantine(
    conn: Annotated[Any, Depends(get_conn)],
    state: Annotated[Literal["active", "restored", "purged"] | None, Query()] = None,
) -> list[dict[str, Any]]:
    return [_item(r) for r in repo.list_quarantine(conn, state)]


def _summarize(results: list[q.QuarantineOpResult]) -> dict[str, Any]:
    return {
        "results": [
            {"id": r.quarantine_id, "ok": r.ok, "error": r.error, "journal_id": r.journal_id}
            for r in results
        ],
        "ok_count": sum(1 for r in results if r.ok),
        "failed_count": sum(1 for r in results if not r.ok),
    }


def _refuse_if_busy() -> None:
    if MUTATION_LOCK.locked():
        raise HTTPException(status_code=409, detail="another mutating operation is running")


@router.post("/api/quarantine/restore", response_model=JobRef)
def restore(
    body: QuarantineRestoreRequest,
    request: Request,
    jobs: Annotated[JobRunner, Depends(get_jobs)],
) -> JobRef:
    _refuse_if_busy()
    ids = list(dict.fromkeys(body.ids))
    db_path = request.app.state.db_path
    settings = request.app.state.settings

    def run(job: Job) -> dict[str, Any]:
        conn = connect(db_path)
        try:
            job.progress(0, len(ids))
            results = q.restore(conn, ids, settings)
            job.progress(len(ids), len(ids))
            return _summarize(results)
        except q.BatchAlreadyRunning as e:
            raise RuntimeError(str(e)) from e
        finally:
            conn.close()

    return JobRef(job_id=jobs.submit("quarantine_restore", run).id)


@router.post("/api/quarantine/purge", response_model=JobRef)
def purge(
    body: QuarantinePurgeRequest,
    request: Request,
    jobs: Annotated[JobRunner, Depends(get_jobs)],
) -> JobRef:
    # Validate the phrase and duplicate ids synchronously: nothing is queued on a mismatch.
    if len(set(body.ids)) != len(body.ids):
        raise HTTPException(status_code=400, detail="duplicate quarantine ids")
    if body.confirm != q.purge_phrase(len(body.ids)):
        raise HTTPException(
            status_code=400,
            detail=f"confirmation phrase must be exactly {q.purge_phrase(len(body.ids))!r}",
        )
    _refuse_if_busy()
    ids = list(body.ids)
    confirm = body.confirm
    db_path = request.app.state.db_path
    settings = request.app.state.settings

    def run(job: Job) -> dict[str, Any]:
        conn = connect(db_path)
        try:
            job.progress(0, len(ids))
            results = q.purge(conn, ids, confirm, settings)  # re-checks the phrase itself
            job.progress(len(ids), len(ids))
            return _summarize(results)
        except q.BatchAlreadyRunning as e:
            raise RuntimeError(str(e)) from e
        finally:
            conn.close()

    return JobRef(job_id=jobs.submit("quarantine_purge", run).id)
