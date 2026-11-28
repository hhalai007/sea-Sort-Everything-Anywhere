"""Quarantine, restore and purge (plan section 3.6).

* Quarantine is a verified move to ``<root>/<quarantine_dir>/<batch_id>/<rel_path>``, a row in the
  ``quarantine`` table and a per-batch ``manifest.json`` (rewritten atomically) that makes restore
  possible even if the database is lost.
* Restore is a verified move back to the original path (never overwrites; refuses if occupied).
* Purge is irreversible and never automatic: it needs the exact phrase ``PURGE <n> FILES``,
  re-verifies every file's hash against its record, and only deletes inside the quarantine root.

Every public mutating function acquires ``MUTATION_LOCK`` itself (non-blocking) and raises
``BatchAlreadyRunning`` if another mutating operation holds it. ``write_manifest`` is a plain
atomic file write and may be called by ``run_batch`` (which already holds the lock).
"""

from __future__ import annotations

import contextlib
import json
import os
import uuid
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from filesorter.db import repo
from filesorter.errors import FileSorterError, GuardBlocked
from filesorter.fsutil import winpaths
from filesorter.fsutil.hashing import long_path, sha256_file
from filesorter.fsutil.probe import FsProbe, RealFsProbe
from filesorter.guard import evaluate
from filesorter.models import (
    AGE_FILTER_OFF,
    ActionRequest,
    AgeFilter,
    ExtFilter,
    ExtFilterMode,
    JournalOp,
    JournalState,
    MoveResult,
)
from filesorter.ops import mover
from filesorter.ops.mover import MUTATION_LOCK, BatchAlreadyRunning, move_group, move_one

MANIFEST_NAME = "manifest.json"
#: Used only if a quarantined user file occupies ``manifest.json`` itself.
MANIFEST_FALLBACK_NAME = ".fsort-manifest.json"
MANIFEST_VERSION = 1

_ALL_FILTER = ExtFilter(ExtFilterMode.ALL)


class PurgeConfirmationError(FileSorterError):
    """The purge confirmation phrase was wrong. Nothing was changed."""


@dataclass(frozen=True)
class QuarantineOpResult:
    quarantine_id: int
    ok: bool
    error: str | None = None
    journal_id: int | None = None


@dataclass(frozen=True)
class ManifestEntryReport:
    """One manifest entry checked against the disk (``rebuild_from_manifests``; read-only)."""

    batch_dir: str
    original_path: str
    quarantine_path: str
    size: int
    sha256: str | None
    state: str  # as recorded: active / restored / purged
    status: str  # ok / missing / hash_mismatch / outside_quarantine / restored / purged


# ---------------------------------------------------------------------------- helpers


def _clean(p: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.normpath(os.path.abspath(os.fspath(p))))


def _lexically_within(child: str | os.PathLike[str], root: str | os.PathLike[str]) -> bool:
    c, r = _clean(child), _clean(root)
    return c != r and c.startswith(r.rstrip("\\/") + os.sep)


def quarantine_root(root: Path, settings: Any) -> Path:
    return root / settings.quarantine_dir


def manifest_path(qroot: Path, batch_id: int, *, fallback: bool = False) -> Path:
    return qroot / str(batch_id) / (MANIFEST_FALLBACK_NAME if fallback else MANIFEST_NAME)


def build_quarantine_request(
    root: Path,
    settings: Any,
    batch_id: int,
    src: Path,
    rel_path: str | Path,
    size: int,
    expected_mtime_ns: int,
    ext_filter: ExtFilter,
    age_filter: AgeFilter,
    bundle_members: tuple[Path, ...] = (),
) -> ActionRequest:
    """A ``quarantine`` request targeting ``<root>/<quarantine_dir>/<batch_id>/<rel_path>``."""
    return ActionRequest(
        op=JournalOp.QUARANTINE,
        src=src,
        dst=quarantine_root(root, settings) / str(batch_id) / Path(rel_path),
        root=root,
        size=size,
        expected_mtime_ns=expected_mtime_ns,
        bundle_members=bundle_members,
        ext_filter=ext_filter,
        age_filter=age_filter,
    )


def _scan_root_for_row(conn: Any, qrow: dict[str, Any]) -> tuple[Path, int, int] | None:
    """(scan root, scan id, original batch id) for a quarantine row, from the journal chain."""
    j = repo.get_journal(conn, qrow["journal_id"])
    if j is None:
        return None
    batch = repo.get_batch(conn, j["batch_id"])
    if batch is None:
        return None
    scan = repo.get_scan(conn, batch["scan_id"])
    if scan is None:
        return None
    return Path(scan["root_path"]), int(batch["scan_id"]), int(j["batch_id"])


def _state_of(row: dict[str, Any]) -> str:
    if row.get("purged_at"):
        return "purged"
    if row.get("restored_at"):
        return "restored"
    return "active"


def _is_link_or_reparse(path: str | os.PathLike[str]) -> bool:
    """True for a symlink, junction or any reparse point (lstat, no follow). Raises OSError."""
    st = os.lstat(long_path(path))
    if os.path.islink(long_path(path)):
        return True
    return winpaths.is_reparse(getattr(st, "st_file_attributes", 0))


def _real_clean(p: str | os.PathLike[str]) -> str:
    return os.path.normcase(os.path.realpath(os.fspath(p)))


def _safe_batch_dir(root: Path, settings: Any, batch_id: int, *, create: bool = True) -> Path:
    """The verified ``<root>/<quarantine_dir>/<batch_id>`` folder; raises ``OSError`` if unsafe.

    Requires: the root exists; the quarantine root and batch folder are lexically inside the root;
    neither (if it exists) is a reparse point or symlink; their real paths are inside the real
    root. With ``create`` only these two folders are created (``os.mkdir``, never ``parents``).
    """
    root = Path(root)
    if not os.path.isdir(long_path(root)):
        raise OSError(f"scan root does not exist: {root}")
    qroot = quarantine_root(root, settings)
    bdir = qroot / str(batch_id)
    if not _lexically_within(qroot, root) or not _lexically_within(bdir, qroot):
        raise OSError(f"quarantine folder is not inside the scan root: {qroot}")
    real_root = _real_clean(root).rstrip("\\/")
    for d in (qroot, bdir):
        try:
            exists = True
            if _is_link_or_reparse(d):
                raise OSError(f"refused: {d} is a link or reparse point")
        except FileNotFoundError:
            exists = False
        if not exists:
            if not create:
                return bdir
            os.mkdir(long_path(d))
        if not os.path.isdir(long_path(d)):
            raise OSError(f"refused: {d} is not a folder")
        if _is_link_or_reparse(d) or not _real_clean(d).startswith(real_root + os.sep):
            raise OSError(f"refused: {d} resolves outside the scan root")
    return bdir


def _is_our_manifest(path: Path, batch_id: int) -> bool:
    data = _read_manifest_file(path)
    return data is not None and data.get("batch_id") == batch_id


def _atomic_write_json(path: Path, data: Any, batch_id: int | None = None) -> None:
    """Write ``data`` to ``path`` atomically. The parent must already exist (not created here).

    An existing target is replaced only if it is a link-free file that parses as our manifest for
    ``batch_id``; anything else raises ``OSError``.
    """
    if batch_id is not None:
        try:
            if _is_link_or_reparse(path):
                raise OSError(f"refused: {path} is a link or reparse point")
            if not _is_our_manifest(path, batch_id):
                raise OSError(f"refused: {path} exists and is not this batch's manifest")
        except FileNotFoundError:
            pass
    tmp = path.with_name(f".{path.name}.tmp-{uuid.uuid4().hex[:8]}")
    try:
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump(data, fh, indent=2, ensure_ascii=False)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)  # our own file, so replacing is allowed here
    except BaseException:
        with contextlib.suppress(OSError):
            os.remove(tmp)
        raise


def _read_manifest_file(path: Path) -> dict[str, Any] | None:
    try:
        with open(path, encoding="utf-8") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("entries"), list):
        return None
    return data


def read_manifest(qroot: Path, batch_id: int) -> dict[str, Any] | None:
    """The parsed manifest of one batch (either file name), or None."""
    for fb in (False, True):
        data = _read_manifest_file(manifest_path(qroot, batch_id, fallback=fb))
        if data is not None:
            return data
    return None


def _entry_from_row(row: dict[str, Any]) -> dict[str, Any]:
    return {
        "quarantine_id": row["id"],
        "original_path": row["original_path"],
        "quarantine_path": row["quarantine_path"],
        "size": row["size"],
        "sha256": row["sha256"],
        "quarantined_at": row["quarantined_at"],
        "state": _state_of(row),
        "restored_at": row.get("restored_at"),
        "purged_at": row.get("purged_at"),
    }


def write_manifest(conn: Any, batch_id: int, settings: Any) -> Path | None:
    """(Re)write ``manifest.json`` for ``batch_id`` from the quarantine table.

    Entries already in an existing manifest but unknown to the database are kept. Returns the
    manifest path, or None if the batch has no quarantine rows. Atomic (temp file + replace).
    """
    rows = []
    root: Path | None = None
    for r in repo.list_quarantine(conn):
        info = _scan_root_for_row(conn, r)
        if info is None or info[2] != batch_id:
            continue
        root = info[0]
        rows.append(r)
    if root is None:
        return None
    qroot = quarantine_root(root, settings)
    _safe_batch_dir(root, settings, batch_id)  # raises OSError before anything is read or written
    entries: dict[str, dict[str, Any]] = {}
    old = read_manifest(qroot, batch_id)
    if old and old.get("batch_id", batch_id) == batch_id:
        for e in old["entries"]:
            if isinstance(e, dict) and "quarantine_path" in e:
                entries[_clean(e["quarantine_path"])] = e
    for r in rows:
        entries[_clean(r["quarantine_path"])] = _entry_from_row(r)
    primary = manifest_path(qroot, batch_id)
    occupied = any(_clean(r["quarantine_path"]) == _clean(primary) for r in rows)
    if not occupied and os.path.lexists(long_path(primary)) and not _is_our_manifest(
        primary, batch_id
    ):
        occupied = True  # a foreign file sits on manifest.json: use the fallback name
    target = manifest_path(qroot, batch_id, fallback=occupied)
    _atomic_write_json(
        target,
        {
            "version": MANIFEST_VERSION,
            "batch_id": batch_id,
            "root": str(root),
            "quarantine_root": str(qroot),
            "written_at": repo.utcnow(),
            "entries": list(entries.values()),
        },
        batch_id,
    )
    return target


def sync_manifests(conn: Any, settings: Any) -> list[Path]:
    """Write the manifest of every batch that has quarantine rows (e.g. after ``run_batch``)."""
    batch_ids: set[int] = set()
    unfinished: set[int] = set()  # batches with at least one row that is not restored
    roots: dict[int, Path] = {}
    for r in repo.list_quarantine(conn):
        info = _scan_root_for_row(conn, r)
        if info is not None:
            batch_ids.add(info[2])
            roots[info[2]] = info[0]
            if not r.get("restored_at"):
                unfinished.add(info[2])
    out = []
    first_error: OSError | None = None
    for b in sorted(batch_ids):
        # A fully restored batch whose manifest was cleaned up (cleanup_batch_dir) stays gone.
        try:
            if b not in unfinished:
                if not os.path.isdir(long_path(roots[b])):
                    continue
                _safe_batch_dir(roots[b], settings, b, create=False)
                if read_manifest(quarantine_root(roots[b], settings), b) is None:
                    continue
            p = write_manifest(conn, b, settings)
        except OSError as e:  # one unsafe batch must not stop the others
            first_error = first_error or e
            continue
        if p is not None:
            out.append(p)
    if first_error is not None:
        raise first_error
    return out


def rebuild_from_manifests(quarantine_root_path: Path) -> list[ManifestEntryReport]:
    """Read every ``<quarantine_root>/<batch>/manifest.json`` and report each entry's state.

    Reads only; never changes the disk or a database. Entries whose path is outside the
    quarantine root are flagged ``outside_quarantine`` and their files are never opened.
    """
    qroot = Path(quarantine_root_path)
    reports: list[ManifestEntryReport] = []
    if not qroot.is_dir():
        return reports
    for bdir in sorted(p for p in qroot.iterdir() if p.is_dir()):
        data = None
        for name in (MANIFEST_NAME, MANIFEST_FALLBACK_NAME):
            data = _read_manifest_file(bdir / name)
            if data is not None:
                break
        if data is None:
            continue
        for e in data["entries"]:
            if not isinstance(e, dict):
                continue
            qp = str(e.get("quarantine_path", ""))
            state = str(e.get("state", "active"))
            sha = e.get("sha256")
            if state in ("restored", "purged"):
                status = state
            elif not qp or not _lexically_within(qp, qroot):
                status = "outside_quarantine"
            elif not os.path.isfile(long_path(qp)):
                status = "missing"
            else:
                try:
                    ok = (not sha) or sha256_file(Path(qp)) == sha
                except OSError:
                    ok = False
                status = "ok" if ok else "hash_mismatch"
            reports.append(
                ManifestEntryReport(
                    batch_dir=str(bdir),
                    original_path=str(e.get("original_path", "")),
                    quarantine_path=qp,
                    size=int(e.get("size") or 0),
                    sha256=sha,
                    state=state,
                    status=status,
                )
            )
    return reports


def _prune_empty_dirs(start: Path, stop_at: Path) -> None:
    """rmdir empty directories from ``start`` upward, never ``stop_at`` itself or above."""
    cur = start
    while _lexically_within(cur, stop_at):
        try:
            os.rmdir(long_path(cur))
        except OSError:
            return
        cur = cur.parent


def cleanup_batch_dir(conn: Any, batch_id: int, settings: Any) -> bool:
    """Bring a batch's manifest up to date and tidy the quarantine folder once it is finished.

    The caller must hold ``MUTATION_LOCK`` (as for ``write_manifest``). Steps: rewrite the manifest
    first (so restored entries show as ``restored``); only if the on-disk manifest parses, matches
    the batch and lists *only* ``restored`` entries (any ``active``, ``purged`` or unknown state
    keeps it), and the batch folder holds nothing but our own manifest file(s) and empty folders,
    delete the manifest file(s) and ``os.rmdir`` (never recursive) the empty folders bottom-up, the
    batch folder, then the quarantine root if it is empty. Returns True if the manifest was removed.
    """
    # Containment first: nothing is written (or created) unless the folders are verified.
    pre_batch = repo.get_batch(conn, batch_id)
    pre_scan = repo.get_scan(conn, pre_batch["scan_id"]) if pre_batch else None
    if pre_scan is not None:
        try:
            _safe_batch_dir(Path(pre_scan["root_path"]), settings, batch_id, create=False)
        except OSError:
            return False
    target = write_manifest(conn, batch_id, settings)
    if target is None:
        return False
    data = _read_manifest_file(target)
    if data is None or data.get("batch_id") != batch_id:
        return False
    entries = [e for e in data["entries"]]
    if any(not isinstance(e, dict) or e.get("state") != "restored" for e in entries):
        return False

    batch = repo.get_batch(conn, batch_id)
    scan = repo.get_scan(conn, batch["scan_id"]) if batch else None
    if scan is None:
        return False
    root = Path(scan["root_path"])
    qroot = quarantine_root(root, settings)
    bdir = qroot / str(batch_id)
    if not _lexically_within(qroot, root) or not _lexically_within(bdir, qroot):
        return False
    try:
        if _is_link_or_reparse(qroot) or _is_link_or_reparse(bdir):
            return False
    except OSError:
        return False

    # Quarantine paths that belong to user files (never treated as a manifest, never deleted).
    held = {_clean(e["quarantine_path"]) for e in entries if "quarantine_path" in e}
    for r in repo.list_quarantine(conn):
        held.add(_clean(r["quarantine_path"]))

    manifests: list[Path] = []
    dirs: list[Path] = []  # discovery order: parents before children
    stack = [bdir]
    try:
        while stack:
            d = stack.pop()
            with os.scandir(long_path(d)) as it:
                for ent in it:
                    p = d / ent.name
                    if ent.is_symlink() or _is_link_or_reparse(p):
                        return False
                    if ent.is_dir(follow_symlinks=False):
                        dirs.append(p)
                        stack.append(p)
                    elif (
                        d == bdir
                        and ent.name in (MANIFEST_NAME, MANIFEST_FALLBACK_NAME)
                        and _clean(p) not in held
                    ):
                        m = _read_manifest_file(p)
                        if m is None or m.get("batch_id") != batch_id:
                            return False
                        manifests.append(p)
                    else:
                        return False  # a user file, stray partial file or anything else
    except OSError:
        return False
    if not manifests:
        return False

    for m in manifests:
        try:
            os.remove(long_path(m))
        except FileNotFoundError:
            pass
        except OSError:
            return False
    try:
        for d in reversed(dirs):
            _rmdir_if_empty(d)
        _rmdir_if_empty(bdir)
        _rmdir_if_empty(qroot)
    except OSError:
        pass  # leave what remains; the manifest is already gone and every entry was restored
    return True


def _rmdir_if_empty(path: Path) -> None:
    try:
        os.rmdir(long_path(path))
    except FileNotFoundError:
        pass


class _Lock:
    def __enter__(self) -> None:
        if not MUTATION_LOCK.acquire(blocking=False):
            raise BatchAlreadyRunning("another mutating operation is running")

    def __exit__(self, *exc: object) -> None:
        MUTATION_LOCK.release()


# ---------------------------------------------------------------------------- quarantine


def quarantine_group(
    conn: Any,
    batch_id: int,
    requests: list[ActionRequest],
    probe: FsProbe,
    settings: Any,
    proposal_ids: list[int | None] | None = None,
) -> list[MoveResult]:
    """Quarantine a group (all members, or none). Writes quarantine rows and the manifest.

    Every request must be a ``quarantine`` op whose destination is inside
    ``<root>/<quarantine_dir>/<batch_id>``; the request's ``ExtFilter`` is enforced by the guard
    (``EXTENSION_NOT_SELECTED`` / ``BUNDLE_PARTIAL_SELECTION``).
    """
    for r in requests:
        if r.op is not JournalOp.QUARANTINE or r.dst is None:
            raise ValueError("quarantine_group needs quarantine requests with a destination")
        bdir = quarantine_root(r.root, settings) / str(batch_id)
        if not _lexically_within(r.dst, bdir):
            raise ValueError(f"quarantine destination is outside {bdir}")
    with _Lock():
        results = move_group(conn, batch_id, requests, probe, settings, proposal_ids)
        for r, res in zip(requests, results, strict=True):
            if res.ok:
                assert r.dst is not None
                jrow = repo.get_journal(conn, res.journal_id) or {}
                repo.insert_quarantine(
                    conn, res.journal_id, str(r.src), str(r.dst), r.size, jrow.get("sha256")
                )
        if any(res.ok for res in results):
            write_manifest(conn, batch_id, settings)
        return results


# ---------------------------------------------------------------------------- restore


def restore(
    conn: Any,
    ids: list[int],
    settings: Any,
    probe: FsProbe | None = None,
) -> list[QuarantineOpResult]:
    """Return quarantined files to their original paths (verified move; never overwrites)."""
    probe = probe or RealFsProbe()
    with _Lock():
        return _restore_locked(conn, list(ids), settings, probe)


def _restore_locked(
    conn: Any, ids: list[int], settings: Any, probe: FsProbe
) -> list[QuarantineOpResult]:
    results: list[QuarantineOpResult] = []
    batches: dict[int, int] = {}  # scan id -> restore batch id
    touched: set[int] = set()
    for qid in ids:
        res, orig_batch = _restore_one(conn, qid, settings, probe, batches)
        results.append(res)
        if res.ok and orig_batch is not None:
            touched.add(orig_batch)
    for b in touched:
        with contextlib.suppress(OSError):
            cleanup_batch_dir(conn, b, settings)
    for bid in batches.values():
        ok = all(r.ok for r in results)
        repo.update_batch(
            conn, bid, status="completed" if ok else "partial", finished_at=repo.utcnow()
        )
    return results


def _restore_one(
    conn: Any, qid: int, settings: Any, probe: FsProbe, batches: dict[int, int]
) -> tuple[QuarantineOpResult, int | None]:
    def bad(msg: str, jid: int | None = None) -> tuple[QuarantineOpResult, int | None]:
        return QuarantineOpResult(qid, False, msg, jid), None

    row = repo.get_quarantine(conn, qid)
    if row is None:
        return bad("unknown quarantine id")
    if row["purged_at"]:
        return bad("already purged; the file no longer exists")
    if row["restored_at"]:
        return bad("already restored")
    info = _scan_root_for_row(conn, row)
    if info is None:
        return bad("the journal record for this quarantine entry is missing")
    root, scan_id, orig_batch = info
    qroot = quarantine_root(root, settings)
    qpath = Path(row["quarantine_path"])
    if not _lexically_within(qpath, qroot) or not probe.is_within(qpath, qroot):
        return bad("refused: quarantine path is outside the quarantine folder")
    try:
        st = probe.stat(qpath)
    except OSError as e:
        return bad(f"quarantined file is not readable: {e}")
    if row["sha256"]:
        try:
            if sha256_file(qpath) != row["sha256"]:
                return bad("refused: quarantined file no longer matches its recorded hash")
        except OSError as e:
            return bad(f"cannot hash quarantined file: {e}")
    orig = Path(row["original_path"])
    if probe.exists(orig):
        return bad("refused: the original path is occupied")

    if scan_id not in batches:
        batches[scan_id] = repo.create_batch(conn, scan_id, "restore")
    req = ActionRequest(
        op=JournalOp.RESTORE, src=qpath, dst=orig, root=root, size=st.st_size,
        expected_mtime_ns=st.st_mtime_ns, bundle_members=(), ext_filter=_ALL_FILTER,
        age_filter=AGE_FILTER_OFF,
    )
    res = move_one(
        conn, batches[scan_id], req, probe, settings, undo_of_journal_id=row["journal_id"]
    )
    if not res.ok:
        return bad(res.error or "restore failed", res.journal_id)
    repo.update_journal_state(conn, res.journal_id, JournalState.COMMITTED, reversible=0)
    repo.update_journal_state(conn, row["journal_id"], JournalState.UNDONE, reversible=0)
    repo.mark_quarantine_restored(conn, qid)
    _prune_empty_dirs(qpath.parent, qroot / str(orig_batch))
    return QuarantineOpResult(qid, True, None, res.journal_id), orig_batch


# ---------------------------------------------------------------------------- purge


def purge_phrase(n: int) -> str:
    return f"PURGE {n} FILES"


def purge(
    conn: Any,
    ids: list[int],
    confirm: str,
    settings: Any,
    probe: FsProbe | None = None,
) -> list[QuarantineOpResult]:
    """Permanently delete quarantined files. IRREVERSIBLE; never called automatically.

    ``confirm`` must equal ``PURGE <n> FILES`` exactly (n = number of ids), checked before
    anything else; otherwise ``PurgeConfirmationError`` is raised and nothing changes. Each file
    is re-hashed against its record and only deleted if it matches and is inside the quarantine
    root. A mismatch, tampered path or guard block fails that item only.
    """
    ids = list(ids)
    if len(set(ids)) != len(ids):
        raise PurgeConfirmationError("duplicate quarantine ids")
    if not isinstance(confirm, str) or confirm != purge_phrase(len(ids)):
        raise PurgeConfirmationError(
            f"confirmation phrase must be exactly {purge_phrase(len(ids))!r}"
        )
    if not ids:
        return []
    probe = probe or RealFsProbe()
    with _Lock():
        results: list[QuarantineOpResult] = []
        batches: dict[int, int] = {}
        touched: set[int] = set()
        for qid in ids:
            res, orig_batch = _purge_one(conn, qid, settings, probe, batches)
            results.append(res)
            if res.ok and orig_batch is not None:
                touched.add(orig_batch)
        for b in touched:
            with contextlib.suppress(OSError):
                write_manifest(conn, b, settings)
        all_ok = all(r.ok for r in results)
        for bid in batches.values():
            repo.update_batch(
                conn, bid, status="completed" if all_ok else "partial", finished_at=repo.utcnow()
            )
        return results


def _purge_one(
    conn: Any, qid: int, settings: Any, probe: FsProbe, batches: dict[int, int]
) -> tuple[QuarantineOpResult, int | None]:
    def bad(msg: str, jid: int | None = None) -> tuple[QuarantineOpResult, int | None]:
        return QuarantineOpResult(qid, False, msg, jid), None

    row = repo.get_quarantine(conn, qid)
    if row is None:
        return bad("unknown quarantine id")
    if row["purged_at"]:
        return bad("already purged")
    if row["restored_at"]:
        return bad("already restored; nothing to purge")
    info = _scan_root_for_row(conn, row)
    if info is None:
        return bad("the journal record for this quarantine entry is missing")
    root, scan_id, orig_batch = info
    qroot = quarantine_root(root, settings)
    qpath = Path(row["quarantine_path"])
    # Path confinement first: a tampered row must never lead to a hash or a delete elsewhere.
    if not _lexically_within(qpath, qroot) or not probe.is_within(qpath, qroot):
        return bad("refused: quarantine path is outside the quarantine folder")
    if not row["sha256"]:
        return bad("refused: no recorded hash to verify against")
    try:
        st = probe.stat(qpath)
    except OSError as e:
        return bad(f"quarantined file is not readable: {e}")
    req = ActionRequest(
        op=JournalOp.PURGE, src=qpath, dst=None, root=root, size=st.st_size,
        expected_mtime_ns=st.st_mtime_ns, bundle_members=(), ext_filter=_ALL_FILTER,
        age_filter=AGE_FILTER_OFF,
    )
    verdict = evaluate(req, probe, settings)
    if not verdict.allowed:
        return bad(str(GuardBlocked(verdict)))
    try:
        if sha256_file(qpath) != row["sha256"]:
            return bad("refused: file no longer matches its recorded hash")
    except OSError as e:
        return bad(f"cannot hash file: {e}")

    if scan_id not in batches:
        batches[scan_id] = repo.create_batch(conn, scan_id, "purge")
    jid = repo.insert_journal(
        conn, batches[scan_id], JournalOp.PURGE, str(qpath), str(qpath), size=st.st_size,
        sha256=row["sha256"], src_mtime_ns=st.st_mtime_ns, undo_of_journal_id=None,
    )
    try:
        mover._force_remove(qpath)
    except OSError as e:
        repo.update_journal_state(conn, jid, JournalState.FAILED, error=f"delete failed: {e}")
        return bad(f"delete failed: {e}", jid)
    repo.update_journal_state(conn, jid, JournalState.COMMITTED, reversible=0)
    repo.mark_quarantine_purged(conn, qid, jid)
    _prune_empty_dirs(qpath.parent, qroot / str(orig_batch))
    return QuarantineOpResult(qid, True, None, jid), orig_batch
