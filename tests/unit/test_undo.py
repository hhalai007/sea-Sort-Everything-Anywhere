"""Undo tests. Tmp directories only."""

from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

import pytest

from filesorter.config import Settings
from filesorter.db import repo
from filesorter.db.connection import connect
from filesorter.models import ExtFilter, ExtFilterMode, JournalOp, JournalState
from filesorter.ops import mover
from filesorter.ops.batch import run_batch
from filesorter.ops.undo import UndoError, undo_batch, undo_entry

OLD = time.time() - 3 * 24 * 3600
ALL = ExtFilter(ExtFilterMode.ALL)


def snapshot(root: Path) -> dict[str, tuple[str, int]]:
    out = {}
    for p in sorted(root.rglob("*")):
        rel = str(p.relative_to(root))
        if p.is_dir():
            out[rel + "/"] = ("", 0)
        else:
            out[rel] = (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
    return out


class Env:
    def __init__(self, tmp_path, tree, names, ext_filter=ALL, action="move"):
        self.root, self.paths = tree(
            {n: {"content": f"content of {n}" * 50, "mtime": OLD} for n in names}
        )
        (tmp_path / "db").mkdir()
        self.conn = connect(tmp_path / "db" / "t.db")
        self.scan_id = repo.create_scan(self.conn, str(self.root), ext_filter)
        self.settings = Settings()
        for n in names:
            p = self.paths[n]
            st = p.stat()
            repo.insert_files(self.conn, self.scan_id, [repo.NewFile(
                rel_path=n, abs_path=str(p), name=n, ext=p.suffix, size=st.st_size,
                mtime_ns=st.st_mtime_ns)])
        for f in repo.list_files(self.conn, self.scan_id):
            pid = repo.insert_proposal(
                self.conn, self.scan_id, f.id, str(f.id), action, "Cat",
                f"_Sorted/Cat/{f.name}" if action == "move" else None, 0.9, "classifier:rules")
            repo.update_proposal(self.conn, pid, user_status="approved")

    def run(self):
        res = run_batch(self.conn, self.scan_id, self.settings)
        return res.batch_id

    def dst(self, n):
        return self.root / "_Sorted" / "Cat" / n


@pytest.fixture
def mk(tmp_path, tree):
    return lambda names, **kw: Env(tmp_path, tree, names, **kw)


def test_move_then_undo_restores_exact_tree(mk):
    env = mk(["a.pdf", "b.txt"])
    before = snapshot(env.root)
    bid = env.run()
    assert snapshot(env.root) != before
    assert env.dst("a.pdf").exists()
    res = undo_batch(env.conn, bid, env.settings)
    assert res.undone == 2 and res.failed == 0
    assert snapshot(env.root) == before  # incl. hashes, mtimes; _Sorted removed
    assert not (env.root / "_Sorted").exists()
    assert res.dirs_removed == 2  # _Sorted and _Sorted/Cat
    ub = repo.get_batch(env.conn, res.batch_id)
    assert ub["kind"] == "undo" and ub["undo_of_batch_id"] == bid and ub["status"] == "completed"
    rows = repo.list_journal(env.conn, bid)
    assert {r["state"] for r in rows} == {JournalState.UNDONE.value}


def test_undo_twice_is_clear_error_and_noop(mk):
    env = mk(["a.pdf"])
    bid = env.run()
    undo_batch(env.conn, bid, env.settings)
    before = snapshot(env.root)
    with pytest.raises(UndoError, match="already undone"):
        undo_batch(env.conn, bid, env.settings)
    move_row = next(r for r in repo.list_journal(env.conn, bid) if r["op"] == "move")
    with pytest.raises(UndoError, match="already undone"):
        undo_entry(env.conn, move_row["id"], env.settings)
    assert snapshot(env.root) == before


def test_refuses_when_moved_file_modified(mk):
    env = mk(["a.pdf"])
    bid = env.run()
    env.dst("a.pdf").write_bytes(b"changed")
    before = snapshot(env.root)
    res = undo_batch(env.conn, bid, env.settings)
    assert res.undone == 0 and res.failed == 1
    assert "modified" in next(iter(res.errors.values()))
    assert snapshot(env.root) == before
    assert not env.paths["a.pdf"].exists()
    assert repo.get_batch(env.conn, res.batch_id)["status"] == "failed"
    move_row = next(r for r in repo.list_journal(env.conn, bid) if r["op"] == "move")
    assert move_row["state"] == "committed"


def test_refuses_when_original_path_occupied(mk):
    env = mk(["a.pdf"])
    bid = env.run()
    env.paths["a.pdf"].write_bytes(b"someone else's file")
    before = snapshot(env.root)
    res = undo_batch(env.conn, bid, env.settings)
    assert res.failed == 1 and "occupied" in next(iter(res.errors.values()))
    assert snapshot(env.root) == before
    assert env.paths["a.pdf"].read_bytes() == b"someone else's file"


def test_does_not_remove_non_empty_created_dir(mk):
    env = mk(["a.pdf"])
    bid = env.run()
    stranger = env.root / "_Sorted" / "Cat" / "user-added.txt"
    stranger.write_text("keep me")
    res = undo_batch(env.conn, bid, env.settings)
    assert res.undone == 1 and res.dirs_removed == 0
    assert stranger.read_text() == "keep me"
    assert env.paths["a.pdf"].exists()
    mkrows = [r for r in repo.list_journal(env.conn, bid) if r["op"] == "mkdir"]
    assert all(r["state"] == "committed" for r in mkrows)


def test_undo_single_entry_leaves_other_entries(mk):
    env = mk(["a.pdf", "b.pdf"])
    bid = env.run()
    rows = {Path(r["dst_path"]).name: r for r in repo.list_journal(env.conn, bid)
            if r["op"] == "move"}
    res = undo_entry(env.conn, rows["a.pdf"]["id"], env.settings)
    assert res.undone == 1 and res.dirs_removed == 0  # b.pdf still lives there
    assert env.paths["a.pdf"].exists() and not env.dst("a.pdf").exists()
    assert env.dst("b.pdf").exists()
    # undone entry's journal link
    new_rows = repo.list_journal(env.conn, res.batch_id)
    assert new_rows[0]["op"] == JournalOp.UNDO_MOVE.value
    assert new_rows[0]["undo_of_journal_id"] == rows["a.pdf"]["id"]
    # the rest of the batch can still be undone, removing the dirs at the end
    res2 = undo_batch(env.conn, bid, env.settings)
    assert res2.undone == 1 and res2.dirs_removed > 0
    assert not (env.root / "_Sorted").exists()


def test_purge_row_not_reversible(mk):
    env = mk(["a.pdf"])
    bid = env.run()
    jid = repo.insert_journal(env.conn, bid, JournalOp.PURGE, "x", "x", sha256="ab")
    repo.update_journal_state(env.conn, jid, JournalState.COMMITTED, reversible=0)
    with pytest.raises(UndoError, match="irreversible"):
        undo_entry(env.conn, jid, env.settings)
    # a batch undo skips it and still undoes the move
    res = undo_batch(env.conn, bid, env.settings)
    assert res.undone == 1
    assert repo.get_journal(env.conn, jid)["state"] == "committed"


def test_unknown_ids_and_undo_batches(mk):
    env = mk(["a.pdf"])
    with pytest.raises(UndoError, match="not found"):
        undo_entry(env.conn, 9999, env.settings)
    with pytest.raises(UndoError, match="not found"):
        undo_batch(env.conn, 9999, env.settings)
    bid = env.run()
    res = undo_batch(env.conn, bid, env.settings)
    with pytest.raises(UndoError, match="cannot be undone"):
        undo_batch(env.conn, res.batch_id, env.settings)


def test_needs_attention_rows_are_skipped(mk):
    env = mk(["a.pdf", "b.pdf"])
    bid = env.run()
    rows = [r for r in repo.list_journal(env.conn, bid) if r["op"] == "move"]
    repo.update_journal_state(
        env.conn, rows[0]["id"], JournalState.COMMITTED, error="needs_attention: test"
    )
    res = undo_batch(env.conn, bid, env.settings)
    assert res.undone == 1 and res.skipped == 1
    assert "needs_attention" in res.errors[rows[0]["id"]]
    assert env.dst(Path(rows[0]["dst_path"]).name).exists()


def test_undo_succeeds_with_pdf_only_scan_filter(mk):
    flt = ExtFilter(ExtFilterMode.ALLOW, frozenset({".pdf"}))
    env = mk(["a.pdf"], ext_filter=flt)
    before = snapshot(env.root)
    bid = env.run()
    assert env.dst("a.pdf").exists()
    res = undo_batch(env.conn, bid, env.settings)
    assert res.undone == 1 and snapshot(env.root) == before


def test_undo_of_quarantine_restores_and_marks_row(mk):
    env = mk(["dup.txt"], action="quarantine")
    before = snapshot(env.root)
    bid = env.run()
    assert not env.paths["dup.txt"].exists()
    qs = repo.list_quarantine(env.conn, "active")
    assert len(qs) == 1
    res = undo_batch(env.conn, bid, env.settings)
    assert res.undone == 1 and res.failed == 0
    assert snapshot(env.root) == before
    assert repo.list_quarantine(env.conn, "active") == []
    assert len(repo.list_quarantine(env.conn, "restored")) == 1
    urow = repo.list_journal(env.conn, res.batch_id)[-1]
    assert urow["op"] == JournalOp.RESTORE.value or any(
        r["op"] == "restore" for r in repo.list_journal(env.conn, res.batch_id))


def test_undo_requires_free_mutation_lock(mk):
    env = mk(["a.pdf"])
    bid = env.run()
    assert mover.MUTATION_LOCK.acquire(blocking=False)
    try:
        with pytest.raises(mover.BatchAlreadyRunning):
            undo_batch(env.conn, bid, env.settings)
    finally:
        mover.MUTATION_LOCK.release()
    assert env.dst("a.pdf").exists()
    # lock is released by undo itself afterwards
    undo_batch(env.conn, bid, env.settings)
    assert not mover.MUTATION_LOCK.locked()


def test_undo_when_original_dir_was_deleted_recreates_it(tmp_path, tree):
    env = Env(tmp_path, tree, ["a.pdf"])
    # original lives in a subfolder that is later removed
    sub = env.root / "sub"
    sub.mkdir()
    moved = sub / "c.pdf"
    moved.write_bytes(b"z" * 100)
    os.utime(moved, (OLD, OLD))
    st = moved.stat()
    repo.insert_files(env.conn, env.scan_id, [repo.NewFile(
        rel_path="sub/c.pdf", abs_path=str(moved), name="c.pdf", ext=".pdf", size=st.st_size,
        mtime_ns=st.st_mtime_ns)])
    for f in repo.list_files(env.conn, env.scan_id):
        if f.name == "c.pdf":
            pid = repo.insert_proposal(env.conn, env.scan_id, f.id, str(f.id), "move", "Cat",
                                       "_Sorted/Cat/c.pdf", 0.9, "classifier:rules")
            repo.update_proposal(env.conn, pid, user_status="approved")
    bid = env.run()
    sub.rmdir()
    res = undo_batch(env.conn, bid, env.settings)
    assert res.failed == 0 and moved.read_bytes() == b"z" * 100


# ---- quarantine cleanup after undo (plan 03, B3) -----------------------------------------


def _mixed(mk, move, quar):
    """One batch that moves ``move`` files and quarantines ``quar`` files (one in a subdir)."""
    env = mk(list(move) + list(quar))
    env.conn.execute("UPDATE proposals SET action = 'quarantine', dest_rel_path = NULL "
                     "WHERE file_id IN (SELECT id FROM files WHERE name IN (%s))"
                     % ",".join("?" * len(quar)), tuple(quar))
    return env


def _manifest_states(env, bid):
    from filesorter.ops import quarantine as q

    man = q.read_manifest(env.root / env.settings.quarantine_dir, bid)
    return None if man is None else {
        Path(e["original_path"]).name: e["state"] for e in man["entries"]
    }


def test_batch_undo_removes_quarantine_folder_completely(mk):
    env = _mixed(mk, ["m.pdf"], ["q1.txt", "sub/q2.txt"])
    before = snapshot(env.root)
    bid = env.run()
    from filesorter.ops import quarantine as q

    q.sync_manifests(env.conn, env.settings)  # what the API does after a batch
    qroot = env.root / env.settings.quarantine_dir
    assert (qroot / str(bid) / "manifest.json").exists()
    res = undo_batch(env.conn, bid, env.settings)
    assert res.undone == 3 and res.failed == 0 and res.errors == {}
    assert not qroot.exists()
    q.sync_manifests(env.conn, env.settings)  # the API syncs after undo: must not resurrect it
    assert not qroot.exists()
    assert snapshot(env.root) == before
    rows = repo.list_journal(env.conn, bid)
    assert {r["state"] for r in rows} == {JournalState.UNDONE.value}
    assert [r for r in rows if r["op"] == "mkdir"]


def test_partial_undo_keeps_manifest_with_mixed_states(mk):
    env = _mixed(mk, [], ["q1.txt", "q2.txt"])
    bid = env.run()
    env.paths["q1.txt"].write_text("someone else")  # occupies one original path
    res = undo_batch(env.conn, bid, env.settings)
    assert res.undone == 1 and res.failed == 1
    assert _manifest_states(env, bid) == {"q1.txt": "active", "q2.txt": "restored"}
    (active,) = repo.list_quarantine(env.conn, "active")
    assert Path(active["quarantine_path"]).read_text().startswith("content of q1")
    assert env.paths["q1.txt"].read_text() == "someone else"
    assert env.paths["q2.txt"].exists()


def test_undo_entry_cleans_only_when_last_quarantine_row(mk):
    env = _mixed(mk, [], ["q1.txt", "q2.txt"])
    bid = env.run()
    qroot = env.root / env.settings.quarantine_dir
    rows = {Path(r["src_path"]).name: r for r in repo.list_journal(env.conn, bid)
            if r["op"] == "quarantine"}
    res = undo_entry(env.conn, rows["q1.txt"]["id"], env.settings)
    assert res.undone == 1 and res.errors == {}
    assert _manifest_states(env, bid) == {"q1.txt": "restored", "q2.txt": "active"}
    assert (qroot / str(bid) / "q2.txt").exists()
    undo_entry(env.conn, rows["q2.txt"]["id"], env.settings)
    assert not qroot.exists()
    assert env.paths["q1.txt"].exists() and env.paths["q2.txt"].exists()


def test_undo_entry_single_quarantine_row_removes_manifest_and_batch_dir(mk):
    env = _mixed(mk, [], ["q1.txt"])
    bid = env.run()
    qroot = env.root / env.settings.quarantine_dir
    (row,) = [r for r in repo.list_journal(env.conn, bid) if r["op"] == "quarantine"]
    undo_entry(env.conn, row["id"], env.settings)
    assert not (qroot / str(bid)).exists() and not qroot.exists()
