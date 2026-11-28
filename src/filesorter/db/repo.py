"""Typed repository functions over a ``sqlite3.Connection`` (no ORM).

Every function takes the connection first. Rows are mapped to ``models.py`` types where one exists
(``FileRecord``, ``ExtFilter``); other rows are returned as plain dicts.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from filesorter.extfilter import parse_allow_list
from filesorter.models import (
    AGE_FILTER_OFF,
    AgeFilter,
    AgeFilterMode,
    BundleKind,
    ExtFilter,
    ExtFilterMode,
    FileRecord,
    JournalOp,
    JournalState,
    TimeField,
)


def utcnow() -> str:
    return datetime.now(timezone.utc).isoformat()


def _d(row: sqlite3.Row | None) -> dict[str, Any] | None:
    return dict(row) if row is not None else None


def _enum_val(v: Any) -> Any:
    return v.value if isinstance(v, Enum) else v


def _update(
    conn: sqlite3.Connection,
    table: str,
    row_id: int,
    allowed: frozenset[str],
    fields: dict[str, Any],
) -> None:
    if not fields:
        return
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"cannot update {table} columns: {sorted(bad)}")
    cols = ", ".join(f"{k} = ?" for k in fields)
    conn.execute(
        f"UPDATE {table} SET {cols} WHERE id = ?",  # noqa: S608 (column names are whitelisted)
        [*(_enum_val(v) for v in fields.values()), row_id],
    )


# --------------------------------------------------------------------------- scans

_SCAN_UPDATABLE = frozenset(
    {"status", "finished_at", "file_count", "skipped_count", "error_count", "filtered_count",
     "root_volume_id", "settings_snapshot_json", "age_filtered_count"}
)


def create_scan(
    conn: sqlite3.Connection,
    root_path: str,
    ext_filter: ExtFilter,
    root_volume_id: str | None = None,
    settings_snapshot_json: str = "{}",
    *,
    age_filter: AgeFilter = AGE_FILTER_OFF,
    age_spec_json: str = "{}",
) -> int:
    cur = conn.execute(
        "INSERT INTO scans(root_path, root_volume_id, status, started_at, settings_snapshot_json,"
        " ext_filter_mode, include_extensions_json, age_filter_mode, age_time_field, age_lo_ns,"
        " age_hi_ns, age_reference_ns, age_spec_json) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            root_path,
            root_volume_id,
            "running",
            utcnow(),
            settings_snapshot_json,
            ext_filter.mode.value,
            json.dumps(sorted(ext_filter.extensions)),
            age_filter.mode.value,
            age_filter.time_field.value,
            age_filter.lo_ns,
            age_filter.hi_ns,
            age_filter.reference_ns,
            age_spec_json,
        ),
    )
    return int(cur.lastrowid)


def update_scan(conn: sqlite3.Connection, scan_id: int, **fields: Any) -> None:
    """Update mutable scan columns. The filter columns are immutable (DB trigger)."""
    _update(conn, "scans", scan_id, _SCAN_UPDATABLE, fields)


def get_scan(conn: sqlite3.Connection, scan_id: int) -> dict[str, Any] | None:
    return _d(conn.execute("SELECT * FROM scans WHERE id = ?", (scan_id,)).fetchone())


def list_scans(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT * FROM scans ORDER BY id DESC")]


def get_scan_ext_filter(conn: sqlite3.Connection, scan_id: int) -> ExtFilter:
    """The scan's stored filter (the only trusted source of the filter at execution time)."""
    row = conn.execute(
        "SELECT ext_filter_mode, include_extensions_json FROM scans WHERE id = ?", (scan_id,)
    ).fetchone()
    if row is None:
        raise LookupError(f"scan {scan_id} not found")
    mode = ExtFilterMode(row["ext_filter_mode"])
    if mode is ExtFilterMode.ALL:
        return ExtFilter(ExtFilterMode.ALL, frozenset())
    exts = parse_allow_list(json.loads(row["include_extensions_json"]))
    return ExtFilter(ExtFilterMode.ALLOW, exts)


def get_scan_age_filter(conn: sqlite3.Connection, scan_id: int) -> AgeFilter:
    """The scan's stored age filter (the only trusted source at plan or execution time).

    A row that fails ``AgeFilter`` validation raises (fail closed); an unknown scan raises
    ``LookupError``.
    """
    row = conn.execute(
        "SELECT age_filter_mode, age_time_field, age_lo_ns, age_hi_ns, age_reference_ns"
        " FROM scans WHERE id = ?",
        (scan_id,),
    ).fetchone()
    if row is None:
        raise LookupError(f"scan {scan_id} not found")
    return AgeFilter(
        AgeFilterMode(row["age_filter_mode"]),
        TimeField(row["age_time_field"]),
        row["age_lo_ns"],
        row["age_hi_ns"],
        row["age_reference_ns"],
    )


# --------------------------------------------------------------------------- bundles / files


def insert_bundle(
    conn: sqlite3.Connection,
    scan_id: int,
    kind: BundleKind,
    anchor_rel_path: str,
    partial_selection: bool = False,
) -> int:
    cur = conn.execute(
        "INSERT INTO bundles(scan_id, kind, anchor_rel_path, partial_selection) VALUES (?,?,?,?)",
        (scan_id, BundleKind(kind).value, anchor_rel_path, int(partial_selection)),
    )
    return int(cur.lastrowid)


def set_bundle_partial(conn: sqlite3.Connection, bundle_id: int, partial: bool = True) -> None:
    conn.execute(
        "UPDATE bundles SET partial_selection = ? WHERE id = ?", (int(partial), bundle_id)
    )


def get_bundle(conn: sqlite3.Connection, bundle_id: int) -> dict[str, Any] | None:
    return _d(conn.execute("SELECT * FROM bundles WHERE id = ?", (bundle_id,)).fetchone())


def list_bundles(conn: sqlite3.Connection, scan_id: int) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in conn.execute("SELECT * FROM bundles WHERE scan_id = ? ORDER BY id", (scan_id,))
    ]


@dataclass(frozen=True)
class NewFile:
    """Input row for ``insert_files``."""

    rel_path: str
    abs_path: str
    name: str
    ext: str = ""
    size: int = 0
    mtime_ns: int = 0
    ctime_ns: int = 0
    attributes: int = 0
    mime_guess: str | None = None
    sha256: str | None = None
    bundle_id: int | None = None
    protected: bool = False
    protect_reason: str | None = None
    error: str | None = None
    selected: bool = True
    btime_ns: int | None = None


_FILE_COLS = (
    "scan_id, rel_path, abs_path, name, ext, size, mtime_ns, ctime_ns, attributes, mime_guess,"
    " sha256, bundle_id, protected, protect_reason, error, selected, btime_ns"
)


def insert_files(conn: sqlite3.Connection, scan_id: int, files: Iterable[NewFile]) -> int:
    """Bulk insert in one transaction. Returns the number of rows inserted."""
    rows = [
        (
            scan_id, f.rel_path, f.abs_path, f.name, f.ext, f.size, f.mtime_ns, f.ctime_ns,
            f.attributes, f.mime_guess, f.sha256, f.bundle_id, int(f.protected),
            f.protect_reason, f.error, int(f.selected), f.btime_ns,
        )
        for f in files
    ]
    if not rows:
        return 0
    sql = f"INSERT INTO files({_FILE_COLS}) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)"
    if conn.in_transaction:  # caller manages the transaction
        conn.executemany(sql, rows)
        return len(rows)
    conn.execute("BEGIN IMMEDIATE")
    try:
        conn.executemany(sql, rows)
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")
    return len(rows)


def set_file_bundle(conn: sqlite3.Connection, file_id: int, bundle_id: int | None) -> None:
    conn.execute("UPDATE files SET bundle_id = ? WHERE id = ?", (bundle_id, file_id))


def set_file_sha256(conn: sqlite3.Connection, file_id: int, sha256: str) -> None:
    conn.execute("UPDATE files SET sha256 = ? WHERE id = ?", (sha256, file_id))


def _file_record(r: sqlite3.Row) -> FileRecord:
    return FileRecord(
        id=r["id"], scan_id=r["scan_id"], rel_path=r["rel_path"], abs_path=r["abs_path"],
        name=r["name"], ext=r["ext"], size=r["size"], mtime_ns=r["mtime_ns"],
        attributes=r["attributes"], mime_guess=r["mime_guess"], bundle_id=r["bundle_id"],
        protected=bool(r["protected"]), protect_reason=r["protect_reason"],
        selected=bool(r["selected"]), btime_ns=r["btime_ns"],
    )


def get_file(conn: sqlite3.Connection, file_id: int) -> FileRecord | None:
    r = conn.execute("SELECT * FROM files WHERE id = ?", (file_id,)).fetchone()
    return _file_record(r) if r else None


def get_file_sha256(conn: sqlite3.Connection, file_id: int) -> str | None:
    r = conn.execute("SELECT sha256 FROM files WHERE id = ?", (file_id,)).fetchone()
    return r["sha256"] if r else None


def list_files(
    conn: sqlite3.Connection, scan_id: int, selected_only: bool = False
) -> list[FileRecord]:
    sql = "SELECT * FROM files WHERE scan_id = ?"
    if selected_only:
        sql += " AND selected = 1"
    sql += " ORDER BY id"
    return [_file_record(r) for r in conn.execute(sql, (scan_id,))]


def list_protected(
    conn: sqlite3.Connection, scan_id: int, limit: int
) -> tuple[list[dict[str, Any]], int]:
    """Protected rows of a scan: ``(items, total)``.

    ``items`` is the first *limit* rows by rel_path as ``{"rel_path", "reason"}``.

    Relative paths only (``abs_path`` is never selected)."""
    total = conn.execute(
        "SELECT COUNT(*) AS n FROM files WHERE scan_id = ? AND protected = 1", (scan_id,)
    ).fetchone()["n"]
    rows = conn.execute(
        "SELECT rel_path, protect_reason FROM files WHERE scan_id = ? AND protected = 1"
        " ORDER BY rel_path LIMIT ?",
        (scan_id, max(0, int(limit))),
    ).fetchall()
    return [{"rel_path": r["rel_path"], "reason": r["protect_reason"] or ""} for r in rows], total


def bundle_members(conn: sqlite3.Connection, bundle_id: int) -> list[FileRecord]:
    """All members of a bundle, including non-selected ones."""
    return [
        _file_record(r)
        for r in conn.execute("SELECT * FROM files WHERE bundle_id = ? ORDER BY id", (bundle_id,))
    ]


def bundle_member_paths(conn: sqlite3.Connection, bundle_id: int) -> tuple[Path, ...]:
    """Absolute paths of ALL bundle members, including ``selected=0`` rows."""
    return tuple(
        Path(r["abs_path"])
        for r in conn.execute(
            "SELECT abs_path FROM files WHERE bundle_id = ? ORDER BY id", (bundle_id,)
        )
    )


# --------------------------------------------------------------------------- proposals

_PROPOSAL_UPDATABLE = frozenset(
    {"action", "category", "dest_rel_path", "confidence", "rationale", "guard_status",
     "guard_findings_json", "user_status", "decided_at", "group_key"}
)
_PROPOSAL_FILTERS = ("user_status", "guard_status", "action", "category")


def insert_proposal(
    conn: sqlite3.Connection,
    scan_id: int,
    file_id: int,
    group_key: str,
    action: str,
    category: str,
    dest_rel_path: str | None,
    confidence: float,
    source: str,
    rationale: str = "",
    guard_status: str = "ok",
    guard_findings: Sequence[dict[str, Any]] = (),
) -> int:
    cur = conn.execute(
        "INSERT INTO proposals(scan_id, file_id, group_key, action, category, dest_rel_path,"
        " confidence, source, rationale, guard_status, guard_findings_json, user_status,"
        " created_at) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            scan_id, file_id, group_key, _enum_val(action), category, dest_rel_path,
            float(confidence), source, rationale, _enum_val(guard_status),
            json.dumps(list(guard_findings)), "pending", utcnow(),
        ),
    )
    return int(cur.lastrowid)


def _proposal_dict(r: sqlite3.Row) -> dict[str, Any]:
    d = dict(r)
    d["guard_findings"] = json.loads(d["guard_findings_json"])
    return d


def get_proposal(conn: sqlite3.Connection, proposal_id: int) -> dict[str, Any] | None:
    r = conn.execute("SELECT * FROM proposals WHERE id = ?", (proposal_id,)).fetchone()
    return _proposal_dict(r) if r else None


def update_proposal(conn: sqlite3.Connection, proposal_id: int, **fields: Any) -> None:
    if "guard_findings" in fields:
        fields["guard_findings_json"] = json.dumps(list(fields.pop("guard_findings")))
    _update(conn, "proposals", proposal_id, _PROPOSAL_UPDATABLE, fields)


def list_proposals(
    conn: sqlite3.Connection,
    scan_id: int,
    user_status: str | None = None,
    guard_status: str | None = None,
    action: str | None = None,
    category: str | None = None,
    q: str | None = None,
    page: int = 1,
    page_size: int = 50,
) -> tuple[list[dict[str, Any]], int]:
    """Filtered, paginated proposals (1-based page). Returns ``(items, total_matching)``."""
    if page < 1 or page_size < 1:
        raise ValueError("page and page_size must be >= 1")
    where = ["p.scan_id = ?"]
    args: list[Any] = [scan_id]
    given = {"user_status": user_status, "guard_status": guard_status, "action": action,
             "category": category}
    for col in _PROPOSAL_FILTERS:
        if given[col] is not None:
            where.append(f"p.{col} = ?")
            args.append(_enum_val(given[col]))
    if q:
        esc = q.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        where.append("f.rel_path LIKE ? ESCAPE '\\'")
        args.append(f"%{esc}%")
    cond = " AND ".join(where)
    base = f"FROM proposals p JOIN files f ON f.id = p.file_id WHERE {cond}"  # noqa: S608
    total = conn.execute(f"SELECT COUNT(*) AS n {base}", args).fetchone()["n"]
    rows = conn.execute(
        f"SELECT p.*, f.rel_path AS file_rel_path, f.name AS file_name,"  # noqa: S608
        f" f.mtime_ns AS file_mtime_ns, f.btime_ns AS file_btime_ns {base}"  # noqa: S608
        " ORDER BY p.id LIMIT ? OFFSET ?",
        [*args, page_size, (page - 1) * page_size],
    ).fetchall()
    return [_proposal_dict(r) for r in rows], int(total)


def proposals_for_scan_status(
    conn: sqlite3.Connection, scan_id: int, user_status: str
) -> list[dict[str, Any]]:
    rows = conn.execute(
        "SELECT * FROM proposals WHERE scan_id = ? AND user_status = ? ORDER BY id",
        (scan_id, user_status),
    )
    return [_proposal_dict(r) for r in rows]


# --------------------------------------------------------------------------- batches

_BATCH_UPDATABLE = frozenset({"status", "finished_at"})


def create_batch(
    conn: sqlite3.Connection, scan_id: int, kind: str, undo_of_batch_id: int | None = None
) -> int:
    cur = conn.execute(
        "INSERT INTO batches(scan_id, kind, status, created_at, undo_of_batch_id)"
        " VALUES (?,?,?,?,?)",
        (scan_id, _enum_val(kind), "running", utcnow(), undo_of_batch_id),
    )
    return int(cur.lastrowid)


def update_batch(conn: sqlite3.Connection, batch_id: int, **fields: Any) -> None:
    _update(conn, "batches", batch_id, _BATCH_UPDATABLE, fields)


def get_batch(conn: sqlite3.Connection, batch_id: int) -> dict[str, Any] | None:
    return _d(conn.execute("SELECT * FROM batches WHERE id = ?", (batch_id,)).fetchone())


def list_batches(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    return [dict(r) for r in conn.execute("SELECT * FROM batches ORDER BY id DESC")]


# --------------------------------------------------------------------------- journal

_JOURNAL_UPDATABLE = frozenset(
    {"temp_path", "size", "sha256", "src_mtime_ns", "error", "reversible", "finished_at",
     "dst_path"}
)
_INCOMPLETE = (
    JournalState.PLANNED.value,
    JournalState.COPYING.value,
    JournalState.COPIED.value,
    JournalState.VERIFIED.value,
)


def insert_journal(
    conn: sqlite3.Connection,
    batch_id: int,
    op: JournalOp,
    src_path: str,
    dst_path: str,
    proposal_id: int | None = None,
    size: int = 0,
    sha256: str | None = None,
    src_mtime_ns: int = 0,
    temp_path: str | None = None,
    reversible: bool = False,
    undo_of_journal_id: int | None = None,
) -> int:
    """Insert a journal row in state ``planned``. Committed immediately (autocommit)."""
    cur = conn.execute(
        "INSERT INTO journal(batch_id, proposal_id, op, src_path, dst_path, temp_path, size,"
        " sha256, src_mtime_ns, state, reversible, undo_of_journal_id, started_at)"
        " VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)",
        (
            batch_id, proposal_id, JournalOp(op).value, src_path, dst_path, temp_path, size,
            sha256, src_mtime_ns, JournalState.PLANNED.value, int(reversible),
            undo_of_journal_id, utcnow(),
        ),
    )
    return int(cur.lastrowid)


def update_journal_state(
    conn: sqlite3.Connection, journal_id: int, state: JournalState, **fields: Any
) -> None:
    """Change a journal row's state (plus optional columns) in ONE committed statement."""
    state = JournalState(state)
    bad = set(fields) - _JOURNAL_UPDATABLE
    if bad:
        raise ValueError(f"cannot update journal columns: {sorted(bad)}")
    if state in (JournalState.COMMITTED, JournalState.FAILED, JournalState.ROLLED_BACK,
                 JournalState.UNDONE) and "finished_at" not in fields:
        fields["finished_at"] = utcnow()
    cols = ["state = ?", *(f"{k} = ?" for k in fields)]
    conn.execute(
        f"UPDATE journal SET {', '.join(cols)} WHERE id = ?",  # noqa: S608 (whitelisted)
        [state.value, *fields.values(), journal_id],
    )


def get_journal(conn: sqlite3.Connection, journal_id: int) -> dict[str, Any] | None:
    return _d(conn.execute("SELECT * FROM journal WHERE id = ?", (journal_id,)).fetchone())


def list_journal(conn: sqlite3.Connection, batch_id: int) -> list[dict[str, Any]]:
    return [
        dict(r)
        for r in conn.execute("SELECT * FROM journal WHERE batch_id = ? ORDER BY id", (batch_id,))
    ]


def incomplete_journal_rows(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    """Rows in planned/copying/copied/verified (crash leftovers), oldest first."""
    marks = ",".join("?" * len(_INCOMPLETE))
    return [
        dict(r)
        for r in conn.execute(
            f"SELECT * FROM journal WHERE state IN ({marks}) ORDER BY id",  # noqa: S608
            _INCOMPLETE,
        )
    ]


def committed_rows_for_batch(conn: sqlite3.Connection, batch_id: int) -> list[dict[str, Any]]:
    """Committed journal rows of a batch, in execution order (undo walks them in reverse)."""
    return [
        dict(r)
        for r in conn.execute(
            "SELECT * FROM journal WHERE batch_id = ? AND state = 'committed' ORDER BY id",
            (batch_id,),
        )
    ]


# --------------------------------------------------------------------------- quarantine


def insert_quarantine(
    conn: sqlite3.Connection,
    journal_id: int,
    original_path: str,
    quarantine_path: str,
    size: int,
    sha256: str | None,
) -> int:
    cur = conn.execute(
        "INSERT INTO quarantine(journal_id, original_path, quarantine_path, size, sha256,"
        " quarantined_at) VALUES (?,?,?,?,?,?)",
        (journal_id, original_path, quarantine_path, size, sha256, utcnow()),
    )
    return int(cur.lastrowid)


def get_quarantine(conn: sqlite3.Connection, quarantine_id: int) -> dict[str, Any] | None:
    return _d(conn.execute("SELECT * FROM quarantine WHERE id = ?", (quarantine_id,)).fetchone())


def list_quarantine(conn: sqlite3.Connection, state: str | None = None) -> list[dict[str, Any]]:
    """``state`` is one of ``active``, ``restored``, ``purged`` or None for everything."""
    where = {
        None: "1=1",
        "active": "restored_at IS NULL AND purged_at IS NULL",
        "restored": "restored_at IS NOT NULL",
        "purged": "purged_at IS NOT NULL",
    }
    if state not in where:
        raise ValueError(f"unknown quarantine state: {state!r}")
    return [
        dict(r)
        for r in conn.execute(f"SELECT * FROM quarantine WHERE {where[state]} ORDER BY id")  # noqa: S608
    ]


def mark_quarantine_restored(conn: sqlite3.Connection, quarantine_id: int) -> None:
    conn.execute("UPDATE quarantine SET restored_at = ? WHERE id = ?", (utcnow(), quarantine_id))


def mark_quarantine_purged(
    conn: sqlite3.Connection, quarantine_id: int, purge_journal_id: int | None
) -> None:
    conn.execute(
        "UPDATE quarantine SET purged_at = ?, purge_journal_id = ? WHERE id = ?",
        (utcnow(), purge_journal_id, quarantine_id),
    )
