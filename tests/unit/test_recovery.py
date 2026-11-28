"""Crash-injection and recovery tests. Tmp directories only."""

from __future__ import annotations

import hashlib
import time
from pathlib import Path

import pytest

from filesorter.config import Settings
from filesorter.db import repo
from filesorter.db.connection import connect
from filesorter.models import BundleKind, ExtFilter, ExtFilterMode
from filesorter.ops import mover
from filesorter.ops.batch import run_batch
from filesorter.ops.recovery import recover

OLD = time.time() - 3 * 24 * 3600
ALL = ExtFilter(ExtFilterMode.ALL)


class SimulatedCrash(BaseException):
    """Not an Exception: normal error handling (and cleanup) must not run, like a real crash."""


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


class Env:
    def __init__(self, tmp_path, tree, names, group=False):
        self.root, self.paths = tree(
            {n: {"content": f"content of {n}" * 50, "mtime": OLD} for n in names}
        )
        (tmp_path / "db").mkdir()
        self.db_path = tmp_path / "db" / "t.db"
        self.conn = connect(self.db_path)
        self.scan_id = repo.create_scan(self.conn, str(self.root), ALL)
        self.settings = Settings()
        self.hashes = {n: sha(self.paths[n]) for n in names}
        bid = repo.insert_bundle(self.conn, self.scan_id, BundleKind.SIDECAR, names[0]) \
            if group else None
        self.pids = {}
        for n in names:
            p = self.paths[n]
            st = p.stat()
            repo.insert_files(self.conn, self.scan_id, [repo.NewFile(
                rel_path=n, abs_path=str(p), name=n, ext=p.suffix, size=st.st_size,
                mtime_ns=st.st_mtime_ns, bundle_id=bid)])
        for f in repo.list_files(self.conn, self.scan_id):
            pid = repo.insert_proposal(
                self.conn, self.scan_id, f.id, "g" if group else str(f.id), "move", "Cat",
                f"_Sorted/Cat/{f.name}", 0.9, "classifier:rules")
            repo.update_proposal(self.conn, pid, user_status="approved")
            self.pids[f.name] = pid

    def dst(self, n):
        return self.root / "_Sorted" / "Cat" / n

    def reconnect(self):
        self.conn.close()
        self.conn = connect(self.db_path)
        return self.conn

    def assert_exactly_once(self, n, where):
        src, dst = self.paths[n], self.dst(n)
        assert src.exists() != dst.exists(), f"{n}: must exist exactly once"
        f = src if src.exists() else dst
        assert f == where
        assert sha(f) == self.hashes[n]

    def leftovers(self):
        return [p for p in self.root.rglob("*") if ".fsort-partial-" in p.name]


@pytest.fixture
def mk(tmp_path, tree):
    def make(names, group=False):
        return Env(tmp_path, tree, names, group)

    return make


def crash_at(monkeypatch, point, nth=1):
    count = {"n": 0}

    def hook(name):
        if name == point:
            count["n"] += 1
            if count["n"] == nth:
                raise SimulatedCrash(point)

    monkeypatch.setattr(mover, "_checkpoint", hook)
    # a real power cut cannot run the mover's in-process rollback handler
    monkeypatch.setattr(mover, "rollback_committed_row", lambda *a, **k: None)


def file_row(conn, batch_id=1):
    return [r for r in repo.list_journal(conn, batch_id) if r["op"] == "move"]


EARLY = ["planned", "copying", "dirs_created", "copied", "verified", "renamed"]


@pytest.mark.parametrize("point", EARLY)
def test_crash_before_source_delete_rolls_back(mk, monkeypatch, point):
    e = mk(["a.pdf"])
    crash_at(monkeypatch, point)
    with pytest.raises(SimulatedCrash):
        run_batch(e.conn, e.scan_id, e.settings)
    monkeypatch.undo()
    conn = e.reconnect()
    assert repo.incomplete_journal_rows(conn)  # the crash left work to repair
    report = recover(conn, e.settings)
    e.assert_exactly_once("a.pdf", e.paths["a.pdf"])
    assert e.leftovers() == []
    assert repo.incomplete_journal_rows(conn) == []
    assert file_row(conn)[0]["state"] == "rolled_back"
    assert repo.get_proposal(conn, e.pids["a.pdf"])["user_status"] == "failed"
    assert report.needs_attention == 0
    assert repo.get_batch(conn, 1)["status"] == "failed"


def test_crash_after_source_delete_is_committed(mk, monkeypatch):
    e = mk(["a.pdf"])
    crash_at(monkeypatch, "source_deleted")
    with pytest.raises(SimulatedCrash):
        run_batch(e.conn, e.scan_id, e.settings)
    monkeypatch.undo()
    conn = e.reconnect()
    assert file_row(conn)[0]["state"] == "verified"
    recover(conn, e.settings)
    e.assert_exactly_once("a.pdf", e.dst("a.pdf"))
    row = file_row(conn)[0]
    assert row["state"] == "committed" and row["reversible"] == 1
    assert repo.get_proposal(conn, e.pids["a.pdf"])["user_status"] == "executed"
    assert repo.get_batch(conn, 1)["status"] == "partial"


def test_partial_temp_file_is_removed(mk, monkeypatch):
    e = mk(["a.pdf"])
    crash_at(monkeypatch, "copying")
    with pytest.raises(SimulatedCrash):
        run_batch(e.conn, e.scan_id, e.settings)
    monkeypatch.undo()
    conn = e.reconnect()
    row = file_row(conn)[0]
    temp = Path(row["temp_path"])
    temp.parent.mkdir(parents=True, exist_ok=True)
    temp.write_bytes(b"half a file")
    recover(conn, e.settings)
    assert not temp.exists()
    e.assert_exactly_once("a.pdf", e.paths["a.pdf"])


def test_recovery_is_idempotent(mk, monkeypatch):
    e = mk(["a.pdf"])
    crash_at(monkeypatch, "verified")
    with pytest.raises(SimulatedCrash):
        run_batch(e.conn, e.scan_id, e.settings)
    monkeypatch.undo()
    conn = e.reconnect()
    r1 = recover(conn, e.settings)
    r2 = recover(conn, e.settings)
    assert r1.rolled_back == 1 and r2.rolled_back == 0 and r2.details == []
    e.assert_exactly_once("a.pdf", e.paths["a.pdf"])


def test_modified_destination_is_never_deleted(mk, monkeypatch):
    e = mk(["a.pdf"])
    crash_at(monkeypatch, "renamed")  # source AND destination both exist
    with pytest.raises(SimulatedCrash):
        run_batch(e.conn, e.scan_id, e.settings)
    monkeypatch.undo()
    e.dst("a.pdf").write_text("user edited this")
    conn = e.reconnect()
    report = recover(conn, e.settings)
    assert e.dst("a.pdf").read_text() == "user edited this"
    assert sha(e.paths["a.pdf"]) == e.hashes["a.pdf"]
    row = file_row(conn)[0]
    assert row["state"] == "failed" and row["error"].startswith("needs_attention")
    assert report.needs_attention == 1


def test_source_gone_and_destination_modified_is_attention(mk, monkeypatch):
    e = mk(["a.pdf"])
    crash_at(monkeypatch, "source_deleted")
    with pytest.raises(SimulatedCrash):
        run_batch(e.conn, e.scan_id, e.settings)
    monkeypatch.undo()
    e.dst("a.pdf").write_text("changed")
    conn = e.reconnect()
    recover(conn, e.settings)
    assert e.dst("a.pdf").read_text() == "changed"
    assert file_row(conn)[0]["error"].startswith("needs_attention")


def test_early_state_with_missing_source_keeps_everything(mk, monkeypatch):
    e = mk(["a.pdf"])
    crash_at(monkeypatch, "copied")
    with pytest.raises(SimulatedCrash):
        run_batch(e.conn, e.scan_id, e.settings)
    monkeypatch.undo()
    temp = Path(file_row(e.conn)[0]["temp_path"])
    assert temp.exists()
    e.paths["a.pdf"].unlink()  # abnormal: the temp copy is now the only copy
    conn = e.reconnect()
    recover(conn, e.settings)
    assert temp.exists()
    assert file_row(conn)[0]["error"].startswith("needs_attention")


def test_source_gone_temp_verified_finishes_rename(mk, monkeypatch):
    e = mk(["a.pdf"])
    crash_at(monkeypatch, "verified")
    with pytest.raises(SimulatedCrash):
        run_batch(e.conn, e.scan_id, e.settings)
    monkeypatch.undo()
    e.paths["a.pdf"].unlink()
    conn = e.reconnect()
    recover(conn, e.settings)
    assert sha(e.dst("a.pdf")) == e.hashes["a.pdf"]
    assert file_row(conn)[0]["state"] == "committed"
    assert e.leftovers() == []


def test_crash_mid_bundle_rolls_back_moved_members(mk, monkeypatch):
    e = mk(["a.pdf", "b.pdf"], group=True)
    crash_at(monkeypatch, "copying", nth=2)  # member 1 fully committed, member 2 mid-move
    with pytest.raises(SimulatedCrash):
        run_batch(e.conn, e.scan_id, e.settings)
    monkeypatch.undo()
    assert not e.paths["a.pdf"].exists()  # split right now
    conn = e.reconnect()
    report = recover(conn, e.settings)
    for n in ("a.pdf", "b.pdf"):
        e.assert_exactly_once(n, e.paths[n])
    assert e.leftovers() == []
    assert report.group_rollbacks == 1
    assert not (e.root / "_Sorted").exists()
    assert repo.incomplete_journal_rows(conn) == []
    assert all(repo.get_proposal(conn, p)["user_status"] == "failed" for p in e.pids.values())


def test_crash_on_last_bundle_member_after_delete_keeps_group_complete(mk, monkeypatch):
    e = mk(["a.pdf", "b.pdf"], group=True)
    crash_at(monkeypatch, "source_deleted", nth=2)
    with pytest.raises(SimulatedCrash):
        run_batch(e.conn, e.scan_id, e.settings)
    monkeypatch.undo()
    conn = e.reconnect()
    recover(conn, e.settings)
    for n in ("a.pdf", "b.pdf"):
        e.assert_exactly_once(n, e.dst(n))


def test_crash_between_member_commit_and_next_journal_insert_rolls_group_back(mk, monkeypatch):
    e = mk(["a.pdf", "b.pdf"], group=True)
    crash_at(monkeypatch, "never")  # installs the "no in-process rollback" crash model
    real_insert = repo.insert_journal
    moves = {"n": 0}

    def insert(conn, batch_id, op, *a, **k):
        if str(getattr(op, "value", op)) == "move":
            moves["n"] += 1
            if moves["n"] == 2:
                raise SimulatedCrash("before member 2 journal insert")
        return real_insert(conn, batch_id, op, *a, **k)

    monkeypatch.setattr(repo, "insert_journal", insert)
    with pytest.raises(SimulatedCrash):
        run_batch(e.conn, e.scan_id, e.settings)
    monkeypatch.undo()
    conn = e.reconnect()
    assert repo.incomplete_journal_rows(conn) == []  # nothing for the old logic to look at
    assert not e.paths["a.pdf"].exists() and e.paths["b.pdf"].exists()  # split right now
    report = recover(conn, e.settings)
    for n in ("a.pdf", "b.pdf"):
        e.assert_exactly_once(n, e.paths[n])
    assert report.group_rollbacks == 1
    assert e.leftovers() == []


def test_crash_during_group_rollback_undo_move_leaves_bundle_whole(mk, monkeypatch):
    from filesorter.fsutil.probe import RealFsProbe

    e = mk(["a.pdf", "b.pdf"], group=True)
    run_batch(e.conn, e.scan_id, e.settings)
    for n in ("a.pdf", "b.pdf"):
        e.assert_exactly_once(n, e.dst(n))
    repo.update_batch(e.conn, 1, status="running")  # as if the process died mid-rollback
    rows = [r for r in repo.committed_rows_for_batch(e.conn, 1) if r["op"] == "move"]
    last = max(rows, key=lambda r: r["id"])
    real_checkpoint = mover._checkpoint

    def hook(name):
        if name == "source_deleted":
            raise SimulatedCrash(name)
        real_checkpoint(name)

    monkeypatch.setattr(mover, "_checkpoint", hook)
    with pytest.raises(SimulatedCrash):
        mover.rollback_committed_row(e.conn, last, e.root, RealFsProbe(), e.settings)
    monkeypatch.undo()
    conn = e.reconnect()
    recover(conn, e.settings)
    for n in ("a.pdf", "b.pdf"):
        e.assert_exactly_once(n, e.paths[n])
    assert repo.incomplete_journal_rows(conn) == []
    assert not [r for r in repo.committed_rows_for_batch(conn, 1) if r["op"] == "move"]
    assert e.leftovers() == []


def test_running_scan_becomes_failed_interrupted(mk):
    e = mk(["a.pdf"])
    done = repo.create_scan(e.conn, str(e.root), ALL)
    repo.update_scan(e.conn, done, status="completed")
    recover(e.conn, e.settings)
    s = repo.get_scan(e.conn, e.scan_id)
    assert s["status"] == "failed" and s["finished_at"]
    assert '"interrupted"' in s["settings_snapshot_json"]
    assert repo.get_scan(e.conn, done)["status"] == "completed"
    r2 = recover(e.conn, e.settings)  # idempotent
    assert r2.details == []


def test_recovery_refused_while_batch_runs(mk):
    from filesorter.ops.mover import MUTATION_LOCK, BatchAlreadyRunning

    e = mk(["a.pdf"])
    assert MUTATION_LOCK.acquire(blocking=False)
    try:
        with pytest.raises(BatchAlreadyRunning):
            recover(e.conn, e.settings)
    finally:
        MUTATION_LOCK.release()


def test_recover_with_nothing_to_do(mk):
    e = mk(["a.pdf"])
    r = recover(e.conn, e.settings)
    assert (r.rolled_back, r.committed, r.needs_attention) == (0, 0, 0)
    assert e.paths["a.pdf"].exists()


def test_journal_state_survives_reconnect(mk, monkeypatch):
    e = mk(["a.pdf"])
    crash_at(monkeypatch, "copied")
    with pytest.raises(SimulatedCrash):
        run_batch(e.conn, e.scan_id, e.settings)
    monkeypatch.undo()
    conn = e.reconnect()
    assert file_row(conn)[0]["state"] == "copied"
