"""Scan routes: pre-scan (extension census), scan, list/detail, cancel, plan (classify + propose).

Nothing here changes the filesystem. The only user-supplied path is the scan root, which is
validated by ``guard.roots`` before any job is queued. Providers are resolved through
``registry.get_provider`` with ``allow_remote=settings.allow_remote_ai`` (the remote gate).
"""

from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request

from filesorter import agefilter
from filesorter.api.deps import get_conn, get_jobs, get_settings
from filesorter.api.jobs import FAILED, Job, JobRunner
from filesorter.api.schemas import (
    AgeFilterIn,
    JobRef,
    PlanRequest,
    PrescanRequest,
    ScanCreate,
    ScanCreated,
    ScanOptions,
    ns_to_iso,
)
from filesorter.classifier import registry
from filesorter.config import Settings, app_home
from filesorter.db import repo
from filesorter.db.connection import connect
from filesorter.errors import ConfigError, ProviderUnavailable, RootRefused
from filesorter.fsutil.probe import RealFsProbe
from filesorter.guard.roots import validate_scan_root
from filesorter.models import AgeFilter, AgeFilterMode
from filesorter.planner.proposals import build_proposals
from filesorter.scanner.prescan import PROTECTED_LIST_CAP, prescan
from filesorter.scanner.scanner import WalkOptions, options_from_settings, run_scan

router = APIRouter()

Conn = Annotated[sqlite3.Connection, Depends(get_conn)]
Jobs = Annotated[JobRunner, Depends(get_jobs)]
Cfg = Annotated[Settings, Depends(get_settings)]

_START_WAIT_S = 15.0


# ----------------------------------------------------------------------------- helpers


def _walk_options(settings: Settings, opts: ScanOptions) -> WalkOptions:
    return options_from_settings(
        settings,
        include_hidden=opts.include_hidden,
        max_depth=opts.max_depth,
        exclude_globs=tuple(opts.exclude_globs),
    )


def _validated_root(raw: str, settings: Settings) -> Path:
    try:
        return validate_scan_root(raw, app_home(), settings)
    except RootRefused as exc:
        reasons = getattr(exc, "reasons", None) or [str(exc)]
        raise HTTPException(status_code=422, detail="; ".join(reasons)) from exc


def _age_filter_dict(
    mode: str, time_field: str, lo_ns: int | None, hi_ns: int | None,
    reference_ns: int | None, spec_json: str | None, tz_hint: str | None = None,
) -> dict[str, Any]:
    """Resolved age filter as sent to the browser: ISO strings plus decimal strings for the
    epoch-ns values (they exceed 2^53), never raw ns numbers."""
    try:
        spec = json.loads(spec_json or "{}")
    except ValueError:
        spec = {}
    if not isinstance(spec, dict):
        spec = {}
    out: dict[str, Any] = {
        "mode": mode,
        "time_field": time_field,
        "lo": ns_to_iso(lo_ns),
        "hi": ns_to_iso(hi_ns),
        "reference": ns_to_iso(reference_ns),
        "lo_ns": None if lo_ns is None else str(lo_ns),
        "hi_ns": None if hi_ns is None else str(hi_ns),
        "reference_ns": None if reference_ns is None else str(reference_ns),
        "spec": spec,
        "summary": agefilter.describe(mode, time_field, lo_ns, hi_ns, spec_json or "{}"),
    }
    if tz_hint:
        out["tz_hint"] = tz_hint
    return out


def _age_filter_from_model(
    flt: AgeFilter, spec_json: str, client_offset_min: int | None = None
) -> dict[str, Any]:
    hint = None
    if flt.mode is AgeFilterMode.ON and client_offset_min is not None:
        try:
            server_off = json.loads(spec_json).get("utc_offset_min")
        except (ValueError, AttributeError):
            server_off = None
        if isinstance(server_off, int) and server_off != client_offset_min:
            hint = (
                f"Your browser is at UTC{client_offset_min / 60:+g} but File Sorter's computer "
                f"is at UTC{server_off / 60:+g}. Calendar dates are read in the time zone of the "
                "computer running File Sorter."
            )
    return _age_filter_dict(
        flt.mode.value, flt.time_field.value, flt.lo_ns, flt.hi_ns, flt.reference_ns,
        spec_json, hint,
    )


def _resolve_age(body_filter: AgeFilterIn, reference_ns: int) -> tuple[AgeFilter, str]:
    try:
        return body_filter.to_model(reference_ns)
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc


def _scan_dict(row: dict[str, Any], partial: int, proposals: int | None = None) -> dict[str, Any]:
    exts = sorted(_json_list(row.get("include_extensions_json")))
    out: dict[str, Any] = {
        "id": row["id"],
        "root_path": row["root_path"],
        "status": row["status"],
        "started_at": row.get("started_at"),
        "finished_at": row.get("finished_at"),
        "file_count": row.get("file_count") or 0,
        "skipped_count": row.get("skipped_count") or 0,
        "error_count": row.get("error_count") or 0,
        "filtered_count": row.get("filtered_count") or 0,
        "partial_bundle_count": partial,
        "ext_filter": {"mode": row["ext_filter_mode"], "extensions": exts},
        "age_filtered_count": row.get("age_filtered_count") or 0,
        "age_filter": _age_filter_dict(
            row.get("age_filter_mode") or "off",
            row.get("age_time_field") or "modified",
            row.get("age_lo_ns"), row.get("age_hi_ns"), row.get("age_reference_ns"),
            row.get("age_spec_json"),
        ),
    }
    if proposals is not None:
        out["proposal_count"] = proposals
    return out


def _json_list(text: str | None) -> list[str]:
    try:
        v = json.loads(text or "[]")
    except ValueError:
        return []
    return [str(x) for x in v] if isinstance(v, list) else []


def _partial_counts(conn: sqlite3.Connection) -> dict[int, int]:
    rows = conn.execute(
        "SELECT scan_id, COUNT(*) AS n FROM bundles WHERE partial_selection = 1 GROUP BY scan_id"
    ).fetchall()
    return {r["scan_id"]: r["n"] for r in rows}


# ----------------------------------------------------------------------------- pre-scan


@router.post("/api/scans/prescan", response_model=JobRef)
def start_prescan(body: PrescanRequest, jobs: Jobs, settings: Cfg) -> JobRef:
    """Read-only extension census as a job. Writes nothing."""
    root = _validated_root(body.root, settings)
    opts = _walk_options(settings, body.options)
    max_files = settings.prescan_max_files
    reference_ns = time.time_ns()
    # Validated (422 on nonsense) and echoed resolved; the census itself is never restricted.
    age_flt, age_json = _resolve_age(body.age_filter, reference_ns)
    age_echo = _age_filter_from_model(age_flt, age_json, body.age_filter.client_utc_offset_min)

    def run(job: Job) -> dict[str, Any]:
        res = prescan(
            root, opts, max_files, progress_cb=lambda n: job.progress(n),
            cancel_event=job.cancel_event, now_ns=reference_ns,
        )
        return {
            "extensions": [{"ext": e, "count": c, "bytes": b} for e, c, b in res.extensions],
            "total_files": res.total_files,
            "protected_skipped": res.protected_skipped,
            "protected_items": [
                {"rel_path": p, "reason": r} for p, r in res.protected_items
            ],
            "protected_total": res.protected_total,
            "root_protected": (
                {"reason": res.root_protected_reason} if res.root_protected_reason else None
            ),
            "truncated": res.truncated,
            "age_histogram": {
                "reference": ns_to_iso(res.age_reference_ns),
                "buckets": list(agefilter.BUCKETS),
                "created_supported": res.created_supported,
                "by_ext": [
                    {"ext": x, "modified": list(m), "created": list(c)}
                    for x, m, c in res.age_by_ext
                ],
            },
            "age_filter": age_echo,
        }

    job = jobs.submit("prescan", run)
    return JobRef(job_id=job.id)


# ----------------------------------------------------------------------------- scan


@router.post("/api/scans", response_model=ScanCreated)
def start_scan(
    body: ScanCreate, request: Request, conn: Conn, jobs: Jobs, settings: Cfg
) -> ScanCreated:
    root = _validated_root(body.root, settings)
    ext_filter = body.ext_filter.to_model()
    # Resolved ONCE here against a fixed "now"; the stored bounds never change afterwards.
    age_reference_ns = time.time_ns()
    age_filter, age_spec_json = _resolve_age(body.age_filter, age_reference_ns)
    if jobs.busy():
        raise HTTPException(status_code=409, detail="another job is running; try again shortly")
    opts = _walk_options(settings, body.options)
    db_path = request.app.state.db_path
    max_before = conn.execute("SELECT COALESCE(MAX(id), 0) AS m FROM scans").fetchone()["m"]

    def run(job: Job) -> dict[str, Any]:
        c = connect(db_path)
        try:
            scan_id = run_scan(
                c, root, settings, ext_filter,
                progress_cb=lambda p: job.progress(p.entries_seen),
                cancel_event=job.cancel_event, options=opts,
                age_filter=age_filter, age_spec_json=age_spec_json,
            )
            row = repo.get_scan(c, scan_id) or {}
            return {"scan_id": scan_id, "status": row.get("status"),
                    "file_count": row.get("file_count", 0)}
        finally:
            c.close()

    job = jobs.submit("scan", run)

    # The scan row is created by run_scan on the worker thread; wait for it to appear.
    deadline = time.monotonic() + _START_WAIT_S
    scan_id: int | None = None
    while time.monotonic() < deadline:
        row = conn.execute(
            "SELECT id FROM scans WHERE id > ? ORDER BY id LIMIT 1", (max_before,)
        ).fetchone()
        if row is not None:
            scan_id = int(row["id"])
            break
        if job.status == FAILED:
            raise HTTPException(status_code=422, detail=job.error or "scan could not start")
        time.sleep(0.01)
    if scan_id is None:
        jobs.cancel(job.id)
        raise HTTPException(status_code=409, detail="scan did not start in time")
    if not hasattr(request.app.state, "scan_jobs"):
        request.app.state.scan_jobs = {}
    request.app.state.scan_jobs[scan_id] = job.id
    return ScanCreated(
        scan_id=scan_id, job_id=job.id,
        age_filter=_age_filter_from_model(
            age_filter, age_spec_json, body.age_filter.client_utc_offset_min
        ),
    )


@router.get("/api/scans")
def list_scans(conn: Conn) -> list[dict[str, Any]]:
    partial = _partial_counts(conn)
    return [_scan_dict(r, partial.get(r["id"], 0)) for r in repo.list_scans(conn)]


@router.get("/api/scans/{scan_id}")
def get_scan(scan_id: int, conn: Conn) -> dict[str, Any]:
    row = repo.get_scan(conn, scan_id)
    if row is None:
        raise HTTPException(status_code=404, detail="scan not found")
    partial = _partial_counts(conn).get(scan_id, 0)
    n_prop = conn.execute(
        "SELECT COUNT(*) AS n FROM proposals WHERE scan_id = ?", (scan_id,)
    ).fetchone()["n"]
    out = _scan_dict(row, partial, n_prop)
    items, total = repo.list_protected(conn, scan_id, PROTECTED_LIST_CAP)
    out["protected_total"] = total
    out["protected_items"] = items
    root_row = conn.execute(
        "SELECT protect_reason FROM files WHERE scan_id = ? AND rel_path = '.' AND protected = 1",
        (scan_id,),
    ).fetchone()
    out["root_protected_reason"] = (root_row["protect_reason"] or "") if root_row else None
    return out


@router.post("/api/scans/{scan_id}/cancel")
def cancel_scan(scan_id: int, request: Request, conn: Conn, jobs: Jobs) -> dict[str, Any]:
    if repo.get_scan(conn, scan_id) is None:
        raise HTTPException(status_code=404, detail="scan not found")
    job_id = getattr(request.app.state, "scan_jobs", {}).get(scan_id)
    job = jobs.get(job_id) if job_id else None
    if job is None or job.status not in ("queued", "running"):
        raise HTTPException(status_code=409, detail="scan is not running")
    jobs.cancel(job.id)
    return {"scan_id": scan_id, "job_id": job.id, "cancel_requested": True}


# ----------------------------------------------------------------------------- plan


@router.post("/api/scans/{scan_id}/plan", response_model=JobRef)
def plan_scan(
    scan_id: int, body: PlanRequest, request: Request, conn: Conn, jobs: Jobs, settings: Cfg
) -> JobRef:
    scan = repo.get_scan(conn, scan_id)
    if scan is None:
        raise HTTPException(status_code=404, detail="scan not found")
    if scan["status"] != "completed":
        raise HTTPException(status_code=409, detail=f"scan is {scan['status']}, not completed")

    name = body.provider or settings.provider
    cfg = settings
    if name == "claude_cli":
        update: dict[str, Any] = {}
        if body.model is not None:
            update["claude_model"] = body.model
        if body.effort is not None:
            update["claude_effort"] = body.effort
        if update:
            cfg = settings.model_copy(update=update)  # already validated by PlanRequest
    try:
        provider = registry.get_provider(name, cfg, allow_remote=settings.allow_remote_ai)
    except ConfigError as exc:
        if "REMOTE_AI_NOT_ENABLED" in str(exc):
            raise HTTPException(status_code=409, detail={
                "code": "REMOTE_AI_NOT_ENABLED",
                "message": "REMOTE_AI_NOT_ENABLED: enable remote AI in Settings first",
            }) from exc
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    except ProviderUnavailable as exc:
        raise HTTPException(status_code=409, detail={
            "code": "PROVIDER_UNAVAILABLE", "message": str(exc)}) from exc

    db_path = request.app.state.db_path

    def run(job: Job) -> dict[str, Any]:
        c = connect(db_path)
        try:
            res = build_proposals(
                c, scan_id, cfg, provider, RealFsProbe(),
                progress_cb=lambda done, total: job.progress(done, total),
            )
        finally:
            c.close()
        out = res.to_dict()
        out["proposal_count"] = res.proposals_created
        return out

    job = jobs.submit("plan", run)
    return JobRef(job_id=job.id)
