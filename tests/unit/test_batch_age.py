"""Batch-time age/date filter re-check (plan 05, task B4). Tmp directories only."""

from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

from filesorter.config import Settings
from filesorter.db import repo
from filesorter.db.connection import connect
from filesorter.fsutil.probe import RealFsProbe
from filesorter.models import (
    AGE_FILTER_OFF,
    AgeFilter,
    AgeFilterMode,
    BundleKind,
    ExtFilter,
    ExtFilterMode,
    TimeField,
)
from filesorter.ops import batch as batch_mod
from filesorter.ops.batch import run_batch

DAY_NS = 86_400 * 10**9
REF_NS = time.time_ns()
OLD_NS = REF_NS - 100 * DAY_NS
NEW_NS = REF_NS - 2 * DAY_NS
OLDER_THAN_30D = AgeFilter(
    AgeFilterMode.ON, TimeField.MODIFIED, lo_ns=None, hi_ns=REF_NS - 30 * DAY_NS,
    reference_ns=REF_NS,
)


def snapshot(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


class Env:
    def __init__(self, tmp_path: Path, age_filter: AgeFilter = OLDER_THAN_30D):
        self.root = tmp_path / "root"
        self.root.mkdir()
        (tmp_path / "db").mkdir()
        self.conn = connect(tmp_path / "db" / "t.db")
        self.scan_id = repo.create_scan(
            self.conn, str(self.root), ExtFilter(ExtFilterMode.ALL), age_filter=age_filter
        )

    def make(self, rel: str, mtime_ns: int, *, record_mtime_ns: int | None = None,
             bundle_id: int | None = None, selected: bool = True) -> int:
        """Create a real file with ``mtime_ns`` and a stored record (optionally forged)."""
        p = self.root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(f"content of {rel}" * 20, encoding="utf-8")
        os.utime(p, ns=(mtime_ns, mtime_ns))
        st = p.stat()
        repo.insert_files(self.conn, self.scan_id, [repo.NewFile(
            rel_path=rel, abs_path=str(p), name=p.name, ext=p.suffix, size=st.st_size,
            mtime_ns=st.st_mtime_ns if record_mtime_ns is None else record_mtime_ns,
            bundle_id=bundle_id, selected=selected)])
        return next(f.id for f in repo.list_files(self.conn, self.scan_id) if f.rel_path == rel)

    def propose(self, file_id: int, rel: str, group_key: str | None = None,
                dest: str | None = None, action: str = "move") -> int:
        pid = repo.insert_proposal(
            self.conn, self.scan_id, file_id, group_key or f"file:{file_id}", action, "Docs",
            dest or f"_Sorted/Docs/{rel}", 0.9, "classifier:rules")
        repo.update_proposal(self.conn, pid, user_status="approved")
        return pid

    def status(self, pid: int) -> str:
        return repo.get_proposal(self.conn, pid)["user_status"]

    def error_of(self, pid: int) -> str | None:
        return repo.get_proposal(self.conn, pid).get("error")

    def committed_journal(self) -> int:
        return int(self.conn.execute(
            "SELECT COUNT(*) FROM journal WHERE state = 'committed'").fetchone()[0])


def run(env: Env, probe=None):
    return run_batch(env.conn, env.scan_id, Settings(), probe=probe or RealFsProbe())


def assert_untouched(env: Env, before):
    assert snapshot(env.root) == before
    assert not (env.root / "_Sorted").exists()
    assert env.committed_journal() == 0


def test_eligible_old_file_moves(tmp_path):
    env = Env(tmp_path)
    fid = env.make("old.pdf", OLD_NS)
    pid = env.propose(fid, "old.pdf")
    res = run(env)
    assert res.executed == 1 and env.status(pid) == "executed"
    assert (env.root / "_Sorted/Docs/old.pdf").exists()


def test_forged_approval_out_of_window_refused(tmp_path):
    env = Env(tmp_path)
    fid = env.make("new.pdf", NEW_NS)  # record matches reality, but is outside the window
    pid = env.propose(fid, "new.pdf")
    before = snapshot(env.root)
    res = run(env)
    assert env.status(pid) == "failed" and res.failed == 1 and res.executed == 0
    assert (env.error_of(pid) or res.errors[pid]).startswith("AGE_OUT_OF_RANGE:")
    assert res.errors[pid].startswith("AGE_OUT_OF_RANGE:")
    assert_untouched(env, before)


def test_forged_quarantine_out_of_window_refused(tmp_path):
    env = Env(tmp_path)
    fid = env.make("new.pdf", NEW_NS)
    pid = env.propose(fid, "new.pdf", dest=None, action="quarantine")
    before = snapshot(env.root)
    res = run(env)
    assert env.status(pid) == "failed" and res.errors[pid].startswith("AGE_OUT_OF_RANGE:")
    assert snapshot(env.root) == before
    assert not (env.root / "_FileSorter_Quarantine").exists()
    assert env.committed_journal() == 0


def test_zero_and_unknown_record_timestamps_refused(tmp_path):
    env = Env(tmp_path)
    fid = env.make("z.pdf", OLD_NS, record_mtime_ns=0)
    pid = env.propose(fid, "z.pdf")
    before = snapshot(env.root)
    res = run(env)
    assert env.status(pid) == "failed" and res.errors[pid].startswith("AGE_OUT_OF_RANGE:")
    assert_untouched(env, before)


def test_record_forged_old_real_file_new_is_stale(tmp_path):
    env = Env(tmp_path)
    fid = env.make("sneaky.pdf", NEW_NS, record_mtime_ns=OLD_NS)
    pid = env.propose(fid, "sneaky.pdf")
    before = snapshot(env.root)
    res = run(env)
    assert env.status(pid) == "stale" and res.stale == 1
    assert "CHANGED_SINCE_SCAN" in res.errors[pid]
    assert "AGE_OUT_OF_RANGE" in res.errors[pid]
    assert_untouched(env, before)


def test_mtime_touched_after_planning_is_stale(tmp_path):
    env = Env(tmp_path)
    fid = env.make("old.pdf", OLD_NS)
    pid = env.propose(fid, "old.pdf")
    before = snapshot(env.root)
    now = time.time_ns()
    os.utime(env.root / "old.pdf", ns=(now, now))
    res = run(env)
    assert env.status(pid) == "stale" and res.stale == 1
    assert snapshot(env.root) == before  # content untouched
    assert (env.root / "old.pdf").exists() and not (env.root / "_Sorted").exists()
    assert env.committed_journal() == 0


def test_partial_age_bundle_nothing_moves(tmp_path):
    env = Env(tmp_path)
    bid = repo.insert_bundle(env.conn, env.scan_id, BundleKind.HTML_ASSETS, "X.html",
                             partial_selection=True)
    f_html = env.make("X.html", OLD_NS, bundle_id=bid)
    env.make("X_files/a.png", NEW_NS, bundle_id=bid, selected=False)
    pid = env.propose(f_html, "X.html", group_key=f"bundle:{bid}", dest="_Sorted/Web/X/X.html")
    before = snapshot(env.root)
    res = run(env)
    assert env.status(pid) == "failed" and res.failed == 1
    assert res.errors[pid].startswith("BUNDLE_PARTIAL_AGE:")
    assert_untouched(env, before)


def test_partial_age_bundle_with_all_members_approved_nothing_moves(tmp_path):
    env = Env(tmp_path)
    bid = repo.insert_bundle(env.conn, env.scan_id, BundleKind.HTML_ASSETS, "X.html")
    f_html = env.make("X.html", OLD_NS, bundle_id=bid)
    f_png = env.make("X_files/a.png", NEW_NS, bundle_id=bid)  # forged selected=1
    p1 = env.propose(f_html, "X.html", group_key=f"bundle:{bid}", dest="_Sorted/Web/X/X.html")
    p2 = env.propose(f_png, "X_files/a.png", group_key=f"bundle:{bid}",
                     dest="_Sorted/Web/X/X_files/a.png")
    before = snapshot(env.root)
    res = run(env)
    assert env.status(p1) == "failed" and env.status(p2) == "failed"
    assert res.executed == 0
    assert_untouched(env, before)


def test_fully_old_bundle_still_moves(tmp_path):
    env = Env(tmp_path)
    bid = repo.insert_bundle(env.conn, env.scan_id, BundleKind.HTML_ASSETS, "X.html")
    f_html = env.make("X.html", OLD_NS, bundle_id=bid)
    f_png = env.make("X_files/a.png", OLD_NS, bundle_id=bid)
    p1 = env.propose(f_html, "X.html", group_key=f"bundle:{bid}", dest="_Sorted/Web/X/X.html")
    p2 = env.propose(f_png, "X_files/a.png", group_key=f"bundle:{bid}",
                     dest="_Sorted/Web/X/X_files/a.png")
    res = run(env)
    assert res.executed == 2 and env.status(p1) == env.status(p2) == "executed"
    assert (env.root / "_Sorted/Web/X/X_files/a.png").exists()


def test_filter_read_from_scan_row_only(tmp_path, monkeypatch):
    env = Env(tmp_path)
    fid = env.make("new.pdf", NEW_NS)
    pid = env.propose(fid, "new.pdf")
    before = snapshot(env.root)

    calls: list[int] = []
    real_get = repo.get_scan_age_filter

    def spy(conn, scan_id):
        calls.append(scan_id)
        return real_get(conn, scan_id)

    monkeypatch.setattr(repo, "get_scan_age_filter", spy)

    real_list = repo.list_proposals

    def forged_list(*a, **kw):
        rows, total = real_list(*a, **kw)
        for r in rows:  # attacker-supplied extras must be ignored
            r["age_filter"] = AGE_FILTER_OFF
            r["age_filter_mode"] = "off"
            r["age_lo_ns"] = None
            r["age_hi_ns"] = None
        return rows, total

    monkeypatch.setattr(repo, "list_proposals", forged_list)
    res = run(env)
    assert calls == [env.scan_id]
    assert env.status(pid) == "failed" and res.errors[pid].startswith("AGE_OUT_OF_RANGE:")
    assert_untouched(env, before)


def test_precheck_runs_before_move_group(tmp_path, monkeypatch):
    env = Env(tmp_path)
    fid = env.make("new.pdf", NEW_NS)
    env.propose(fid, "new.pdf")

    def boom(*a, **kw):
        raise AssertionError("move_group must not be reached")

    monkeypatch.setattr(batch_mod, "move_group", boom)
    res = run(env)
    assert res.failed == 1 and res.executed == 0


def test_off_filter_behaves_as_before(tmp_path):
    env = Env(tmp_path, age_filter=AGE_FILTER_OFF)
    f_new = env.make("new.pdf", NEW_NS)
    f_zero = env.make("odd.pdf", OLD_NS, record_mtime_ns=OLD_NS)
    p1 = env.propose(f_new, "new.pdf")
    p2 = env.propose(f_zero, "odd.pdf")
    res = run(env)
    assert res.executed == 2 and res.failed == 0
    assert env.status(p1) == env.status(p2) == "executed"
    assert (env.root / "_Sorted/Docs/new.pdf").exists()
