"""Undo of committed moves, quarantines and whole batches (plan section 3.5).

Each undo creates an ``undo`` batch. A committed ``move``/``quarantine`` row is reversed with the
same verified mover (``op=undo_move``, or ``restore`` for quarantine rows). Before anything is
touched we check that

- the row is ``committed`` and ``reversible`` (purge rows never are; an undone row is refused),
- the file at the current location still has the journal hash (it was not modified since),
- the original path is free (nothing is ever overwritten).

If a check fails nothing changes for that row. After the files are back, directories that the
original batch created (``mkdir`` rows) are removed if, and only if, they are empty. Undo requests
carry ``ExtFilter(mode=all)``; the v2 extension rules do not apply to undo ops.

``undo_entry`` / ``undo_batch`` acquire ``MUTATION_LOCK`` themselves (non-blocking).
"""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from filesorter.db import repo
from filesorter.errors import FileSorterError
from filesorter.fsutil.hashing import long_path, sha256_file
from filesorter.fsutil.probe import FsProbe, RealFsProbe
from filesorter.models import (
    AGE_FILTER_OFF,
    ActionRequest,
    ExtFilter,
    ExtFilterMode,
    JournalOp,
    JournalState,
)
from filesorter.ops import quarantine
from filesorter.ops.mover import MUTATION_LOCK, NEEDS_ATTENTION, BatchAlreadyRunning, move_one

__all__ = ["UndoError", "UndoResult", "undo_batch", "undo_entry"]

_ALL_FILTER = ExtFilter(ExtFilterMode.ALL)
_UNDOABLE_OPS = frozenset({JournalOp.MOVE.value, JournalOp.QUARANTINE.value})


class UndoError(FileSorterError):
    """The requested undo cannot be started (unknown, not reversible, already undone...)."""


@dataclass
class UndoResult:
    batch_id: int
    undone: int = 0
    failed: int = 0
    skipped: int = 0
    dirs_removed: int = 0
    errors: dict[int, str] = field(default_factory=dict)  # original journal id -> message


def _refusal(row: dict[str, Any]) -> str | None:
    """Why this row cannot be undone at all (state/kind), or None."""
    state = row["state"]
    if state == JournalState.UNDONE.value:
        return "already undone"
    if state == JournalState.ROLLED_BACK.value:
        return "was rolled back and is no longer in effect; nothing to undo"
    if state != JournalState.COMMITTED.value:
        return f"journal row is {state}, not committed"
    if row["op"] == JournalOp.PURGE.value:
        return "purge is irreversible and cannot be undone"
    if row["op"] not in _UNDOABLE_OPS:
        return f"operation {row['op']!r} cannot be undone"
    if not row["reversible"]:
        return "journal row is not reversible"
    if (row["error"] or "").startswith(NEEDS_ATTENTION):
        return f"{row['error']} (a person must resolve this first)"
    return None


def _quarantine_id(conn: Any, journal_id: int) -> int | None:
    r = conn.execute("SELECT id FROM quarantine WHERE journal_id = ?", (journal_id,)).fetchone()
    return int(r["id"]) if r else None


def _undo_row(
    conn: Any, batch_id: int, row: dict[str, Any], root: Path, probe: FsProbe, settings: Any
) -> str | None:
    """Reverse one committed row. Returns None on success, else the reason it was refused."""
    cur, orig = Path(row["dst_path"]), Path(row["src_path"])
    try:
        st = os.stat(long_path(cur))
    except OSError as e:
        return f"the file is no longer at {cur}: {e}"
    if not row["sha256"]:
        return "journal has no recorded hash for this file; refusing to undo"
    try:
        if sha256_file(cur) != row["sha256"]:
            return f"the file at {cur} was modified since it was moved; refusing to undo"
    except OSError as e:
        return f"cannot read {cur}: {e}"
    if os.path.lexists(long_path(orig)):
        return f"conflict: the original path {orig} is occupied; refusing to overwrite"

    op = JournalOp.RESTORE if row["op"] == JournalOp.QUARANTINE.value else JournalOp.UNDO_MOVE
    req = ActionRequest(
        op=op, src=cur, dst=orig, root=root, size=st.st_size, expected_mtime_ns=st.st_mtime_ns,
        bundle_members=(), ext_filter=_ALL_FILTER, age_filter=AGE_FILTER_OFF,
    )
    res = move_one(conn, batch_id, req, probe, settings, row["proposal_id"], row["id"])
    if not res.ok:
        return res.error or "undo move failed"
    repo.update_journal_state(
        conn, row["id"], JournalState.UNDONE, reversible=0,
        error=f"undone by journal {res.journal_id}",
    )
    qid = _quarantine_id(conn, row["id"]) if row["op"] == JournalOp.QUARANTINE.value else None
    if qid is not None:
        repo.mark_quarantine_restored(conn, qid)
    return None


def _remove_created_dirs(conn: Any, mkdir_rows: list[dict[str, Any]]) -> int:
    """rmdir committed mkdir rows that are now empty (deepest first). Never non-empty dirs."""
    removed = 0
    for row in sorted(mkdir_rows, key=lambda r: r["id"], reverse=True):
        if row["state"] != JournalState.COMMITTED.value or not row["reversible"]:
            continue
        try:
            os.rmdir(long_path(row["dst_path"]))
        except FileNotFoundError:
            repo.update_journal_state(
                conn, row["id"], JournalState.UNDONE, reversible=0, error="already gone"
            )
            continue
        except OSError:
            continue  # not empty (or in use): leave it alone
        repo.update_journal_state(
            conn, row["id"], JournalState.UNDONE, reversible=0, error="removed by undo"
        )
        removed += 1
    return removed


def _cleanup_quarantine(conn: Any, orig_batch_id: int, settings: Any, res: UndoResult) -> None:
    """Update the quarantine manifest of the original batch and tidy up; never fails the undo."""
    try:
        quarantine.cleanup_batch_dir(conn, orig_batch_id, settings)
    except OSError as e:
        res.errors[-orig_batch_id] = (
            f"warning: quarantine manifest of batch {orig_batch_id} could not be updated: {e}"
        )


def _finish(conn: Any, res: UndoResult) -> UndoResult:
    if res.failed:
        status = "failed" if not res.undone else "partial"
    else:
        status = "completed"
    repo.update_batch(conn, res.batch_id, status=status, finished_at=repo.utcnow())
    return res


def _acquire() -> None:
    if not MUTATION_LOCK.acquire(blocking=False):
        raise BatchAlreadyRunning("another mutating operation is running")


def undo_entry(
    conn: Any, journal_id: int, settings: Any, probe: FsProbe | None = None
) -> UndoResult:
    """Undo one committed move/quarantine row. Raises ``UndoError`` if it cannot be undone at all.

    A conflict or a modified file is reported in the result (nothing is changed on disk).
    """
    row = repo.get_journal(conn, journal_id)
    if row is None:
        raise UndoError(f"journal entry {journal_id} not found")
    why = _refusal(row)
    if why:
        raise UndoError(f"journal entry {journal_id}: {why}")
    _acquire()
    try:
        # re-read under the lock: another undo may have won the race
        row = repo.get_journal(conn, journal_id)
        assert row is not None
        why = _refusal(row)
        if why:
            raise UndoError(f"journal entry {journal_id}: {why}")
        orig_batch = repo.get_batch(conn, row["batch_id"])
        assert orig_batch is not None
        scan = repo.get_scan(conn, orig_batch["scan_id"])
        assert scan is not None
        root = Path(scan["root_path"])
        batch_id = repo.create_batch(
            conn, orig_batch["scan_id"], "undo", undo_of_batch_id=orig_batch["id"]
        )
        res = UndoResult(batch_id=batch_id)
        err = _undo_row(conn, batch_id, row, root, probe or RealFsProbe(), settings)
        if err:
            res.failed += 1
            res.errors[journal_id] = err
        else:
            res.undone += 1
            if row["op"] == JournalOp.QUARANTINE.value:
                _cleanup_quarantine(conn, row["batch_id"], settings, res)
            mk = [
                r for r in repo.list_journal(conn, row["batch_id"])
                if r["op"] == JournalOp.MKDIR.value and row["proposal_id"] is not None
                and r["proposal_id"] == row["proposal_id"]
            ]
            res.dirs_removed += _remove_created_dirs(conn, mk)
        return _finish(conn, res)
    finally:
        MUTATION_LOCK.release()


def undo_batch(
    conn: Any, batch_id: int, settings: Any, probe: FsProbe | None = None
) -> UndoResult:
    """Undo every committed move/quarantine of a batch, in reverse order, then created dirs.

    Rows that cannot be undone (modified file, occupied original path, needs attention) are
    skipped/failed individually and reported; the rest are still undone. Raises ``UndoError`` if
    the batch is unknown, is itself an undo batch, or has nothing left to undo.
    """
    orig = repo.get_batch(conn, batch_id)
    if orig is None:
        raise UndoError(f"batch {batch_id} not found")
    if orig["kind"] in ("undo", "restore", "purge"):
        raise UndoError(f"a {orig['kind']} batch cannot be undone")
    _acquire()
    try:
        rows = repo.list_journal(conn, batch_id)
        file_rows = [r for r in rows if r["op"] in _UNDOABLE_OPS]
        pending = [r for r in file_rows if r["state"] == JournalState.COMMITTED.value]
        if not pending:
            if any(r["state"] == JournalState.UNDONE.value for r in file_rows):
                raise UndoError(f"batch {batch_id} was already undone; nothing to undo")
            raise UndoError(f"batch {batch_id} has no committed operations to undo")
        scan = repo.get_scan(conn, orig["scan_id"])
        assert scan is not None
        root = Path(scan["root_path"])
        undo_batch_id = repo.create_batch(conn, orig["scan_id"], "undo", undo_of_batch_id=batch_id)
        res = UndoResult(batch_id=undo_batch_id)
        pr = probe or RealFsProbe()
        restored_quarantine = False
        for row in reversed(pending):  # file rows first, newest first
            why = _refusal(row)
            if why:
                res.skipped += 1
                res.errors[row["id"]] = why
                continue
            err = _undo_row(conn, undo_batch_id, row, root, pr, settings)
            if err:
                res.failed += 1
                res.errors[row["id"]] = err
            else:
                res.undone += 1
                if row["op"] == JournalOp.QUARANTINE.value:
                    restored_quarantine = True
        if restored_quarantine:  # before the created dirs, so their rmdir sees the final state
            _cleanup_quarantine(conn, batch_id, settings, res)
        # created dirs go last (their mkdir rows have HIGHER ids than their move row)
        mk = [r for r in repo.list_journal(conn, batch_id) if r["op"] == JournalOp.MKDIR.value]
        res.dirs_removed += _remove_created_dirs(conn, mk)
        return _finish(conn, res)
    finally:
        MUTATION_LOCK.release()
