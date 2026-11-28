"""Batch-time bundle group invariants (finding H2). Tmp directories only."""

from __future__ import annotations

import hashlib
import os
import time
from pathlib import Path

import pytest

from filesorter.config import Settings
from filesorter.db import repo
from filesorter.db.connection import connect
from filesorter.models import BundleKind, ExtFilter, ExtFilterMode
from filesorter.ops.batch import run_batch

OLD = time.time() - 3 * 24 * 3600
FILES = ["X.html", "X_files/a.png", "X_files/b.css"]


def snapshot(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*"))
        if p.is_file()
    }


class Env:
    def __init__(self, tmp_path: Path):
        self.root = tmp_path / "root"
        for rel in FILES:
            p = self.root / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text(f"content of {rel}" * 20, encoding="utf-8")
            os.utime(p, (OLD, OLD))
        (tmp_path / "db").mkdir()
        self.conn = connect(tmp_path / "db" / "t.db")
        self.scan_id = repo.create_scan(
            self.conn, str(self.root), ExtFilter(ExtFilterMode.ALL)
        )
        bid = repo.insert_bundle(self.conn, self.scan_id, BundleKind.HTML_ASSETS, "X.html")
        for rel in FILES:
            p = self.root / rel
            st = p.stat()
            repo.insert_files(self.conn, self.scan_id, [repo.NewFile(
                rel_path=rel, abs_path=str(p), name=p.name, ext=p.suffix, size=st.st_size,
                mtime_ns=st.st_mtime_ns, bundle_id=bid)])
        self.pid: dict[str, int] = {}
        for f in repo.list_files(self.conn, self.scan_id):
            self.pid[f.rel_path] = repo.insert_proposal(
                self.conn, self.scan_id, f.id, f"bundle:{bid}", "move", "Web",
                f"_Sorted/Web/X/{f.rel_path}", 0.9, "classifier:rules")
            repo.update_proposal(self.conn, self.pid[f.rel_path], user_status="approved")

    def status(self, rel: str) -> str:
        return repo.get_proposal(self.conn, self.pid[rel])["user_status"]

    def error_of(self, rel: str) -> str | None:
        return repo.get_proposal(self.conn, self.pid[rel]).get("error")


@pytest.fixture
def env(tmp_path):
    return Env(tmp_path)


def run(env: Env):
    return run_batch(env.conn, env.scan_id, Settings())


def test_intact_bundle_moves_together(env):
    res = run(env)
    assert res.executed == 3 and res.failed == 0
    dest = env.root / "_Sorted" / "Web" / "X"
    assert (dest / "X.html").exists()
    assert (dest / "X_files" / "a.png").exists()
    assert (dest / "X_files" / "b.css").exists()
    assert not (env.root / "X.html").exists()


def _assert_untouched_and_broken(env: Env, before, failed: list[str], res):
    assert snapshot(env.root) == before
    assert not (env.root / "_Sorted").exists()
    for rel in failed:
        assert env.status(rel) == "failed"
    msgs = [m for pid, m in res.errors.items() if pid in {env.pid[r] for r in failed}]
    assert msgs and all(m.startswith("BUNDLE_BREAK:") for m in msgs)


def test_member_changed_to_keep_breaks_group(env):
    before = snapshot(env.root)
    repo.update_proposal(env.conn, env.pid["X_files/b.css"], action="keep", dest_rel_path=None)
    res = run(env)
    _assert_untouched_and_broken(env, before, ["X.html", "X_files/a.png"], res)
    assert res.executed == 0 and res.kept == 1


def test_member_set_to_quarantine_breaks_group(env):
    before = snapshot(env.root)
    repo.update_proposal(env.conn, env.pid["X_files/a.png"], action="quarantine",
                         dest_rel_path=None)
    res = run(env)
    _assert_untouched_and_broken(env, before, FILES, res)
    assert not (env.root / "_FileSorter_Quarantine").exists()


def test_member_destination_edit_breaks_group(env):
    before = snapshot(env.root)
    repo.update_proposal(env.conn, env.pid["X.html"], dest_rel_path="_Sorted/Other/X.html")
    res = run(env)
    _assert_untouched_and_broken(env, before, FILES, res)


def test_member_layout_edit_breaks_group(env):
    before = snapshot(env.root)
    repo.update_proposal(env.conn, env.pid["X_files/a.png"],
                         dest_rel_path="_Sorted/Web/X/a.png")
    res = run(env)
    _assert_untouched_and_broken(env, before, FILES, res)


def test_member_without_proposal_breaks_group(env):
    before = snapshot(env.root)
    repo.update_proposal(env.conn, env.pid["X_files/b.css"], user_status="rejected")
    res = run(env)
    _assert_untouched_and_broken(env, before, ["X.html", "X_files/a.png"], res)
    assert env.status("X_files/b.css") == "rejected"
