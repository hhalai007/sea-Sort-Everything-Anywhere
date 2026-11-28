"""Verified mover and batch runner tests. Tmp directories only."""

from __future__ import annotations

import hashlib
import os
import threading
import time
from pathlib import Path

import pytest
from tests.helpers.winfs import FILE_ATTRIBUTE_READONLY, hold_exclusive_lock, set_attributes

from filesorter.config import Settings
from filesorter.db import repo
from filesorter.db.connection import connect
from filesorter.fsutil import copying
from filesorter.models import (
    AGE_FILTER_OFF,
    BundleKind,
    ExtFilter,
    ExtFilterMode,
    GuardCode,
    GuardFinding,
    GuardStatus,
    JournalState,
    Verdict,
)
from filesorter.ops import mover
from filesorter.ops.batch import BATCH_LOCK, BatchAlreadyRunning, run_batch

OLD = time.time() - 3 * 24 * 3600
ALL = ExtFilter(ExtFilterMode.ALL)
PDF = ExtFilter(ExtFilterMode.ALLOW, frozenset({".pdf"}))


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


class Env:
    """A scan over a tmp tree with helpers to add files and approved proposals."""

    def __init__(self, tmp_path, tree, spec, ext_filter=ALL):
        self.root, self.paths = tree(spec)
        (tmp_path / "db").mkdir()
        self.db_path = tmp_path / "db" / "t.db"
        self.conn = connect(self.db_path)
        self.scan_id = repo.create_scan(self.conn, str(self.root), ext_filter)
        self.file_ids: dict[str, int] = {}
        self.settings = Settings()

    def add_files(self, rels, selected=True, bundle_id=None):
        for rel in rels:
            p = self.paths[rel]
            st = p.stat()
            repo.insert_files(self.conn, self.scan_id, [repo.NewFile(
                rel_path=rel, abs_path=str(p), name=p.name, ext=p.suffix.lower(),
                size=st.st_size, mtime_ns=st.st_mtime_ns, selected=selected,
                bundle_id=bundle_id,
            )])
        for f in repo.list_files(self.conn, self.scan_id):
            self.file_ids[f.rel_path] = f.id

    def bundle(self, anchor="a.pdf"):
        return repo.insert_bundle(self.conn, self.scan_id, BundleKind.SIDECAR, anchor)

    def propose(self, rel, dest, action="move", group_key=None, approve=True):
        fid = self.file_ids[rel]
        pid = repo.insert_proposal(
            self.conn, self.scan_id, fid, group_key or str(fid), action, "Cat", dest, 0.9,
            "classifier:rules",
        )
        if approve:
            repo.update_proposal(self.conn, pid, user_status="approved")
        return pid

    def status(self, pid):
        return repo.get_proposal(self.conn, pid)["user_status"]

    def journal(self, batch_id):
        return repo.list_journal(self.conn, batch_id)

    def leftovers(self):
        return [p for p in self.root.rglob("*") if ".fsort-partial-" in p.name]


@pytest.fixture
def env(tmp_path, tree):
    def make(spec, ext_filter=ALL):
        return Env(tmp_path, tree, spec, ext_filter)

    return make


def simple(env, content="hello world", name="a.pdf", **kw):
    e = env({name: {"content": content, "mtime": OLD}}, **kw)
    e.add_files([name])
    pid = e.propose(name, f"_Sorted/PDFs/{name}")
    return e, pid


def test_happy_path(env):
    e, pid = simple(env, "hello world" * 1000)
    src = e.paths["a.pdf"]
    digest, mtime = sha(src), src.stat().st_mtime_ns
    res = run_batch(e.conn, e.scan_id, e.settings)
    dst = e.root / "_Sorted" / "PDFs" / "a.pdf"
    assert res.executed == 1 and res.failed == 0
    assert not src.exists()
    assert sha(dst) == digest
    assert dst.stat().st_mtime_ns == mtime
    assert e.status(pid) == "executed"
    rows = e.journal(res.batch_id)
    mv = [r for r in rows if r["op"] == "move"][0]
    assert mv["state"] == "committed" and mv["reversible"] == 1 and mv["sha256"] == digest
    mk = [r for r in rows if r["op"] == "mkdir"]
    assert len(mk) == 2 and all(r["state"] == "committed" for r in mk)
    assert e.leftovers() == []
    assert repo.get_batch(e.conn, res.batch_id)["status"] == "completed"


def test_zero_byte_file(env):
    e, pid = simple(env, "")
    res = run_batch(e.conn, e.scan_id, e.settings)
    assert res.executed == 1
    assert (e.root / "_Sorted" / "PDFs" / "a.pdf").read_bytes() == b""


def test_readonly_source_is_moved_and_attribute_preserved(env):
    e, pid = simple(env, "ro")
    set_attributes(e.paths["a.pdf"], FILE_ATTRIBUTE_READONLY)
    e.conn.execute("UPDATE files SET mtime_ns = ?", (e.paths["a.pdf"].stat().st_mtime_ns,))
    res = run_batch(e.conn, e.scan_id, e.settings)
    assert res.executed == 1, res.errors
    dst = e.root / "_Sorted" / "PDFs" / "a.pdf"
    assert dst.read_bytes() == b"ro"
    assert not e.paths["a.pdf"].exists()
    set_attributes(dst, 0x80)  # let pytest clean up


def test_corruption_injection(env, monkeypatch):
    e, pid = simple(env, "payload" * 100)
    src = e.paths["a.pdf"]
    digest = sha(src)

    def bad_write(f, data):
        f.write(b"X" * len(data))

    monkeypatch.setattr(copying, "_write_chunk", bad_write)
    res = run_batch(e.conn, e.scan_id, e.settings)
    assert res.failed == 1 and res.executed == 0
    assert sha(src) == digest
    assert not (e.root / "_Sorted" / "PDFs" / "a.pdf").exists()
    assert e.leftovers() == []
    mv = [r for r in e.journal(res.batch_id) if r["op"] == "move"][0]
    assert mv["state"] == "failed" and "verification" in mv["error"]
    assert e.status(pid) == "failed"
    # empty dirs created for the failed move are removed again
    assert not (e.root / "_Sorted").exists()


def test_existing_destination_never_overwritten_guard(env):
    e, pid = simple(env)
    dst = e.root / "_Sorted" / "PDFs"
    dst.mkdir(parents=True)
    (dst / "a.pdf").write_text("precious")
    res = run_batch(e.conn, e.scan_id, e.settings)
    assert res.failed == 1
    assert (dst / "a.pdf").read_text() == "precious"
    assert e.paths["a.pdf"].exists()
    assert "DEST_EXISTS" in res.errors[pid]


def test_existing_destination_appearing_mid_move(env, monkeypatch):
    e, pid = simple(env)
    final = e.root / "_Sorted" / "PDFs" / "a.pdf"

    def hook(name):
        if name == "verified":
            final.write_text("raced in")

    monkeypatch.setattr(mover, "_checkpoint", hook)
    res = run_batch(e.conn, e.scan_id, e.settings)
    assert res.failed == 1
    assert final.read_text() == "raced in"
    assert e.paths["a.pdf"].exists()
    assert e.leftovers() == []
    assert "DEST_EXISTS" in res.errors[pid]


def test_locked_source_is_skipped(env):
    e, pid = simple(env)
    with hold_exclusive_lock(e.paths["a.pdf"]):
        res = run_batch(e.conn, e.scan_id, e.settings)
    assert res.failed == 1
    assert "LOCKED" in res.errors[pid]
    assert e.paths["a.pdf"].read_text() == "hello world"
    assert not (e.root / "_Sorted").exists()


def test_source_delete_failure_keeps_source_removes_copy(env, monkeypatch):
    e, pid = simple(env)

    def boom(path):
        raise PermissionError("denied")

    monkeypatch.setattr(mover, "_delete_source", boom)
    res = run_batch(e.conn, e.scan_id, e.settings)
    assert res.failed == 1
    assert e.paths["a.pdf"].read_text() == "hello world"
    assert not (e.root / "_Sorted" / "PDFs" / "a.pdf").exists()
    assert e.leftovers() == []
    mv = [r for r in e.journal(res.batch_id) if r["op"] == "move"][0]
    assert mv["state"] == JournalState.ROLLED_BACK.value


def test_source_changed_during_move_removes_copy(env, monkeypatch):
    e, pid = simple(env)
    src = e.paths["a.pdf"]

    def hook(name):
        if name == "renamed":
            os.utime(src, ns=(1, 1))  # same size, different mtime

    monkeypatch.setattr(mover, "_checkpoint", hook)
    res = run_batch(e.conn, e.scan_id, e.settings)
    assert res.stale == 1
    assert src.read_text() == "hello world"
    assert not (e.root / "_Sorted" / "PDFs" / "a.pdf").exists()
    assert e.status(pid) == "stale"


def test_changed_since_scan_is_stale(env):
    e, pid = simple(env)
    e.paths["a.pdf"].write_text("different length content")
    res = run_batch(e.conn, e.scan_id, e.settings)
    assert res.stale == 1
    assert e.status(pid) == "stale"
    assert e.paths["a.pdf"].read_text() == "different length content"


def _bundle_env(env, ext=ALL):
    e = env(
        {"a.pdf": {"content": "AAA", "mtime": OLD}, "b.pdf": {"content": "BBB", "mtime": OLD}},
        ext,
    )
    bid = e.bundle()
    e.add_files(["a.pdf", "b.pdf"], bundle_id=bid)
    pa = e.propose("a.pdf", "_Sorted/X/a.pdf", group_key="g1")
    pb = e.propose("b.pdf", "_Sorted/X/b.pdf", group_key="g1")
    return e, pa, pb


def test_bundle_happy_path(env):
    e, pa, pb = _bundle_env(env)
    res = run_batch(e.conn, e.scan_id, e.settings)
    assert res.executed == 2, res.errors
    assert (e.root / "_Sorted/X/a.pdf").read_text() == "AAA"
    assert (e.root / "_Sorted/X/b.pdf").read_text() == "BBB"
    assert not e.paths["a.pdf"].exists() and not e.paths["b.pdf"].exists()


def test_bundle_member_failure_rolls_back_whole_group(env, monkeypatch):
    e, pa, pb = _bundle_env(env)
    real = mover._delete_source
    digests = {k: sha(v) for k, v in e.paths.items()}

    def selective(path):
        if path.name == "b.pdf":
            raise PermissionError("denied")
        real(path)

    monkeypatch.setattr(mover, "_delete_source", selective)
    res = run_batch(e.conn, e.scan_id, e.settings)
    assert res.executed == 0 and res.failed == 2
    for name in ("a.pdf", "b.pdf"):
        assert sha(e.paths[name]) == digests[name]
    assert not (e.root / "_Sorted").exists()  # created dirs removed again
    assert e.leftovers() == []
    states = [(r["op"], r["state"]) for r in e.journal(res.batch_id)]
    assert ("move", "rolled_back") in states
    assert not any(s == "committed" for _, s in states)
    assert e.status(pa) == "failed" and e.status(pb) == "failed"


def test_bundle_guard_block_moves_nothing(env):
    e, pa, pb = _bundle_env(env)
    (e.root / "_Sorted/X").mkdir(parents=True)
    (e.root / "_Sorted/X/b.pdf").write_text("occupied")
    res = run_batch(e.conn, e.scan_id, e.settings)
    assert res.failed == 2
    assert e.paths["a.pdf"].exists() and e.paths["b.pdf"].exists()
    assert (e.root / "_Sorted/X/b.pdf").read_text() == "occupied"
    assert not (e.root / "_Sorted/X/a.pdf").exists()


def test_bundle_with_unapproved_member_is_refused(env):
    e = env({"a.pdf": {"content": "AAA", "mtime": OLD}, "b.pdf": {"content": "BBB", "mtime": OLD}})
    bid = e.bundle()
    e.add_files(["a.pdf", "b.pdf"], bundle_id=bid)
    pa = e.propose("a.pdf", "_Sorted/X/a.pdf", group_key="g1")
    e.propose("b.pdf", "_Sorted/X/b.pdf", group_key="g1", approve=False)
    res = run_batch(e.conn, e.scan_id, e.settings)
    assert res.failed == 1 and e.status(pa) == "failed"
    assert e.paths["a.pdf"].exists() and not (e.root / "_Sorted").exists()


def test_tamper_extension_not_selected(env):
    # a selected=1 row whose extension is not in the scan filter, forced to approved
    e = env({"pic.jpg": {"content": "JPG", "mtime": OLD}}, PDF)
    e.add_files(["pic.jpg"])
    pid = e.propose("pic.jpg", "_Sorted/Images/pic.jpg")
    res = run_batch(e.conn, e.scan_id, e.settings)
    assert res.failed == 1
    assert "EXTENSION_NOT_SELECTED" in res.errors[pid]
    assert e.paths["pic.jpg"].read_text() == "JPG"
    assert not (e.root / "_Sorted").exists()


def test_tamper_partial_bundle(env):
    e = env(
        {"a.pdf": {"content": "AAA", "mtime": OLD}, "a.xmp": {"content": "XMP", "mtime": OLD}},
        PDF,
    )
    bid = e.bundle()
    e.add_files(["a.pdf"], bundle_id=bid)
    e.add_files(["a.xmp"], selected=False, bundle_id=bid)
    repo.set_bundle_partial(e.conn, bid)
    pid = e.propose("a.pdf", "_Sorted/PDFs/a.pdf")
    res = run_batch(e.conn, e.scan_id, e.settings)
    assert res.failed == 1
    assert "BUNDLE_PARTIAL_SELECTION" in res.errors[pid]
    assert e.paths["a.pdf"].exists() and e.paths["a.xmp"].exists()
    assert not (e.root / "_Sorted").exists()


def test_filter_comes_from_scan_not_proposal(env):
    """Even a pdf proposal is refused when the scan filter (the only source) excludes pdf."""
    e = env({"a.pdf": {"content": "x", "mtime": OLD}}, ExtFilter(ExtFilterMode.ALLOW,
                                                                 frozenset({".docx"})))
    e.add_files(["a.pdf"])
    pid = e.propose("a.pdf", "_Sorted/PDFs/a.pdf")
    res = run_batch(e.conn, e.scan_id, e.settings)
    assert "EXTENSION_NOT_SELECTED" in res.errors[pid]


def test_extension_changed_destination_refused(env):
    e, pid = simple(env)
    repo.update_proposal(e.conn, pid, dest_rel_path="_Sorted/PDFs/a.txt")
    res = run_batch(e.conn, e.scan_id, e.settings)
    assert "EXTENSION_CHANGED" in res.errors[pid]
    assert e.paths["a.pdf"].exists()


@pytest.mark.parametrize("bad", ["../escape/a.pdf", "C:\\x\\a.pdf", "\\abs\\a.pdf", "", "a/../b"])
def test_bad_dest_rel_path_refused(env, bad):
    e, pid = simple(env)
    repo.update_proposal(e.conn, pid, dest_rel_path=bad or None)
    res = run_batch(e.conn, e.scan_id, e.settings)
    assert res.failed == 1
    assert e.paths["a.pdf"].exists()


def test_quarantine_action(env):
    e = env({"sub/old.pdf": {"content": "dup", "mtime": OLD}})
    e.add_files(["sub/old.pdf"])
    pid = e.propose("sub/old.pdf", None, action="quarantine")
    res = run_batch(e.conn, e.scan_id, e.settings)
    assert res.executed == 1, res.errors
    q = e.root / "_FileSorter_Quarantine" / str(res.batch_id) / "sub" / "old.pdf"
    assert q.read_text() == "dup" and not e.paths["sub/old.pdf"].exists()
    rows = repo.list_quarantine(e.conn, "active")
    assert len(rows) == 1 and rows[0]["quarantine_path"] == str(q)
    assert [r for r in e.journal(res.batch_id) if r["op"] == "quarantine"][0]["reversible"] == 1
    assert e.status(pid) == "executed"


def test_overlong_original_path_moves_and_rolls_back(env):
    import shutil

    from filesorter.fsutil.probe import RealFsProbe
    from filesorter.models import ActionRequest, JournalOp

    def lp(p):
        s = os.path.abspath(os.fspath(p))
        return s if s.startswith("\\\\?\\") else "\\\\?\\" + s

    e = env({})
    first = e.root / ("d" * 40)
    long_dir = e.root.joinpath(*(["d" * 40] * 7))
    long_file = long_dir / "deep.pdf"
    assert len(str(long_file)) > 260
    os.makedirs(lp(long_dir))
    with open(lp(long_file), "wb") as fh:
        fh.write(b"deep file content")
    os.utime(lp(long_file), (OLD, OLD))
    st = os.stat(lp(long_file))
    with open(lp(long_file), "rb") as fh:
        digest = hashlib.sha256(fh.read()).hexdigest()
    dst = e.root / "_Sorted" / "PDFs" / "deep.pdf"
    probe = RealFsProbe()
    batch = repo.create_batch(e.conn, e.scan_id, "execute")
    req = ActionRequest(
        op=JournalOp.MOVE, src=long_file, dst=dst, root=e.root, size=st.st_size,
        expected_mtime_ns=st.st_mtime_ns, bundle_members=(), ext_filter=ALL,
        age_filter=AGE_FILTER_OFF,
    )
    try:
        res = mover.move_one(e.conn, batch, req, probe, e.settings)
        assert res.ok, res.error
        assert sha(dst) == digest and dst.stat().st_mtime_ns == st.st_mtime_ns
        assert not os.path.exists(lp(long_file))

        # remove the whole original folder chain so the rollback must recreate it
        shutil.rmtree(lp(first))
        assert not os.path.exists(lp(first))
        mv = [r for r in e.journal(batch) if r["op"] == "move"][0]
        assert mv["state"] == "committed"
        err = mover.rollback_committed_row(e.conn, mv, e.root, probe, e.settings)
        assert err is None, err

        with open(lp(long_file), "rb") as fh:
            assert hashlib.sha256(fh.read()).hexdigest() == digest
        assert os.stat(lp(long_file)).st_mtime_ns == st.st_mtime_ns
        assert not dst.exists()
        rows = e.journal(batch)
        undo = [r for r in rows if r["op"] == "undo_move"]
        assert len(undo) == 1 and undo[0]["state"] == "rolled_back"
        long_mkdirs = [r for r in rows if r["op"] == "mkdir" and len(r["dst_path"]) > 40 * 1
                       and "d" * 40 in r["dst_path"]]
        assert len(long_mkdirs) == 7 and all(r["state"] == "committed" for r in long_mkdirs)
    finally:
        shutil.rmtree(lp(e.root), ignore_errors=True)


def test_only_approved_run(env):
    e = env({"a.pdf": {"content": "1", "mtime": OLD}, "b.pdf": {"content": "2", "mtime": OLD}})
    e.add_files(["a.pdf", "b.pdf"])
    e.propose("a.pdf", "_Sorted/a.pdf")
    e.propose("b.pdf", "_Sorted/b.pdf", approve=False)
    res = run_batch(e.conn, e.scan_id, e.settings)
    assert res.executed == 1
    assert e.paths["b.pdf"].exists()


def test_batch_lock(env):
    e, pid = simple(env)
    assert BATCH_LOCK.acquire(blocking=False)
    try:
        with pytest.raises(BatchAlreadyRunning, match="batch already running"):
            run_batch(e.conn, e.scan_id, e.settings)
    finally:
        BATCH_LOCK.release()
    assert e.paths["a.pdf"].exists()
    assert run_batch(e.conn, e.scan_id, e.settings).executed == 1  # lock was released


def test_cancel_between_groups(env):
    e = env({f"f{i}.pdf": {"content": str(i), "mtime": OLD} for i in range(3)})
    names = [f"f{i}.pdf" for i in range(3)]
    e.add_files(names)
    for n in names:
        e.propose(n, f"_Sorted/{n}")
    cancel = threading.Event()

    def progress(done, total):
        if done >= 1:
            cancel.set()

    res = run_batch(e.conn, e.scan_id, e.settings, progress=progress, cancel=cancel)
    assert res.cancelled and res.executed == 1
    assert sum(1 for n in names if e.paths[n].exists()) == 2
    assert repo.get_batch(e.conn, res.batch_id)["status"] == "partial"


def test_cancel_before_start(env):
    e, pid = simple(env)
    cancel = threading.Event()
    cancel.set()
    res = run_batch(e.conn, e.scan_id, e.settings, cancel=cancel)
    assert res.cancelled and res.executed == 0
    assert e.paths["a.pdf"].exists()


@pytest.mark.skip(reason="moves stay inside one root on one volume; no second volume available")
def test_cross_volume():
    """Destinations are always inside the scan root (same volume), so this is not reachable."""


def test_progress_reports_totals(env):
    e, pid = simple(env)
    calls = []
    run_batch(e.conn, e.scan_id, e.settings, progress=lambda d, t: calls.append((d, t)))
    assert calls[0] == (0, 1) and calls[-1] == (1, 1)


# ---- F6: mover robustness -------------------------------------------------------------------


def test_unexpected_error_mid_group_rolls_back_earlier_members(env, monkeypatch):
    from filesorter.ops import batch as batch_mod

    e, pa, pb = _bundle_env(env)
    digests = {k: sha(v) for k, v in e.paths.items()}
    real_update = repo.update_journal_state
    fired: list[int] = []

    def flaky(conn, jid, state, **kw):
        row = repo.get_journal(conn, jid)
        if (not fired and state == JournalState.COPYING and row["op"] == "move"
                and row["src_path"].endswith("b.pdf")):
            fired.append(jid)
            raise RuntimeError("database is locked")
        return real_update(conn, jid, state, **kw)

    seen: list[BaseException] = []
    real_group = batch_mod.move_group

    def spy(*a, **k):
        try:
            return real_group(*a, **k)
        except BaseException as exc:
            seen.append(exc)
            raise

    monkeypatch.setattr(repo, "update_journal_state", flaky)
    monkeypatch.setattr(batch_mod, "move_group", spy)
    run_batch(e.conn, e.scan_id, e.settings)
    monkeypatch.undo()

    assert fired and len(seen) == 1 and isinstance(seen[0], RuntimeError)  # propagated
    for name in ("a.pdf", "b.pdf"):
        assert sha(e.paths[name]) == digests[name]
    assert not (e.root / "_Sorted/X/a.pdf").exists()
    first = [r for r in e.journal(1) if r["op"] == "move" and r["src_path"].endswith("a.pdf")]
    assert first and first[0]["state"] == JournalState.ROLLED_BACK.value
    assert e.leftovers() == []


def test_destination_swapped_for_junction_before_rename(env, monkeypatch):
    import shutil

    from tests.helpers.winfs import make_junction

    e, pid = simple(env)
    outside = e.root.parent / "outside_target"
    outside.mkdir()
    dstdir = e.root / "_Sorted" / "PDFs"
    moved_aside = e.root / "aside"

    def hook(name):
        if name == "verified":
            shutil.move(str(dstdir), str(moved_aside))
            make_junction(dstdir, outside)

    monkeypatch.setattr(mover, "_checkpoint", hook)
    try:
        res = run_batch(e.conn, e.scan_id, e.settings)
    finally:
        monkeypatch.undo()
        if dstdir.exists():
            os.rmdir(dstdir)  # removes the junction only, never its target
    assert res.failed == 1
    assert "REPARSE_POINT" in res.errors[pid] or "OUTSIDE_ROOT" in res.errors[pid]
    assert list(outside.iterdir()) == []  # nothing written (temp file removed too)
    assert e.paths["a.pdf"].read_text() == "hello world"


def test_rollback_retries_when_only_locked(env, monkeypatch):
    e, pa, pb = _bundle_env(env)
    res = run_batch(e.conn, e.scan_id, e.settings)
    assert res.executed == 2
    jrow = [r for r in e.journal(res.batch_id)
            if r["op"] == "move" and r["src_path"].endswith("a.pdf")][0]
    real_eval = mover.evaluate
    calls = {"n": 0}

    def locked_twice(req, probe, settings):
        verdict = real_eval(req, probe, settings)
        if req.op.value == "undo_move" and calls["n"] < 2:
            calls["n"] += 1
            finding = GuardFinding(GuardCode.LOCKED, "block", "locked")
            return Verdict(GuardStatus.BLOCKED, (finding,))
        return verdict

    sleeps: list[float] = []
    monkeypatch.setattr(mover, "evaluate", locked_twice)
    monkeypatch.setattr(mover, "_sleep", sleeps.append)
    err = mover.rollback_committed_row(
        e.conn, jrow, e.root, _real_probe(), e.settings
    )
    assert err is None and calls["n"] == 2 and len(sleeps) == 2
    assert all(0.2 <= s <= 1.0 for s in sleeps)
    assert e.paths["a.pdf"].read_text() == "AAA"


def _real_probe():
    from filesorter.fsutil.probe import RealFsProbe

    return RealFsProbe()
