"""T18: batch execute / history / undo / attention routes (temp trees only)."""
from __future__ import annotations

import hashlib
import json
import os
import threading
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from filesorter import config
from filesorter.api.app import create_app
from filesorter.db import repo
from filesorter.db.connection import connect
from filesorter.models import ExtFilter, ExtFilterMode, JournalOp

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
TOKEN = "t18-token"
OLD = 1_600_000_000  # not "recently modified"


def snapshot(root: Path) -> dict[str, str]:
    out = {}
    for dp, dns, fns in os.walk(root):
        for d in dns:
            out[os.path.relpath(os.path.join(dp, d), root) + os.sep] = "<dir>"
        for f in fns:
            p = os.path.join(dp, f)
            out[os.path.relpath(p, root)] = hashlib.sha256(Path(p).read_bytes()).hexdigest()
    return out


@pytest.fixture
def env(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    db = tmp_path / "db" / "t.db"
    app = create_app(config.Settings(), db, port=PORT, launch_token=TOKEN,
                     static_dir=tmp_path / "nostatic")
    with TestClient(app, base_url=BASE) as c:
        assert c.get(f"/?t={TOKEN}", follow_redirects=False).status_code in (303, 404)
        yield app, c, root, db


def hdr(c):
    return {"X-CSRF-Token": c.get("/api/csrf").json()["token"], "Origin": BASE}


def wait(c, job_id, timeout=30):
    end = time.time() + timeout
    while time.time() < end:
        j = c.get(f"/api/jobs/{job_id}").json()
        if j["status"] in ("completed", "failed", "cancelled"):
            return j
        time.sleep(0.02)
    raise AssertionError("job timeout")


def make_file(root: Path, rel: str, data: bytes) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    os.utime(p, (OLD, OLD))
    return p


def make_scan(db, root, files, ext_filter=None):
    """files: list of (rel, data, action, dest_rel, user_status, guard_status, selected)."""
    conn = connect(db)
    sid = repo.create_scan(conn, str(root), ext_filter or ExtFilter(ExtFilterMode.ALL))
    repo.update_scan(conn, sid, status="completed")
    pids = []
    for rel, data, action, dest, ustat, gstat, sel in files:
        p = make_file(root, rel, data)
        st = p.stat()
        repo.insert_files(conn, sid, [repo.NewFile(
            rel_path=rel, abs_path=str(p), name=p.name, ext=p.suffix.lower(), size=st.st_size,
            mtime_ns=st.st_mtime_ns, selected=sel)])
        fid = conn.execute("SELECT id FROM files WHERE scan_id=? AND rel_path=?",
                           (sid, rel)).fetchone()["id"]
        if not sel:
            continue
        pid = repo.insert_proposal(conn, sid, fid, f"f{fid}", action, "Docs", dest, 0.9,
                                   "user", guard_status=gstat)
        repo.update_proposal(conn, pid, user_status=ustat)
        pids.append(pid)
    conn.close()
    return sid, pids


def row(rel, data, action="move", dest=None, ustat="approved", gstat="ok", sel=True):
    return (rel, data, action, dest, ustat, gstat, sel)


def test_requires_csrf_and_session(env):
    app, c, root, db = env
    r = c.post("/api/batches", json={"scan_id": 1})
    assert r.status_code in (400, 403)
    with TestClient(app, base_url=BASE) as anon:
        assert anon.get("/api/batches").status_code in (401, 403)


def test_unknown_scan_and_nothing_approved(env):
    app, c, root, db = env
    assert c.post("/api/batches", json={"scan_id": 999}, headers=hdr(c)).status_code == 404
    sid, _ = make_scan(db, root, [row("a.txt", b"a", dest="S/a.txt", ustat="pending")])
    assert c.post("/api/batches", json={"scan_id": sid}, headers=hdr(c)).status_code == 409


def test_execute_only_touches_approved_and_undo_restores(env):
    app, c, root, db = env
    sid, pids = make_scan(db, root, [
        row("a.txt", b"aaa", dest="S/Docs/a.txt"),
        row("b.txt", b"bbb", dest="S/Docs/b.txt", ustat="pending"),
        row("c.txt", b"ccc", dest="S/Docs/c.txt", ustat="rejected"),
        row("keep.jpg", b"jpg", sel=False),
    ])
    before = snapshot(root)
    r = c.post("/api/batches", json={"scan_id": sid}, headers=hdr(c))
    assert r.status_code == 202, r.text
    j = wait(c, r.json()["job_id"])
    assert j["status"] == "completed", j
    res = j["result"]
    assert res["executed"] == 1 and res["failed"] == 0
    after = snapshot(root)
    assert not (root / "a.txt").exists()
    assert (root / "S/Docs/a.txt").read_bytes() == b"aaa"
    for rel in ("b.txt", "c.txt", "keep.jpg"):  # untouched, byte-identical
        assert after[rel] == before[rel]

    # history
    batches = c.get("/api/batches").json()
    assert batches[0]["id"] == res["batch_id"] and batches[0]["undoable_count"] == 1
    detail = c.get(f"/api/batches/{res['batch_id']}").json()
    moves = [x for x in detail["journal"] if x["op"] == "move"]
    assert len(moves) == 1 and moves[0]["state"] == "committed"
    assert moves[0]["effective_status"] == "executed" and moves[0]["undoable"]
    assert c.get("/api/batches/9999").status_code == 404

    # batch undo restores the tree
    u = c.post(f"/api/batches/{res['batch_id']}/undo", headers=hdr(c))
    assert u.status_code == 202
    uj = wait(c, u.json()["job_id"])
    assert uj["status"] == "completed" and uj["result"]["undone"] == 1
    assert uj["result"]["errors"] == {}
    assert snapshot(root) == before  # incl. directories created by the batch removed

    # history reflects undone state via the journal; proposal itself stays executed
    detail = c.get(f"/api/batches/{res['batch_id']}").json()
    mv = [x for x in detail["journal"] if x["op"] == "move"][0]
    assert mv["undone"] and mv["effective_status"] == "undone"
    assert mv["proposal_status"] == "executed"
    assert detail["undoable_count"] == 0
    # second undo is refused
    assert c.post(f"/api/batches/{res['batch_id']}/undo", headers=hdr(c)).status_code == 409
    # undo batches cannot be undone
    assert c.post(f"/api/batches/{uj['result']['batch_id']}/undo",
                  headers=hdr(c)).status_code == 409


def test_blocked_approved_proposal_rejected_server_side(env):
    app, c, root, db = env
    sid, pids = make_scan(db, root, [
        row("a.txt", b"aaa", dest="S/a.txt"),
        row("b.txt", b"bbb", dest="S/b.txt", gstat="blocked"),
    ])
    before = snapshot(root)
    r = c.post("/api/batches", json={"scan_id": sid}, headers=hdr(c))
    assert r.status_code == 409
    assert r.json()["detail"]["blocked_proposal_ids"] == [pids[1]]
    assert snapshot(root) == before
    assert c.get("/api/batches").json() == []


def test_guard_at_execution_blocks_changed_file(env):
    app, c, root, db = env
    sid, pids = make_scan(db, root, [row("a.txt", b"aaa", dest="S/a.txt")])
    (root / "a.txt").write_bytes(b"changed!")  # size differs from the scan record
    os.utime(root / "a.txt", (OLD, OLD))
    j = wait(c, c.post("/api/batches", json={"scan_id": sid}, headers=hdr(c)).json()["job_id"])
    assert j["result"]["executed"] == 0 and j["result"]["stale"] + j["result"]["failed"] == 1
    assert (root / "a.txt").read_bytes() == b"changed!" and not (root / "S").exists()


def test_extension_filter_non_selected_untouched(env):
    app, c, root, db = env
    from filesorter.extfilter import parse_allow_list
    flt = ExtFilter(ExtFilterMode.ALLOW, parse_allow_list([".pdf"]))
    sid, _ = make_scan(db, root, [
        row("x.pdf", b"pdf", dest="S/x.pdf"),
        row("y.jpg", b"jpg", sel=False),
        row("sub/z.docx", b"docx", sel=False),
    ], ext_filter=flt)
    before = snapshot(root)
    j = wait(c, c.post("/api/batches", json={"scan_id": sid}, headers=hdr(c)).json()["job_id"])
    assert j["result"]["executed"] == 1
    after = snapshot(root)
    for rel in ("y.jpg", os.path.join("sub", "z.docx")):
        assert after[rel] == before[rel]


def test_second_concurrent_execute_gets_409(env):
    app, c, root, db = env
    sid, _ = make_scan(db, root, [row("a.txt", b"aaa", dest="S/a.txt")])
    gate = threading.Event()
    app.state.jobs.submit("blocker", lambda job: gate.wait(10))
    try:
        r = c.post("/api/batches", json={"scan_id": sid}, headers=hdr(c))
        assert r.status_code == 409
        assert (root / "a.txt").exists()
    finally:
        gate.set()
    # once the worker is free the same request is accepted
    for _ in range(100):
        if not app.state.jobs.busy():
            break
        time.sleep(0.02)
    r = c.post("/api/batches", json={"scan_id": sid}, headers=hdr(c))
    assert r.status_code == 202
    assert wait(c, r.json()["job_id"])["result"]["executed"] == 1


def test_quarantine_writes_manifest_and_undo(env):
    app, c, root, db = env
    sid, _ = make_scan(db, root, [row("dup.txt", b"dupdata", action="quarantine")])
    before = snapshot(root)
    j = wait(c, c.post("/api/batches", json={"scan_id": sid}, headers=hdr(c)).json()["job_id"])
    assert j["result"]["executed"] == 1 and j["result"]["warnings"] == []
    bid = j["result"]["batch_id"]
    manifest = root / "_FileSorter_Quarantine" / str(bid) / "manifest.json"
    assert manifest.exists()
    data = json.loads(manifest.read_text(encoding="utf-8"))
    assert len(data["entries"]) == 1 and data["entries"][0]["original_path"].endswith("dup.txt")
    assert not (root / "dup.txt").exists()
    uj = wait(c, c.post(f"/api/batches/{bid}/undo", headers=hdr(c)).json()["job_id"])
    assert uj["result"]["undone"] == 1
    assert (root / "dup.txt").read_bytes() == b"dupdata"
    assert snapshot(root).get("dup.txt") == before["dup.txt"]
    # everything restored: the manifest and the quarantine folder are deliberately removed
    assert not manifest.exists()
    assert not (root / "_FileSorter_Quarantine").exists()


def test_undo_entry_and_conflict_reported_faithfully(env):
    app, c, root, db = env
    sid, _ = make_scan(db, root, [
        row("a.txt", b"aaa", dest="S/a.txt"),
        row("b.txt", b"bbb", dest="S/b.txt"),
    ])
    j = wait(c, c.post("/api/batches", json={"scan_id": sid}, headers=hdr(c)).json()["job_id"])
    bid = j["result"]["batch_id"]
    rows = [x for x in c.get(f"/api/batches/{bid}").json()["journal"] if x["op"] == "move"]
    ja = next(x for x in rows if x["src_path"].endswith("a.txt"))
    jb = next(x for x in rows if x["src_path"].endswith("b.txt"))

    # single-entry undo
    uj = wait(c, c.post(f"/api/journal/{ja['id']}/undo", headers=hdr(c)).json()["job_id"])
    assert uj["result"]["undone"] == 1 and (root / "a.txt").read_bytes() == b"aaa"
    assert c.post(f"/api/journal/{ja['id']}/undo", headers=hdr(c)).status_code == 409
    assert c.post("/api/journal/99999/undo", headers=hdr(c)).status_code == 404

    # occupy b's original path: undo must report the conflict and not overwrite
    (root / "b.txt").write_bytes(b"squatter")
    uj = wait(c, c.post(f"/api/batches/{bid}/undo", headers=hdr(c)).json()["job_id"])
    assert uj["status"] == "completed"
    assert uj["result"]["failed"] == 1 and uj["result"]["undone"] == 0
    assert str(jb["id"]) in uj["result"]["errors"]
    assert (root / "b.txt").read_bytes() == b"squatter"
    assert (root / "S/b.txt").read_bytes() == b"bbb"


def test_attention_lists_needs_attention_rows(env):
    app, c, root, db = env
    assert c.get("/api/attention").json() == []
    sid, _ = make_scan(db, root, [row("a.txt", b"a", dest="S/a.txt", ustat="pending")])
    conn = connect(db)
    bid = repo.create_batch(conn, sid, "execute")
    jid = repo.insert_journal(conn, bid, JournalOp.MOVE, str(root / "a.txt"), str(root / "S/a.txt"))
    from filesorter.models import JournalState
    repo.update_journal_state(conn, jid, JournalState.FAILED,
                              error="needs_attention: hash mismatch")
    jid2 = repo.insert_journal(conn, bid, JournalOp.MOVE, "x", "y")
    repo.update_journal_state(conn, jid2, JournalState.FAILED, error="plain failure")
    conn.close()
    items = c.get("/api/attention").json()
    assert [i["id"] for i in items] == [jid]
    assert items[0]["error"].startswith("needs_attention")
