"""Quarantine / restore / purge / manifest tests. Tmp directories only."""

from __future__ import annotations

import hashlib
import json
import time
from pathlib import Path

import pytest
from tests.helpers.winfs import hold_exclusive_lock

from filesorter.config import Settings
from filesorter.db import repo
from filesorter.db.connection import connect
from filesorter.fsutil.probe import RealFsProbe
from filesorter.models import AGE_FILTER_OFF, ExtFilter, ExtFilterMode, GuardCode
from filesorter.ops import quarantine as q
from filesorter.ops.mover import MUTATION_LOCK, BatchAlreadyRunning

OLD = time.time() - 3 * 24 * 3600
ALL = ExtFilter(ExtFilterMode.ALL)
PDF = ExtFilter(ExtFilterMode.ALLOW, frozenset({".pdf"}))


def sha(p: Path) -> str:
    return hashlib.sha256(p.read_bytes()).hexdigest()


class Env:
    def __init__(self, tmp_path, tree, spec, ext_filter=ALL):
        self.root, self.paths = tree(spec)
        (tmp_path / "db").mkdir()
        self.conn = connect(tmp_path / "db" / "t.db")
        self.scan_id = repo.create_scan(self.conn, str(self.root), ext_filter)
        self.batch_id = repo.create_batch(self.conn, self.scan_id, "execute")
        self.settings = Settings()
        self.probe = RealFsProbe()
        self.ext_filter = ext_filter
        self.qroot = self.root / self.settings.quarantine_dir

    def req(self, rel):
        p = self.paths[rel]
        st = p.stat()
        return q.build_quarantine_request(
            self.root, self.settings, self.batch_id, p, rel, st.st_size, st.st_mtime_ns,
            self.ext_filter, AGE_FILTER_OFF,
        )

    def quarantine(self, *rels):
        out = []
        for rel in rels:
            (res,) = q.quarantine_group(
                self.conn, self.batch_id, [self.req(rel)], self.probe, self.settings
            )
            out.append(res)
        return out

    def qrows(self, state=None):
        return repo.list_quarantine(self.conn, state)


@pytest.fixture
def env(tmp_path, tree):
    def make(spec, ext_filter=ALL):
        return Env(tmp_path, tree, spec, ext_filter)

    return make


def two(env, **kw):
    return env(
        {
            "a.pdf": {"content": "alpha" * 100, "mtime": OLD},
            "sub/b.txt": {"content": "beta" * 100, "mtime": OLD},
        },
        **kw,
    )


# ---- quarantine -------------------------------------------------------------------------


def test_quarantine_moves_records_and_writes_manifest(env):
    e = two(env)
    src = e.paths["sub/b.txt"]
    digest = sha(src)
    (res,) = e.quarantine("sub/b.txt")
    assert res.ok
    dst = e.qroot / str(e.batch_id) / "sub" / "b.txt"
    assert not src.exists() and dst.exists() and sha(dst) == digest
    (row,) = e.qrows()
    assert row["sha256"] == digest and row["original_path"] == str(src)
    assert row["quarantine_path"] == str(dst)
    man = json.loads((e.qroot / str(e.batch_id) / "manifest.json").read_text("utf-8"))
    (entry,) = man["entries"]
    assert entry["sha256"] == digest and entry["original_path"] == str(src)
    assert entry["quarantine_path"] == str(dst) and entry["size"] == dst.stat().st_size
    assert entry["state"] == "active" and entry["quarantined_at"]
    assert not list(e.qroot.rglob("*.tmp-*")) and not list(e.root.rglob("*fsort-partial*"))


def test_manifest_accumulates_and_survives_rewrite(env):
    e = two(env)
    e.quarantine("a.pdf", "sub/b.txt")
    man = q.read_manifest(e.qroot, e.batch_id)
    assert {Path(x["original_path"]).name for x in man["entries"]} == {"a.pdf", "b.txt"}


def test_quarantine_refuses_non_selected_extension(env):
    e = two(env, ext_filter=PDF)
    (res,) = e.quarantine("sub/b.txt")
    assert not res.ok and GuardCode.EXTENSION_NOT_SELECTED.value in res.error
    assert e.paths["sub/b.txt"].exists() and e.qrows() == []
    (res,) = e.quarantine("a.pdf")
    assert res.ok


def test_quarantine_rejects_dst_outside_batch_dir(env):
    e = two(env)
    r = e.req("a.pdf")
    from dataclasses import replace

    with pytest.raises(ValueError):
        q.quarantine_group(
            e.conn, e.batch_id, [replace(r, dst=e.root / "elsewhere" / "a.pdf")], e.probe,
            e.settings,
        )
    assert e.paths["a.pdf"].exists()


def test_manifest_name_collision_does_not_overwrite_user_file(env):
    e = env({"manifest.json": {"content": "user data", "mtime": OLD}})
    (res,) = e.quarantine("manifest.json")
    assert res.ok
    held = e.qroot / str(e.batch_id) / "manifest.json"
    assert held.read_text() == "user data"
    assert (e.qroot / str(e.batch_id) / q.MANIFEST_FALLBACK_NAME).exists()
    (rep,) = q.rebuild_from_manifests(e.qroot)
    assert rep.status == "ok"


def test_lock_held_raises(env):
    e = two(env)
    assert MUTATION_LOCK.acquire(blocking=False)
    try:
        with pytest.raises(BatchAlreadyRunning):
            e.quarantine("a.pdf")
        assert e.paths["a.pdf"].exists()
    finally:
        MUTATION_LOCK.release()


# ---- restore ----------------------------------------------------------------------------


def test_restore_returns_file_and_updates_state(env):
    e = two(env)
    src = e.paths["sub/b.txt"]
    digest, mtime = sha(src), src.stat().st_mtime_ns
    e.quarantine("sub/b.txt")
    (row,) = e.qrows()
    (res,) = q.restore(e.conn, [row["id"]], e.settings)
    assert res.ok, res.error
    assert sha(src) == digest and src.stat().st_mtime_ns == mtime
    assert not Path(row["quarantine_path"]).exists()
    assert repo.get_quarantine(e.conn, row["id"])["restored_at"]
    assert repo.get_journal(e.conn, row["journal_id"])["state"] == "undone"
    assert e.qrows("active") == []
    # the only entry is restored: manifest, empty subdir, batch dir and the quarantine root go
    assert q.read_manifest(e.qroot, e.batch_id) is None
    assert not e.qroot.exists()
    # twice: clear error, no change
    (again,) = q.restore(e.conn, [row["id"]], e.settings)
    assert not again.ok and "already restored" in again.error


def test_restore_one_of_two_keeps_manifest_with_both_states(env):
    e = two(env)
    e.quarantine("a.pdf", "sub/b.txt")
    rows = {Path(r["original_path"]).name: r for r in e.qrows()}
    (res,) = q.restore(e.conn, [rows["b.txt"]["id"]], e.settings)
    assert res.ok
    man = q.read_manifest(e.qroot, e.batch_id)
    assert {x["state"] for x in man["entries"]} == {"restored", "active"}
    assert (e.qroot / str(e.batch_id) / "a.pdf").exists()


def test_purged_plus_restored_keeps_manifest(env):
    e = two(env)
    e.quarantine("a.pdf", "sub/b.txt")
    rows = {Path(r["original_path"]).name: r for r in e.qrows()}
    (p,) = q.purge(e.conn, [rows["a.pdf"]["id"]], "PURGE 1 FILES", e.settings)
    assert p.ok
    (r,) = q.restore(e.conn, [rows["b.txt"]["id"]], e.settings)
    assert r.ok
    man = q.read_manifest(e.qroot, e.batch_id)
    assert {x["state"] for x in man["entries"]} == {"purged", "restored"}
    assert e.paths["sub/b.txt"].exists()


@pytest.mark.parametrize("name", ["foreign.txt", ".fsort-partial-abc123"])
def test_cleanup_blocked_by_foreign_or_partial_file(env, name):
    e = two(env)
    e.quarantine("a.pdf")
    stray = e.qroot / str(e.batch_id) / name
    stray.write_text("not ours")
    (row,) = e.qrows()
    (res,) = q.restore(e.conn, [row["id"]], e.settings)
    assert res.ok
    assert stray.read_text() == "not ours"
    man = q.read_manifest(e.qroot, e.batch_id)
    assert man is not None and man["entries"][0]["state"] == "restored"
    assert not q.cleanup_batch_dir(e.conn, e.batch_id, e.settings)


def test_cleanup_does_not_remove_nonempty_subdir(env):
    e = two(env)
    e.quarantine("sub/b.txt")
    (row,) = e.qrows()
    keep = e.qroot / str(e.batch_id) / "sub" / "user.txt"
    keep.write_text("x")
    (res,) = q.restore(e.conn, [row["id"]], e.settings)
    assert res.ok and keep.read_text() == "x"
    assert q.read_manifest(e.qroot, e.batch_id) is not None


def test_restoring_user_manifest_json_removes_fallback_only(env):
    e = env({"manifest.json": {"content": "user data", "mtime": OLD}})
    (res,) = e.quarantine("manifest.json")
    assert res.ok
    (row,) = e.qrows()
    (r,) = q.restore(e.conn, [row["id"]], e.settings)
    assert r.ok
    assert e.paths["manifest.json"].read_text() == "user data"
    assert not e.qroot.exists()


def test_cleanup_keeps_quarantine_root_with_other_active_batch(env):
    e = two(env)
    e.quarantine("a.pdf")
    other_batch = repo.create_batch(e.conn, e.scan_id, "execute")
    st = e.paths["sub/b.txt"].stat()
    (res,) = q.quarantine_group(
        e.conn, other_batch,
        [q.build_quarantine_request(e.root, e.settings, other_batch, e.paths["sub/b.txt"],
                                    "sub/b.txt", st.st_size, st.st_mtime_ns, ALL,
                                    AGE_FILTER_OFF)],
        e.probe, e.settings,
    )
    assert res.ok
    row = next(r for r in e.qrows() if r["original_path"].endswith("a.pdf"))
    (r,) = q.restore(e.conn, [row["id"]], e.settings)
    assert r.ok
    assert not (e.qroot / str(e.batch_id)).exists()
    assert (e.qroot / str(other_batch) / "manifest.json").exists()
    assert (e.qroot / str(other_batch) / "sub" / "b.txt").exists()


def test_cleanup_refuses_reparse_point_batch_dir(env, tmp_path):
    import subprocess

    e = two(env)
    e.quarantine("a.pdf")
    (row,) = e.qrows()
    (r,) = q.restore(e.conn, [row["id"]], e.settings)  # cleans normally; rebuild a junction case
    assert r.ok and not e.qroot.exists()
    e.qroot.mkdir()
    target = tmp_path / "elsewhere"
    target.mkdir()
    (target / "manifest.json").write_text("{}")
    bdir = e.qroot / str(e.batch_id)
    out = subprocess.run(["cmd", "/c", "mklink", "/J", str(bdir), str(target)],
                         capture_output=True, text=True)
    if out.returncode != 0:
        pytest.skip("cannot create a junction here")
    assert q.cleanup_batch_dir(e.conn, e.batch_id, e.settings) is False
    # nothing behind the junction was deleted, and the junction itself is still there
    assert (target / "manifest.json").exists() and bdir.exists()


def test_restore_refuses_when_original_occupied(env):
    e = two(env)
    e.quarantine("a.pdf")
    (row,) = e.qrows()
    e.paths["a.pdf"].write_text("someone else")
    (res,) = q.restore(e.conn, [row["id"]], e.settings)
    assert not res.ok and "occupied" in res.error
    assert e.paths["a.pdf"].read_text() == "someone else"
    assert Path(row["quarantine_path"]).exists()
    assert not repo.get_quarantine(e.conn, row["id"])["restored_at"]


def test_restore_recreates_missing_parent_dir(env):
    e = two(env)
    e.quarantine("sub/b.txt")
    e.paths["sub/b.txt"].parent.rmdir()
    (row,) = e.qrows()
    (res,) = q.restore(e.conn, [row["id"]], e.settings)
    assert res.ok and e.paths["sub/b.txt"].exists()


def test_restore_refuses_modified_quarantined_file(env):
    e = two(env)
    e.quarantine("a.pdf")
    (row,) = e.qrows()
    Path(row["quarantine_path"]).write_text("tampered")
    (res,) = q.restore(e.conn, [row["id"]], e.settings)
    assert not res.ok and "hash" in res.error
    assert not e.paths["a.pdf"].exists()


def test_restore_not_subject_to_extension_filter(env):
    e = two(env, ext_filter=PDF)
    e.quarantine("a.pdf")
    (row,) = e.qrows()
    # the scan filter is irrelevant to restore: even a non-selected extension restores
    other = e.qroot / str(e.batch_id) / "z.txt"
    other.write_text("zzz")
    st = other.stat()
    jid = repo.insert_journal(
        e.conn, e.batch_id, "quarantine", str(e.root / "z.txt"), str(other), size=st.st_size,
        sha256=sha(other),
    )
    repo.update_journal_state(e.conn, jid, "committed")
    qid = repo.insert_quarantine(
        e.conn, jid, str(e.root / "z.txt"), str(other), st.st_size, sha(other)
    )
    res = q.restore(e.conn, [row["id"], qid], e.settings)
    assert all(r.ok for r in res), res
    assert (e.root / "z.txt").exists()


def test_restore_refuses_tampered_quarantine_path(env, tmp_path):
    e = two(env)
    outside = tmp_path / "outside.txt"
    outside.write_text("keep me")
    e.quarantine("a.pdf")
    (row,) = e.qrows()
    e.conn.execute(
        "UPDATE quarantine SET quarantine_path = ?, sha256 = ? WHERE id = ?",
        (str(outside), sha(outside), row["id"]),
    )
    (res,) = q.restore(e.conn, [row["id"]], e.settings)
    assert not res.ok and "outside the quarantine" in res.error
    assert outside.read_text() == "keep me"


# ---- purge ------------------------------------------------------------------------------


def test_purge_wrong_phrase_does_nothing(env):
    e = two(env)
    e.quarantine("a.pdf", "sub/b.txt")
    ids = [r["id"] for r in e.qrows()]
    for bad in ("", "purge 2 files", "PURGE 1 FILES", "PURGE 2 FILES ", "PURGE 2 FILE", "yes"):
        with pytest.raises(q.PurgeConfirmationError):
            q.purge(e.conn, ids, bad, e.settings)
    assert all(Path(r["quarantine_path"]).exists() for r in e.qrows())
    assert e.qrows("purged") == []
    assert not [j for j in repo.list_journal(e.conn, e.batch_id) if j["op"] == "purge"]


def test_purge_correct_phrase_deletes_only_matching(env):
    e = two(env)
    e.quarantine("a.pdf", "sub/b.txt")
    ra, rb = e.qrows()
    Path(rb["quarantine_path"]).write_text("modified after quarantine")
    res = q.purge(e.conn, [ra["id"], rb["id"]], "PURGE 2 FILES", e.settings)
    assert res[0].ok and not res[1].ok and "hash" in res[1].error
    assert not Path(ra["quarantine_path"]).exists()
    assert Path(rb["quarantine_path"]).read_text() == "modified after quarantine"
    pj = repo.get_journal(e.conn, res[0].journal_id)
    assert pj["op"] == "purge" and pj["state"] == "committed" and pj["reversible"] == 0
    assert repo.get_quarantine(e.conn, ra["id"])["purged_at"]
    assert not repo.get_quarantine(e.conn, rb["id"])["purged_at"]
    man = q.read_manifest(e.qroot, e.batch_id)
    assert {x["state"] for x in man["entries"]} == {"purged", "active"}
    (again,) = q.purge(e.conn, [ra["id"]], "PURGE 1 FILES", e.settings)
    assert not again.ok and "already purged" in again.error
    (rr,) = q.restore(e.conn, [ra["id"]], e.settings)
    assert not rr.ok


def test_purge_refuses_tampered_path_outside_quarantine(env, tmp_path):
    e = two(env)
    victim = e.paths["a.pdf"]  # inside the scan root but not in quarantine
    e.quarantine("sub/b.txt")
    (row,) = e.qrows()
    e.conn.execute(
        "UPDATE quarantine SET quarantine_path = ?, sha256 = ? WHERE id = ?",
        (str(victim), sha(victim), row["id"]),
    )
    outside = tmp_path / "outside.txt"
    outside.write_text("x")
    (res,) = q.purge(e.conn, [row["id"]], "PURGE 1 FILES", e.settings)
    assert not res.ok and "outside the quarantine" in res.error
    assert victim.exists()
    e.conn.execute(
        "UPDATE quarantine SET quarantine_path = ?, sha256 = ? WHERE id = ?",
        (str(outside), sha(outside), row["id"]),
    )
    (res,) = q.purge(e.conn, [row["id"]], "PURGE 1 FILES", e.settings)
    assert not res.ok and outside.exists()
    e.conn.execute(
        "UPDATE quarantine SET quarantine_path = ? WHERE id = ?",
        (str(e.qroot / ".." / "outside_rel.txt"), row["id"]),
    )
    (res,) = q.purge(e.conn, [row["id"]], "PURGE 1 FILES", e.settings)
    assert not res.ok


def test_purge_refuses_missing_hash(env):
    e = two(env)
    e.quarantine("a.pdf")
    (row,) = e.qrows()
    e.conn.execute("UPDATE quarantine SET sha256 = NULL WHERE id = ?", (row["id"],))
    (res,) = q.purge(e.conn, [row["id"]], "PURGE 1 FILES", e.settings)
    assert not res.ok and Path(row["quarantine_path"]).exists()


def test_purge_locked_file_is_blocked(env):
    e = two(env)
    e.quarantine("a.pdf")
    (row,) = e.qrows()
    with hold_exclusive_lock(Path(row["quarantine_path"])):
        (res,) = q.purge(e.conn, [row["id"]], "PURGE 1 FILES", e.settings)
    assert not res.ok and GuardCode.LOCKED.value in res.error
    assert Path(row["quarantine_path"]).exists()


def test_purge_duplicate_ids_and_empty(env):
    e = two(env)
    e.quarantine("a.pdf")
    (row,) = e.qrows()
    with pytest.raises(q.PurgeConfirmationError):
        q.purge(e.conn, [row["id"], row["id"]], "PURGE 2 FILES", e.settings)
    assert q.purge(e.conn, [], "PURGE 0 FILES", e.settings) == []
    assert Path(row["quarantine_path"]).exists()


def test_purge_lock_held_raises(env):
    e = two(env)
    e.quarantine("a.pdf")
    (row,) = e.qrows()
    assert MUTATION_LOCK.acquire(blocking=False)
    try:
        with pytest.raises(BatchAlreadyRunning):
            q.purge(e.conn, [row["id"]], "PURGE 1 FILES", e.settings)
    finally:
        MUTATION_LOCK.release()
    assert Path(row["quarantine_path"]).exists()


# ---- manifest rebuild / sync ------------------------------------------------------------


def test_rebuild_from_manifests_reports_without_changing(env):
    e = two(env)
    e.quarantine("a.pdf", "sub/b.txt")
    ra, rb = e.qrows()
    Path(ra["quarantine_path"]).write_text("changed")
    Path(rb["quarantine_path"]).unlink()
    before = sorted(str(p) for p in e.root.rglob("*"))
    reports = {Path(r.original_path).name: r.status for r in q.rebuild_from_manifests(e.qroot)}
    assert reports == {"a.pdf": "hash_mismatch", "b.txt": "missing"}
    assert sorted(str(p) for p in e.root.rglob("*")) == before
    assert q.rebuild_from_manifests(e.root / "nope") == []


def test_rebuild_flags_outside_entries_without_opening(env, tmp_path):
    e = two(env)
    e.quarantine("a.pdf")
    mp = e.qroot / str(e.batch_id) / "manifest.json"
    data = json.loads(mp.read_text("utf-8"))
    data["entries"][0]["quarantine_path"] = str(tmp_path / "elsewhere.txt")
    mp.write_text(json.dumps(data), "utf-8")
    (rep,) = q.rebuild_from_manifests(e.qroot)
    assert rep.status == "outside_quarantine"


def test_sync_manifests_after_externally_inserted_rows(env):
    e = two(env)
    e.quarantine("a.pdf")
    mp = e.qroot / str(e.batch_id) / "manifest.json"
    mp.unlink()
    paths = q.sync_manifests(e.conn, e.settings)
    assert paths == [mp] and mp.exists()


# ---- manifest containment (H4) ---------------------------------------------------------


def _outside(tmp_path) -> Path:
    out = tmp_path / "outside"
    out.mkdir()
    (out / "manifest.json").write_text("USER DATA", encoding="utf-8")
    return out


def _seed_row(e):
    """A quarantine row whose file is already in place (no mover, so no guard involvement)."""
    from filesorter.models import JournalOp

    jid = repo.insert_journal(
        e.conn, e.batch_id, JournalOp.QUARANTINE, str(e.paths["a.pdf"]),
        str(e.qroot / str(e.batch_id) / "a.pdf"), size=5, sha256="0" * 64, src_mtime_ns=1,
        undo_of_journal_id=None,
    )
    repo.insert_quarantine(
        e.conn, jid, str(e.paths["a.pdf"]), str(e.qroot / str(e.batch_id) / "a.pdf"), 5,
        "0" * 64,
    )


def _snapshot(path: Path):
    return sorted(str(p.relative_to(path)) for p in path.rglob("*"))


def test_manifest_not_written_through_qroot_junction(env, tmp_path):
    from tests.helpers.winfs import make_junction

    e = two(env)
    out = _outside(tmp_path)
    before = _snapshot(out)
    make_junction(e.qroot, out)
    _seed_row(e)
    with pytest.raises(OSError):
        q.write_manifest(e.conn, e.batch_id, e.settings)
    with pytest.raises(OSError):
        q.sync_manifests(e.conn, e.settings)
    assert q.cleanup_batch_dir(e.conn, e.batch_id, e.settings) is False
    assert (out / "manifest.json").read_text(encoding="utf-8") == "USER DATA"
    assert _snapshot(out) == before  # no directory or temp file created outside


def test_manifest_not_written_through_batch_dir_junction(env, tmp_path):
    from tests.helpers.winfs import make_junction

    e = two(env)
    out = _outside(tmp_path)
    before = _snapshot(out)
    e.qroot.mkdir()
    make_junction(e.qroot / str(e.batch_id), out)
    _seed_row(e)
    with pytest.raises(OSError):
        q.write_manifest(e.conn, e.batch_id, e.settings)
    with pytest.raises(OSError):
        q.sync_manifests(e.conn, e.settings)
    assert q.cleanup_batch_dir(e.conn, e.batch_id, e.settings) is False
    assert (out / "manifest.json").read_text(encoding="utf-8") == "USER DATA"
    assert _snapshot(out) == before


def test_sync_continues_after_unsafe_batch(env, tmp_path):
    from tests.helpers.winfs import make_junction

    e = two(env)
    e.quarantine("a.pdf")  # batch 1 is fine
    other = repo.create_batch(e.conn, e.scan_id, "execute")
    out = _outside(tmp_path)
    (e.qroot / str(other)).parent.mkdir(exist_ok=True)
    make_junction(e.qroot / str(other), out)
    from filesorter.models import JournalOp

    jid = repo.insert_journal(
        e.conn, other, JournalOp.QUARANTINE, "x", "y", size=1, sha256="0" * 64,
        src_mtime_ns=1, undo_of_journal_id=None,
    )
    repo.insert_quarantine(e.conn, jid, str(e.root / "x"), str(e.qroot / str(other) / "x"), 1, "0")
    (e.qroot / str(e.batch_id) / "manifest.json").unlink()
    with pytest.raises(OSError):
        q.sync_manifests(e.conn, e.settings)
    assert (e.qroot / str(e.batch_id) / "manifest.json").exists()  # safe batch still synced
    assert (out / "manifest.json").read_text(encoding="utf-8") == "USER DATA"


def test_foreign_manifest_json_in_batch_dir_not_replaced(env):
    e = two(env)
    (e.qroot / str(e.batch_id)).mkdir(parents=True)
    foreign = e.qroot / str(e.batch_id) / "manifest.json"
    foreign.write_text("not ours", encoding="utf-8")
    (res,) = e.quarantine("a.pdf")
    assert res.ok
    assert foreign.read_text(encoding="utf-8") == "not ours"
    man = q.read_manifest(e.qroot, e.batch_id)
    assert man is not None and man["batch_id"] == e.batch_id
    assert (e.qroot / str(e.batch_id) / q.MANIFEST_FALLBACK_NAME).exists()


def test_atomic_write_refuses_foreign_target(tmp_path):
    target = tmp_path / "manifest.json"
    target.write_text("{}", encoding="utf-8")  # parses, but is not a manifest
    with pytest.raises(OSError):
        q._atomic_write_json(target, {"batch_id": 1, "entries": []}, 1)
    target.write_text(json.dumps({"batch_id": 2, "entries": []}), encoding="utf-8")
    with pytest.raises(OSError):
        q._atomic_write_json(target, {"batch_id": 1, "entries": []}, 1)
    target.write_text(json.dumps({"batch_id": 1, "entries": []}), encoding="utf-8")
    q._atomic_write_json(target, {"batch_id": 1, "entries": [], "v": 2}, 1)
    assert json.loads(target.read_text(encoding="utf-8"))["v"] == 2
    assert not list(tmp_path.glob(".manifest.json.tmp-*"))


def test_safe_batch_dir_does_not_create_parents(env, tmp_path):
    e = two(env)
    from dataclasses import replace  # noqa: F401

    class S:
        quarantine_dir = "a/b/c"

    with pytest.raises(OSError):
        q._safe_batch_dir(e.root, S(), 1)  # parent "a/b" is missing; no parents=True
    assert not (e.root / "a").exists()
    with pytest.raises(OSError):
        q._safe_batch_dir(tmp_path / "missing_root", e.settings, 1)
    assert not (tmp_path / "missing_root").exists()
