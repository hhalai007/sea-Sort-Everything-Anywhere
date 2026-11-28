"""Proposal routes: paged list, edit/decide (guard preview re-run), bulk decide, summary.

Nothing here touches the filesystem except read-only guard probes. The API never accepts an
absolute path: ``dest_rel_path`` is validated by the schema (relative, no drive, no ``..``) and
the guard preview re-checks it (root containment, extension, reserved names, ...).
"""

from __future__ import annotations

import sqlite3
from pathlib import Path
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Query

from filesorter.api.deps import get_conn, get_settings
from filesorter.api.schemas import BulkResult, Page, ProposalBulk, ProposalPatch, ns_to_iso
from filesorter.config import Settings
from filesorter.db import repo
from filesorter.db.connection import transaction
from filesorter.fsutil.probe import RealFsProbe
from filesorter.guard.guard import evaluate
from filesorter.models import Action, ActionRequest, GuardStatus, JournalOp
from filesorter.planner.destinations import (
    DestinationAllocator,
    category_dir_parts,
    rel_key,
    rel_str,
)
from filesorter.planner.proposals import PREVIEW_QUARANTINE_BATCH

router = APIRouter()

Conn = Annotated[sqlite3.Connection, Depends(get_conn)]
Cfg = Annotated[Settings, Depends(get_settings)]

_EDITABLE = ("pending", "approved", "rejected")
_MAX_PAGE_SIZE = 500
BUNDLE_EDIT_MESSAGE = (
    "bundle members move together; the action, destination and category of a single bundle "
    "member cannot be edited. Approve or reject the whole bundle instead"
)


def _public(p: dict[str, Any]) -> dict[str, Any]:
    skip = {"guard_findings_json", "file_mtime_ns", "file_btime_ns"}  # raw ns never leave the API
    d = {k: v for k, v in p.items() if k not in skip}
    if "file_mtime_ns" in p:  # list rows carry the file timestamps; single-row reads do not
        d["file_modified"] = ns_to_iso(p.get("file_mtime_ns"))
        d["file_created"] = ns_to_iso(p.get("file_btime_ns"))
    d["is_fallback"] = "(fallback:" in str(p.get("source", ""))
    return d


def _dest_parts(rel: str) -> tuple[str, ...]:
    return tuple(p for p in rel.replace("\\", "/").split("/") if p)


def _preview(
    conn: sqlite3.Connection, prop: dict[str, Any], settings: Settings
) -> tuple[str, list[dict[str, str]]]:
    """Guard preview for a proposal with its current action and destination."""
    action = Action(prop["action"])
    if action is Action.KEEP:
        return GuardStatus.OK.value, []
    scan = repo.get_scan(conn, prop["scan_id"])
    rec = repo.get_file(conn, prop["file_id"])
    if scan is None or rec is None:
        raise HTTPException(status_code=409, detail="scan or file no longer exists")
    root = Path(scan["root_path"])
    if action is Action.MOVE:
        parts = _dest_parts(prop["dest_rel_path"] or "")
        if not parts:
            raise HTTPException(status_code=409, detail="a move needs a destination")
        dst = root.joinpath(*parts)  # raw: trailing dots/spaces must reach the guard
        op = JournalOp.MOVE
    else:
        dst = root / settings.quarantine_dir / PREVIEW_QUARANTINE_BATCH / rec.rel_path
        op = JournalOp.QUARANTINE
    members = repo.bundle_member_paths(conn, rec.bundle_id) if rec.bundle_id is not None else ()
    req = ActionRequest(
        op=op, src=Path(rec.abs_path), dst=dst, root=root, size=rec.size,
        expected_mtime_ns=rec.mtime_ns, bundle_members=tuple(members),
        ext_filter=repo.get_scan_ext_filter(conn, prop["scan_id"]),  # from the scan row
        age_filter=repo.get_scan_age_filter(conn, prop["scan_id"]),  # from the scan row
    )
    verdict = evaluate(req, RealFsProbe(), settings)
    findings = [
        {"code": f.code.value, "severity": f.severity, "message": f.message}
        for f in verdict.findings
    ]
    return verdict.status.value, findings


def _dest_taken_by_other(conn: sqlite3.Connection, prop: dict[str, Any], rel: str) -> int | None:
    key = rel_key(_dest_parts(rel))
    rows = conn.execute(
        "SELECT id, dest_rel_path FROM proposals WHERE scan_id = ? AND id != ? AND action = 'move'"
        " AND dest_rel_path IS NOT NULL AND user_status NOT IN ('rejected', 'stale', 'failed')",
        (prop["scan_id"], prop["id"]),
    ).fetchall()
    for r in rows:
        if rel_key(_dest_parts(r["dest_rel_path"])) == key:
            return int(r["id"])
    return None


def _default_dest(
    conn: sqlite3.Connection, prop: dict[str, Any], settings: Settings
) -> str:
    rec = repo.get_file(conn, prop["file_id"])
    scan = repo.get_scan(conn, prop["scan_id"])
    if rec is None or scan is None:
        raise HTTPException(status_code=409, detail="scan or file no longer exists")
    taken = [
        r["dest_rel_path"]
        for r in conn.execute(
            "SELECT dest_rel_path FROM proposals WHERE scan_id = ? AND id != ?"
            " AND dest_rel_path IS NOT NULL AND user_status NOT IN ('rejected', 'stale', 'failed')",
            (prop["scan_id"], prop["id"]),
        )
    ]
    alloc = DestinationAllocator(Path(scan["root_path"]), RealFsProbe(), taken)
    dir_parts = category_dir_parts(settings, prop["category"], rec.ext)
    return rel_str(alloc.allocate_file(dir_parts, rec.name, current_rel=rec.rel_path))


# ----------------------------------------------------------------------------- list


@router.get("/api/proposals", response_model=Page)
def list_proposals(
    conn: Conn,
    scan_id: int,
    user_status: str | None = None,
    guard_status: str | None = None,
    action: str | None = None,
    category: str | None = None,
    q: Annotated[str | None, Query(max_length=200)] = None,
    page: Annotated[int, Query(ge=1)] = 1,
    page_size: Annotated[int, Query(ge=1, le=_MAX_PAGE_SIZE)] = 50,
) -> Page:
    if repo.get_scan(conn, scan_id) is None:
        raise HTTPException(status_code=404, detail="scan not found")
    items, total = repo.list_proposals(
        conn, scan_id, user_status=user_status, guard_status=guard_status, action=action,
        category=category, q=q, page=page, page_size=page_size,
    )
    return Page(items=[_public(p) for p in items], total=total, page=page, page_size=page_size)


@router.get("/api/proposals/summary")
def summary(conn: Conn, scan_id: int) -> dict[str, Any]:
    """Counts per user status, guard status and action (for the Execute confirmation)."""
    if repo.get_scan(conn, scan_id) is None:
        raise HTTPException(status_code=404, detail="scan not found")
    out: dict[str, Any] = {"scan_id": scan_id}
    for col in ("user_status", "guard_status", "action"):
        rows = conn.execute(
            f"SELECT {col} AS k, COUNT(*) AS n FROM proposals WHERE scan_id = ? GROUP BY {col}",  # noqa: S608
            (scan_id,),
        ).fetchall()
        out[col] = {r["k"]: r["n"] for r in rows}
    out["approved_by_action"] = {
        r["action"]: r["n"]
        for r in conn.execute(
            "SELECT action, COUNT(*) AS n FROM proposals WHERE scan_id = ?"
            " AND user_status = 'approved' GROUP BY action",
            (scan_id,),
        )
    }
    return out


# ----------------------------------------------------------------------------- edit / decide


@router.patch("/api/proposals/{proposal_id}")
def patch_proposal(
    proposal_id: int, body: ProposalPatch, conn: Conn, settings: Cfg
) -> dict[str, Any]:
    prop = repo.get_proposal(conn, proposal_id)
    if prop is None:
        raise HTTPException(status_code=404, detail="proposal not found")
    if prop["user_status"] not in _EDITABLE:
        raise HTTPException(
            status_code=409, detail=f"proposal is {prop['user_status']} and can no longer change"
        )

    fields = body.model_fields_set
    if str(prop["group_key"]).startswith("bundle:") and fields & {
        "action", "dest_rel_path", "category"
    }:
        # Bundles are edited as a unit only; editing one member would split the bundle.
        raise HTTPException(status_code=409, detail=BUNDLE_EDIT_MESSAGE)
    edited =bool(fields & {"category", "dest_rel_path", "action"})
    new = dict(prop)
    if body.action is not None:
        new["action"] = body.action
    if body.category is not None:
        new["category"] = body.category.strip()
        if not new["category"]:
            raise HTTPException(status_code=422, detail="category must not be empty")

    if new["action"] != "move":
        new["dest_rel_path"] = None
        if body.dest_rel_path is not None:
            raise HTTPException(status_code=422, detail="dest_rel_path only applies to a move")
    elif body.dest_rel_path is not None:
        new["dest_rel_path"] = rel_str(_dest_parts(body.dest_rel_path))
    elif (new["dest_rel_path"] is None
          or (body.category is not None and body.category != prop["category"])
          or prop["action"] != "move"):
        new["dest_rel_path"] = _default_dest(conn, new, settings)

    if new["action"] == "move":
        other = _dest_taken_by_other(conn, new, new["dest_rel_path"])
        if other is not None:
            raise HTTPException(
                status_code=409, detail=f"destination already used by proposal {other}"
            )

    status, findings = _preview(conn, new, settings) if edited else (
        prop["guard_status"], prop["guard_findings"]
    )

    user_status = body.user_status
    if user_status is None and edited:
        user_status = "pending"  # an edit invalidates any earlier decision
    if user_status == "approved" and status == GuardStatus.BLOCKED.value:
        raise HTTPException(status_code=409, detail={
            "code": "BLOCKED",
            "message": "blocked proposals cannot be approved",
            "findings": findings,
        })

    upd: dict[str, Any] = {}
    if edited:
        upd.update(
            action=new["action"], category=new["category"], dest_rel_path=new["dest_rel_path"],
            guard_status=status, guard_findings=findings,
        )
    if user_status is not None:
        upd["user_status"] = user_status
        upd["decided_at"] = None if user_status == "pending" else repo.utcnow()
    if upd:
        repo.update_proposal(conn, proposal_id, **upd)
    return _public(repo.get_proposal(conn, proposal_id) or {})


# ----------------------------------------------------------------------------- bulk


@router.post("/api/proposals/bulk", response_model=BulkResult)
def bulk(body: ProposalBulk, conn: Conn) -> BulkResult:
    if body.ids is not None:
        ids = list(dict.fromkeys(body.ids))
    else:
        f = body.filter
        assert f is not None
        if repo.get_scan(conn, f.scan_id) is None:
            raise HTTPException(status_code=404, detail="scan not found")
        ids = []
        page = 1
        while True:
            items, total = repo.list_proposals(
                conn, f.scan_id, user_status=f.user_status, guard_status=f.guard_status,
                action=f.action, category=f.category, q=f.q, page=page, page_size=1000,
            )
            ids.extend(p["id"] for p in items)
            if page * 1000 >= total:
                break
            page += 1

    updated = skipped_blocked = skipped_other = 0
    now = repo.utcnow()
    with transaction(conn):
        for pid in ids:
            p = repo.get_proposal(conn, pid)
            if p is None or p["user_status"] not in _EDITABLE:
                skipped_other += 1
                continue
            if body.user_status == "approved" and p["guard_status"] == GuardStatus.BLOCKED.value:
                skipped_blocked += 1
                continue
            repo.update_proposal(conn, pid, user_status=body.user_status, decided_at=now)
            updated += 1
    return BulkResult(updated=updated, skipped_blocked=skipped_blocked,
                      skipped_other=skipped_other)


__all__ = ["router"]
