"""Startup repair of incomplete journal entries (plan section 3.4).

Rules:
- ``planned`` / ``copying`` / ``copied``: delete the partial temp file, mark ``rolled_back``.
  The source is untouched.
- ``verified``: source still there -> remove the destination copy only if its hash matches the
  journal, then ``rolled_back``; source gone and destination hash matches -> ``committed``.
- A file whose hash does not match the journal is NEVER deleted. The row becomes ``failed`` with
  an error starting ``needs_attention`` (History surfaces these).
- A bundle group left half-moved by a crash is rolled back as a unit with the verified mover.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from filesorter.config import Settings
from filesorter.db import repo
from filesorter.errors import DestinationExists
from filesorter.fsutil.copying import rename_no_overwrite
from filesorter.fsutil.hashing import long_path, sha256_file
from filesorter.fsutil.probe import FsProbe, RealFsProbe
from filesorter.models import JournalOp, JournalState, UserStatus
from filesorter.ops.mover import (
    MUTATION_LOCK,
    NEEDS_ATTENTION,
    BatchAlreadyRunning,
    _force_remove,
    is_our_temp_name,
    rollback_committed_row,
    temp_name_for,
)

_FILE_OPS = frozenset({JournalOp.MOVE.value, JournalOp.QUARANTINE.value,
                       JournalOp.RESTORE.value, JournalOp.UNDO_MOVE.value})
_EARLY = frozenset({JournalState.PLANNED.value, JournalState.COPYING.value,
                    JournalState.COPIED.value})


@dataclass
class RecoveryReport:
    rolled_back: int = 0
    committed: int = 0
    needs_attention: int = 0
    group_rollbacks: int = 0
    details: list[str] = field(default_factory=list)


def _exists(p: Path) -> bool:
    return os.path.lexists(long_path(p))


def _hash_matches(p: Path, sha: str | None) -> bool:
    if not sha:
        return False
    try:
        return sha256_file(p) == sha
    except OSError:
        return False


def _remove_empty_dir(p: Path) -> None:
    try:
        os.rmdir(long_path(p))
    except OSError:
        pass


class _Recoverer:
    def __init__(self, conn: Any, report: RecoveryReport) -> None:
        self.conn = conn
        self.report = report

    def finish(self, row: dict[str, Any], state: JournalState, msg: str) -> None:
        extra: dict[str, Any] = {}
        if state is JournalState.COMMITTED:
            extra["reversible"] = 1
            self.report.committed += 1
        elif state is JournalState.ROLLED_BACK:
            self.report.rolled_back += 1
        else:
            self.report.needs_attention += 1
        repo.update_journal_state(self.conn, row["id"], state, error=msg, **extra)
        self.report.details.append(f"journal {row['id']}: {state.value}: {msg}")
        pid = row["proposal_id"]
        if pid is not None and row["op"] in (JournalOp.MOVE.value, JournalOp.QUARANTINE.value):
            repo.update_proposal(
                self.conn, pid,
                user_status=(UserStatus.EXECUTED if state is JournalState.COMMITTED
                             else UserStatus.FAILED).value,
            )

    def attention(self, row: dict[str, Any], why: str) -> None:
        self.finish(row, JournalState.FAILED, f"{NEEDS_ATTENTION}: {why}")

    def recover_row(self, row: dict[str, Any]) -> None:
        op = row["op"]
        src, dst = Path(row["src_path"]), Path(row["dst_path"])
        if op == JournalOp.MKDIR.value:
            _remove_empty_dir(dst)
            self.finish(row, JournalState.ROLLED_BACK, "recovered: incomplete mkdir")
            return
        if op in (JournalOp.RMDIR.value, JournalOp.PURGE.value):
            gone = not _exists(src)
            self.finish(
                row, JournalState.COMMITTED if gone else JournalState.ROLLED_BACK,
                "recovered: removal " + ("had completed" if gone else "had not happened"),
            )
            return
        if op not in _FILE_OPS:  # pragma: no cover - schema CHECK prevents this
            self.attention(row, f"unknown op {op}")
            return

        jid = row["id"]
        temp = dst.parent / temp_name_for(dst.name, jid)
        if row["temp_path"] and is_our_temp_name(Path(row["temp_path"]).name, jid):
            temp = Path(row["temp_path"])
        src_ok, dst_ok, temp_ok = _exists(src), _exists(dst), _exists(temp)
        sha = row["sha256"]

        if row["state"] in _EARLY:
            if not src_ok:
                self.attention(row, "source is missing; nothing was deleted")
                return
            if temp_ok:
                try:
                    _force_remove(temp)
                except OSError as e:
                    self.attention(row, f"could not delete partial temp file: {e}")
                    return
            self.finish(row, JournalState.ROLLED_BACK, "recovered: partial copy removed")
            return

        # state == verified
        if src_ok:
            if temp_ok:  # rename never happened; any file at dst is not ours
                try:
                    _force_remove(temp)
                except OSError as e:
                    self.attention(row, f"could not delete temp copy: {e}")
                    return
                self.finish(row, JournalState.ROLLED_BACK, "recovered: temp copy removed")
            elif dst_ok:
                if not _hash_matches(dst, sha):
                    self.attention(row, "destination hash differs from the journal; kept")
                    return
                try:
                    _force_remove(dst)
                except OSError as e:
                    self.attention(row, f"could not delete verified copy: {e}")
                    return
                self.finish(row, JournalState.ROLLED_BACK, "recovered: destination copy removed")
            else:
                self.finish(row, JournalState.ROLLED_BACK, "recovered: nothing was copied")
            return
        # source is gone
        if dst_ok:
            if _hash_matches(dst, sha):
                self.finish(row, JournalState.COMMITTED, "recovered: move had completed")
            else:
                self.attention(row, "source gone and destination hash differs from the journal")
            return
        if temp_ok and _hash_matches(temp, sha):
            try:
                rename_no_overwrite(temp, dst)
            except (DestinationExists, OSError) as e:
                self.attention(row, f"source gone; could not finish rename: {e}")
                return
            self.finish(row, JournalState.COMMITTED, "recovered: finished the rename")
            return
        self.attention(row, "source gone and no verified copy found")


def _reconcile_group_undo_rows(conn: Any, batch_ids: set[int], report: RecoveryReport) -> None:
    """A crash during a group rollback can leave the reverse ``undo_move`` committed while its
    original row is still ``committed``: the file is back at its source. Close both rows so the
    split check below does not try to move a file that is no longer at the destination.
    """
    for bid in sorted(batch_ids):
        rows = repo.list_journal(conn, bid)
        by_id = {r["id"]: r for r in rows}
        for r in rows:
            if (r["op"] != JournalOp.UNDO_MOVE.value
                    or r["state"] != JournalState.COMMITTED.value
                    or r["undo_of_journal_id"] is None):
                continue
            orig = by_id.get(r["undo_of_journal_id"])
            if orig is None or orig["state"] != JournalState.COMMITTED.value:
                continue
            if orig["op"] not in (JournalOp.MOVE.value, JournalOp.QUARANTINE.value):
                continue
            repo.update_journal_state(
                conn, r["id"], JournalState.ROLLED_BACK, reversible=0,
                error=f"rollback of journal {orig['id']}",
            )
            repo.update_journal_state(
                conn, orig["id"], JournalState.ROLLED_BACK, reversible=0,
                error="rolled back (recovered: group rollback had completed this member)",
            )
            if orig["proposal_id"] is not None:
                repo.update_proposal(
                    conn, orig["proposal_id"], user_status=UserStatus.FAILED.value
                )
            report.group_rollbacks += 1
            report.details.append(f"journal {orig['id']}: rolled back (group rollback finished)")


def _mark_interrupted_scans(conn: Any, report: RecoveryReport) -> None:
    """A scan still 'running' at startup died with its process (the instance lock guarantees
    no live scan exists)."""
    for s in repo.list_scans(conn):
        if s["status"] != "running":
            continue
        try:
            snap = json.loads(s["settings_snapshot_json"] or "{}")
            if not isinstance(snap, dict):
                snap = {}
        except ValueError:
            snap = {}
        snap["interrupted"] = True
        snap["note"] = "interrupted"
        repo.update_scan(
            conn, s["id"], status="failed", finished_at=repo.utcnow(),
            settings_snapshot_json=json.dumps(snap),
        )
        report.details.append(f"scan {s['id']}: failed: interrupted")


def _rollback_split_groups(
    conn: Any, batch_ids: set[int], settings: Any, probe: FsProbe, report: RecoveryReport
) -> None:
    """Bundles move all together or not at all, also across a crash.

    Checks every group over ALL committed move/quarantine rows of the given batches, so a crash
    between two members' journal inserts is repaired too.
    """
    touched = [
        r for bid in sorted(batch_ids) for r in repo.committed_rows_for_batch(conn, bid)
    ]
    seen: set[tuple[int, str]] = set()
    for row in touched:
        pid = row["proposal_id"]
        if pid is None or row["op"] not in (JournalOp.MOVE.value, JournalOp.QUARANTINE.value):
            continue
        prop = repo.get_proposal(conn, pid)
        if prop is None:
            continue
        key = (row["batch_id"], prop["group_key"])
        if key in seen:
            continue
        seen.add(key)
        props, _ = repo.list_proposals(conn, prop["scan_id"], page_size=2**31 - 1)
        members = {p["id"] for p in props
                   if p["group_key"] == prop["group_key"] and p["action"] != "keep"}
        if len(members) <= 1:
            continue
        committed = [
            r for r in repo.committed_rows_for_batch(conn, row["batch_id"])
            if r["proposal_id"] in members
            and r["op"] in (JournalOp.MOVE.value, JournalOp.QUARANTINE.value)
        ]
        if not committed or len(committed) == len(members):
            continue
        scan = repo.get_scan(conn, prop["scan_id"])
        batch = repo.get_batch(conn, row["batch_id"])
        if scan is None or batch is None:
            continue
        root = Path(scan["root_path"])
        for r in sorted(committed, key=lambda x: x["id"], reverse=True):
            err = rollback_committed_row(conn, r, root, probe, settings)
            if err:
                report.needs_attention += 1
                report.details.append(f"journal {r['id']}: {err}")
            else:
                report.group_rollbacks += 1
                report.details.append(f"journal {r['id']}: rolled back (split bundle group)")
                repo.update_proposal(conn, r["proposal_id"], user_status=UserStatus.FAILED.value)


def _cleanup_empty_dirs(conn: Any, batch_ids: set[int], report: RecoveryReport) -> None:
    """Remove empty directories that crashed batches created (never a non-empty one)."""
    for bid in sorted(batch_ids):
        rows = [r for r in repo.list_journal(conn, bid)
                if r["op"] == JournalOp.MKDIR.value and r["state"] == JournalState.COMMITTED.value]
        for r in sorted(rows, key=lambda x: x["id"], reverse=True):
            try:
                os.rmdir(long_path(Path(r["dst_path"])))  # fails unless empty
            except OSError:
                continue
            repo.update_journal_state(
                conn, r["id"], JournalState.ROLLED_BACK, reversible=0,
                error="recovered: empty directory removed",
            )
            report.details.append(f"journal {r['id']}: removed empty directory")


def _has_moved_files(conn: Any, batch_id: int) -> bool:
    return any(
        r["op"] in (JournalOp.MOVE.value, JournalOp.QUARANTINE.value)
        for r in repo.committed_rows_for_batch(conn, batch_id)
    )


def recover(
    conn: Any, settings: Any | None = None, probe: FsProbe | None = None
) -> RecoveryReport:
    """Repair every incomplete journal row. Safe to run any number of times."""
    if not MUTATION_LOCK.acquire(blocking=False):
        raise BatchAlreadyRunning("batch already running; recovery refused")
    try:
        report = RecoveryReport()
        rows = repo.incomplete_journal_rows(conn)
        rec = _Recoverer(conn, report)
        for row in rows:
            rec.recover_row(row)
        running = [b for b in repo.list_batches(conn) if b["status"] == "running"]
        check = {r["batch_id"] for r in rows} | {b["id"] for b in running}
        if check:
            _reconcile_group_undo_rows(conn, check, report)
            _rollback_split_groups(
                conn, check, settings or Settings(), probe or RealFsProbe(), report
            )
            _cleanup_empty_dirs(conn, check, report)
        # a batch that is still 'running' at startup died with the process
        for b in running:
            has_ok = _has_moved_files(conn, b["id"])
            repo.update_batch(
                conn, b["id"], status="partial" if has_ok else "failed",
                finished_at=repo.utcnow(),
            )
        _mark_interrupted_scans(conn, report)
        return report
    finally:
        MUTATION_LOCK.release()
