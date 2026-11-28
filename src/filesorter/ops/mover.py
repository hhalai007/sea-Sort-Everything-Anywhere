"""Verified, journaled move of one file or one bundle group (plan section 3.3).

Per item: journal ``planned`` -> guard (authoritative, fresh probe) -> hash source -> ``copying``
-> create missing dirs (``mkdir`` rows) -> copy to a temp name + fsync + verify -> ``copied`` ->
``verified`` -> no-overwrite rename -> re-stat source -> delete source -> ``committed``.

The caller (``batch.run_batch``, recovery, undo) must hold ``MUTATION_LOCK``; this module never
acquires it itself, so it stays non-reentrant-safe.
"""

from __future__ import annotations

import contextlib
import os
import stat
import threading
import time
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any

from filesorter.db import repo
from filesorter.errors import (
    DestinationExists,
    FileSorterError,
    GuardBlocked,
    VerificationError,
)
from filesorter.fsutil.copying import copy_to_temp_verified, rename_no_overwrite
from filesorter.fsutil.hashing import long_path, sha256_file
from filesorter.fsutil.probe import FsProbe
from filesorter.guard import evaluate
from filesorter.models import (
    AGE_FILTER_OFF,
    ActionRequest,
    ExtFilter,
    ExtFilterMode,
    GuardCode,
    JournalOp,
    JournalState,
    MoveResult,
)

#: Process-wide mutation lock: only one mutating batch/recovery/undo at a time.
MUTATION_LOCK = threading.Lock()

NEEDS_ATTENTION = "needs_attention"

_ALL_FILTER = ExtFilter(ExtFilterMode.ALL)

#: Rollback retries when the reverse move is blocked only by a transient lock (e.g. Defender).
_LOCK_RETRIES = 5
_LOCKED_ONLY = f"blocked by guard: {GuardCode.LOCKED.value}"


def _sleep(seconds: float) -> None:
    time.sleep(seconds)


class BatchAlreadyRunning(FileSorterError):
    """Another mutating operation holds the global mutation lock."""


def temp_name_for(dst_name: str, journal_id: int) -> str:
    return f".{dst_name}.fsort-partial-{journal_id}"


def is_our_temp_name(name: str, journal_id: int) -> bool:
    return name.startswith(".") and name.endswith(f".fsort-partial-{journal_id}")


def _checkpoint(name: str) -> None:
    """State-boundary hook. A no-op in production; crash-injection tests replace it."""


def _force_remove(path: str | os.PathLike[str]) -> None:
    """Delete a file, clearing the read-only attribute if needed (restored if deletion fails)."""
    lp = long_path(path)
    try:
        os.remove(lp)
        return
    except PermissionError as first:
        try:
            mode = os.stat(lp).st_mode
        except OSError:
            raise first from None
        if mode & stat.S_IWRITE:
            raise  # not a read-only problem (locked / ACL)
        os.chmod(lp, stat.S_IWRITE | stat.S_IREAD)
        try:
            os.remove(lp)
        except OSError:
            with contextlib.suppress(OSError):
                os.chmod(lp, stat.S_IREAD)
            raise


def _delete_source(path: Path) -> None:
    """Single source-deletion point (tests monkeypatch this to inject failures)."""
    _force_remove(path)


def _remove_if_hash(path: Path, sha: str | None) -> bool:
    """Delete ``path`` only if it exists and its hash equals ``sha``. True if gone afterwards."""
    if not os.path.lexists(long_path(path)):
        return True
    if not sha:
        return False
    try:
        if sha256_file(path) != sha:
            return False
        _force_remove(path)
    except OSError:
        return False
    return True


def _clean(p: Path) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(os.fspath(p))))


@dataclass
class _Out:
    result: MoveResult
    mkdirs: list[tuple[int, Path]] = field(default_factory=list)


def _guard_message(exc: GuardBlocked) -> str:
    return str(exc)


def _missing_dirs(parent: Path, root: Path) -> list[Path]:
    """Directories below ``root`` that do not exist yet, outermost first."""
    missing: list[Path] = []
    cur = parent
    while not os.path.isdir(long_path(cur)):
        missing.append(cur)
        if _clean(cur) == _clean(root) or cur.parent == cur:
            break
        cur = cur.parent
    return list(reversed(missing))


def _cleanup_dirs(conn: Any, dirs: list[tuple[int, Path]]) -> None:
    """Remove now-empty directories this move created (never non-empty ones)."""
    for jid, d in reversed(dirs):
        try:
            os.rmdir(long_path(d))
        except OSError:
            continue
        repo.update_journal_state(
            conn, jid, JournalState.ROLLED_BACK, error="removed after failed move", reversible=0
        )


def _create_dirs(
    conn: Any, batch_id: int, parent: Path, root: Path, proposal_id: int | None
) -> list[tuple[int, Path]]:
    made: list[tuple[int, Path]] = []
    for d in _missing_dirs(parent, root):
        jid = repo.insert_journal(
            conn, batch_id, JournalOp.MKDIR, str(d), str(d), proposal_id=proposal_id
        )
        try:
            os.mkdir(long_path(d))
        except FileExistsError:
            repo.update_journal_state(conn, jid, JournalState.ROLLED_BACK, error="already existed")
            continue
        except OSError:
            repo.update_journal_state(conn, jid, JournalState.FAILED, error="mkdir failed")
            _cleanup_dirs(conn, made)
            raise
        repo.update_journal_state(conn, jid, JournalState.COMMITTED, reversible=1)
        made.append((jid, d))
    return made


def _run_one(
    conn: Any,
    batch_id: int,
    req: ActionRequest,
    probe: FsProbe,
    settings: Any,
    proposal_id: int | None,
    undo_of_journal_id: int | None = None,
) -> _Out:
    """Execute one verified move. Never raises for expected failures; returns a ``MoveResult``."""
    if req.dst is None:
        raise ValueError("a move needs a destination")
    src, dst = req.src, req.dst
    jid = repo.insert_journal(
        conn, batch_id, req.op, str(src), str(dst), proposal_id=proposal_id, size=req.size,
        src_mtime_ns=req.expected_mtime_ns, undo_of_journal_id=undo_of_journal_id,
    )
    _checkpoint("planned")
    mkdirs: list[tuple[int, Path]] = []

    def fail(msg: str, state: JournalState = JournalState.FAILED, **fields: Any) -> _Out:
        repo.update_journal_state(conn, jid, state, error=msg, **fields)
        _cleanup_dirs(conn, mkdirs)
        return _Out(MoveResult(jid, False, msg), mkdirs=[])

    # Step 2: authoritative guard against a fresh probe.
    verdict = evaluate(req, probe, settings)
    if not verdict.allowed:
        return fail(_guard_message(GuardBlocked(verdict)))

    # Step 4: hash the source.
    try:
        sha = sha256_file(src)
    except OSError as e:
        return fail(f"cannot read source: {e}")
    temp_name = temp_name_for(dst.name, jid)
    temp_path = dst.parent / temp_name
    repo.update_journal_state(conn, jid, JournalState.COPYING, sha256=sha, temp_path=str(temp_path))
    _checkpoint("copying")

    # Step 5: dirs + verified copy.
    try:
        mkdirs = _create_dirs(conn, batch_id, dst.parent, req.root, proposal_id)
    except OSError as e:
        return fail(f"cannot create destination folder: {e}")
    _checkpoint("dirs_created")
    try:
        _, size, _ = copy_to_temp_verified(src, dst.parent, temp_name, sha)
    except VerificationError as e:
        return fail(f"verification failed: {e}")
    except OSError as e:
        return fail(f"copy failed: {e}")
    repo.update_journal_state(conn, jid, JournalState.COPIED, size=size)
    _checkpoint("copied")
    repo.update_journal_state(conn, jid, JournalState.VERIFIED)
    _checkpoint("verified")

    # Step 7a: re-check containment right before the rename (the destination folder could have
    # been swapped for a link since the guard ran).
    try:
        inside = probe.is_within(dst.parent, req.root)
        linked = inside and probe.has_reparse_ancestor(dst.parent, req.root)
    except OSError:
        inside, linked = False, True
    if not inside or linked:
        # The temp file is ours (unique name, hash known); remove it wherever it landed.
        _remove_if_hash(temp_path, sha)
        code = GuardCode.OUTSIDE_ROOT if not inside else GuardCode.REPARSE_POINT
        return fail(f"{code.value}: destination folder changed during the move: {dst.parent}")

    # Step 7: rename without overwriting.
    try:
        rename_no_overwrite(temp_path, dst)
    except DestinationExists:
        with contextlib.suppress(OSError):
            _force_remove(temp_path)
        return fail(f"{GuardCode.DEST_EXISTS.value}: destination exists at execution time")
    except OSError as e:
        with contextlib.suppress(OSError):
            _force_remove(temp_path)
        return fail(f"rename failed: {e}")
    _checkpoint("renamed")

    # Step 8: re-check the source.
    try:
        st = os.stat(long_path(src))
    except FileNotFoundError:
        return fail(
            f"{NEEDS_ATTENTION}: source vanished during the move; the copy at {dst} was kept"
        )
    except OSError as e:
        _remove_if_hash(dst, sha)
        return fail(f"cannot re-check source: {e}")
    if st.st_size != req.size or st.st_mtime_ns != req.expected_mtime_ns:
        if not _remove_if_hash(dst, sha):
            return fail(f"{NEEDS_ATTENTION}: source changed and the copy could not be removed")
        return fail(f"{GuardCode.CHANGED_SINCE_SCAN.value}: source changed during the move")

    # Step 9: delete the source; on failure undo the copy and keep the source.
    try:
        _delete_source(src)
    except OSError as e:
        if _remove_if_hash(dst, sha):
            return fail(f"source could not be deleted, copy removed: {e}", JournalState.ROLLED_BACK)
        return fail(f"{NEEDS_ATTENTION}: source delete failed and copy could not be removed: {e}")
    _checkpoint("source_deleted")

    # Step 10.
    repo.update_journal_state(conn, jid, JournalState.COMMITTED, reversible=1)
    return _Out(MoveResult(jid, True, None), mkdirs=mkdirs)


def move_one(
    conn: Any,
    batch_id: int,
    req: ActionRequest,
    probe: FsProbe,
    settings: Any,
    proposal_id: int | None = None,
    undo_of_journal_id: int | None = None,
) -> MoveResult:
    """Verified move of a single file (also the building block for undo/restore)."""
    return _run_one(conn, batch_id, req, probe, settings, proposal_id, undo_of_journal_id).result


def rollback_committed_row(
    conn: Any, jrow: dict[str, Any], root: Path, probe: FsProbe, settings: Any
) -> str | None:
    """Reverse one committed move/quarantine row with the verified mover.

    Used for group rollback and crash recovery. Returns None on success, else an error message
    (the original row is then marked ``needs_attention`` and stays committed).
    """
    cur, orig = Path(jrow["dst_path"]), Path(jrow["src_path"])
    jid = jrow["id"]
    try:
        st = os.stat(long_path(cur))
        if jrow["sha256"] and sha256_file(cur) != jrow["sha256"]:
            raise VerificationError("file at the destination no longer matches the journal hash")
    except (OSError, VerificationError) as e:
        msg = f"{NEEDS_ATTENTION}: cannot roll back {cur}: {e}"
        repo.update_journal_state(conn, jid, JournalState.COMMITTED, error=msg)
        return msg
    rreq = ActionRequest(
        op=JournalOp.UNDO_MOVE, src=cur, dst=orig, root=root, size=st.st_size,
        expected_mtime_ns=st.st_mtime_ns, bundle_members=(), ext_filter=_ALL_FILTER,
        age_filter=AGE_FILTER_OFF,
    )
    out = _run_one(conn, jrow["batch_id"], rreq, probe, settings, jrow["proposal_id"], jid)
    for attempt in range(_LOCK_RETRIES):
        if out.result.ok or out.result.error != _LOCKED_ONLY:
            break
        _sleep(min(1.0, 0.2 * (2**attempt)))
        out = _run_one(conn, jrow["batch_id"], rreq, probe, settings, jrow["proposal_id"], jid)
    if not out.result.ok:
        msg = f"{NEEDS_ATTENTION}: rollback failed: {out.result.error}"
        repo.update_journal_state(conn, jid, JournalState.COMMITTED, error=msg)
        return msg
    repo.update_journal_state(
        conn, out.result.journal_id, JournalState.ROLLED_BACK, reversible=0,
        error=f"rollback of journal {jid}",
    )
    repo.update_journal_state(
        conn, jid, JournalState.ROLLED_BACK, reversible=0, error="rolled back"
    )
    return None


def move_group(
    conn: Any,
    batch_id: int,
    requests: list[ActionRequest],
    probe: FsProbe,
    settings: Any,
    proposal_ids: list[int | None] | None = None,
) -> list[MoveResult]:
    """Move all members of a group, or none: if any member fails, moved members are rolled back.

    Returns one ``MoveResult`` per request, in order. Every member gets a journal row.
    """
    n = len(requests)
    pids: list[int | None] = list(proposal_ids) if proposal_ids is not None else [None] * n
    if len(pids) != n:
        raise ValueError("proposal_ids must match requests")

    def record_failed(i: int, msg: str) -> MoveResult:
        r = requests[i]
        jid = repo.insert_journal(
            conn, batch_id, r.op, str(r.src), str(r.dst or r.src), proposal_id=pids[i],
            size=r.size, src_mtime_ns=r.expected_mtime_ns,
        )
        repo.update_journal_state(conn, jid, JournalState.FAILED, error=msg)
        return MoveResult(jid, False, msg)

    # Phase 1: guard every member while the whole bundle is still intact.
    verdicts = [evaluate(r, probe, settings) for r in requests]
    bad = [i for i, v in enumerate(verdicts) if not v.allowed]
    if bad:
        first = bad[0]
        results: list[MoveResult] = []
        for i, v in enumerate(verdicts):
            if i in bad:
                results.append(record_failed(i, _guard_message(GuardBlocked(v))))
            else:
                results.append(record_failed(i, f"group aborted: member #{first + 1} was blocked"))
        return results

    # Phase 2: execute member by member (guard runs again inside ``_run_one``).
    results = []
    done: list[tuple[int, _Out]] = []
    moved_srcs: set[str] = set()
    all_dirs: list[tuple[int, Path]] = []
    failed_at: int | None = None
    try:
        for i, req in enumerate(requests):
            remaining = tuple(m for m in req.bundle_members if _clean(m) not in moved_srcs)
            out = _run_one(conn, batch_id, replace(req, bundle_members=remaining), probe,
                           settings, pids[i])
            if not out.result.ok:
                results.append(out.result)
                failed_at = i
                break
            done.append((i, out))
            all_dirs.extend(out.mkdirs)
            moved_srcs.add(_clean(req.src))
            results.append(out.result)
    except BaseException:
        # Unexpected error mid-group: put the members that already moved back, then re-raise.
        for i, out in reversed(done):
            try:
                jrow = repo.get_journal(conn, out.result.journal_id)
                if jrow is not None:
                    rollback_committed_row(conn, jrow, requests[i].root, probe, settings)
            except Exception:  # noqa: BLE001 - best effort; the original error propagates
                continue
        with contextlib.suppress(Exception):
            _cleanup_dirs(conn, all_dirs)
        raise

    if failed_at is None:
        return results

    # Roll back the members that already moved (reverse order), then dirs this group created.
    reason = results[failed_at].error or "member failed"
    for i, out in reversed(done):
        jrow = repo.get_journal(conn, out.result.journal_id)
        assert jrow is not None
        err = rollback_committed_row(conn, jrow, requests[i].root, probe, settings)
        msg = f"group rolled back: member #{failed_at + 1} failed ({reason})"
        if err:
            msg = f"{err}; {msg}"
        results[i] = MoveResult(out.result.journal_id, False, msg)
    _cleanup_dirs(conn, all_dirs)
    for i in range(failed_at + 1, n):
        results.append(record_failed(i, f"group aborted: member #{failed_at + 1} failed"))
    return results
