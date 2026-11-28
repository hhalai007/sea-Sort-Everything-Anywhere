"""T24: safety regressions over the real HTTP API.

Invariants checked on a messy ~300 file temp tree and on small focused trees:
nothing outside the root is touched, protected files never move, nothing is ever overwritten,
every file's content survives, forged approvals are stopped by the guard, hostile destination
edits and bad requests are refused. Temp dirs only; the real claude CLI is never involved.
"""
from __future__ import annotations

import contextlib
import hashlib
import os
import time
from collections import Counter
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.e2e.test_full_flow import (
    BASE,
    PORT,
    TOKEN,
    _locked_map,
    _rmtree_long,
    build_messy_tree,
    client_for,
    hashes,
    snapshot,
    strip_quarantine_manifests,
)
from tests.helpers.winfs import FILE_ATTRIBUTE_REPARSE_POINT, get_attributes, hold_exclusive_lock

from filesorter import config
from filesorter.api.app import create_app
from filesorter.db import repo
from filesorter.db.connection import connect
from filesorter.ops.batch import run_batch

pytestmark = pytest.mark.windows

OLD = 1_600_000_000


# --------------------------------------------------------------------------- shared run state


class Run:
    pass


@pytest.fixture(scope="module")
def run(tmp_path_factory):
    """Messy tree, scanned, planned, approved (non-blocked) and executed once; app stays up."""
    tmp = tmp_path_factory.mktemp("safety")
    home = tmp / "_home"
    home.mkdir()
    old_home = os.environ.get("FILESORTER_HOME")
    os.environ["FILESORTER_HOME"] = str(home)
    m = build_messy_tree(tmp)
    r = Run()
    r.m, r.root, r.outside = m, m.root, m.outside
    r.before = snapshot(m.root)
    r.outside_before = snapshot(m.outside)
    r.lk = _locked_map(m, r.before)
    with contextlib.ExitStack() as stack:
        stack.enter_context(hold_exclusive_lock(m.locked))
        _app, api, db = stack.enter_context(client_for(tmp))
        r.api, r.db = api, db
        r.sid = api.scan_and_plan(m.root)
        r.props = api.proposals(r.sid)
        api.approve_all_non_blocked(r.sid, (m.long_rel,))
        r.approved = [p for p in api.proposals(r.sid) if p["user_status"] == "approved"]
        res = api.execute(r.sid)
        r.bid = res["batch_id"]
        r.exec_result = res
        r.after = snapshot(m.root, r.lk)
        conn = connect(db)
        r.journal = [dict(x) for x in repo.list_journal(conn, r.bid)]
        conn.close()
        yield r
    if old_home is None:
        os.environ.pop("FILESORTER_HOME", None)
    else:
        os.environ["FILESORTER_HOME"] = old_home
    with contextlib.suppress(OSError):
        os.rmdir(m.root / "link_out")
    with contextlib.suppress(Exception):
        _rmtree_long(m.root)


def rel(run_: Run, p: str) -> str:
    return os.path.relpath(p, run_.root)


# --------------------------------------------------------------------------- read-only checks


def test_run_really_moved_and_quarantined_files(run):
    assert run.exec_result["executed"] > 100, run.exec_result
    assert run.exec_result["failed"] == 0, run.exec_result["errors"]
    actions = Counter(p["action"] for p in run.approved)
    assert actions["move"] > 100 and actions["quarantine"] > 0, actions


def test_outside_directory_never_touched(run):
    assert snapshot(run.outside) == run.outside_before
    assert (run.root / "link_out").is_dir()
    attrs = get_attributes(run.root / "link_out")
    assert attrs & FILE_ATTRIBUTE_REPARSE_POINT, "junction must still be a junction"
    # the junction target is reachable only through the junction; nothing listed from it
    conn = connect(run.db)
    listed = [r["abs_path"] for r in conn.execute("SELECT abs_path FROM files")]
    conn.close()
    assert not any(os.sep + "link_out" + os.sep in p for p in listed)
    assert not any("secret" in p for p in listed)
    for j in run.journal:
        for key in ("src_path", "dst_path"):
            assert os.path.commonpath([run.root, j[key]]) == str(run.root)
            assert os.sep + "link_out" not in j[key]


def test_protected_files_never_moved(run):
    for relp in run.m.protected:
        assert run.after[relp] == run.before[relp], f"protected entry changed: {relp}"
    moved_srcs = {rel(run, j["src_path"]) for j in run.journal if j["op"] in ("move", "quarantine")}
    assert not (moved_srcs & run.m.protected)
    # .git, node_modules, project folder and app folder contents have no approved proposal
    approved_rels = {p["file_rel_path"] for p in run.approved}
    assert not (approved_rels & run.m.protected)
    # the whole .git/node_modules/project/app trees are byte-identical, not just the sample
    for k, v in run.before.items():
        if k.startswith(("gitrepo", "webapp", "tools")) and v[0] == "file":
            assert run.after[k] == v, k


def test_nonselected_states_untouched(run):
    """Rejected / pending / keep sources are still in place, byte-identical."""
    untouched = [p for p in run.props if p["user_status"] != "approved"]
    approved_ids = {p["id"] for p in run.approved}
    for p in untouched:
        if p["id"] in approved_ids:
            continue
        r_ = p["file_rel_path"]
        assert run.after[r_] == run.before[r_], r_
    # the deliberately rejected >260 char file
    assert run.after[run.m.long_rel] == run.before[run.m.long_rel]


def test_every_files_hash_survives(run):
    b = strip_quarantine_manifests(run.before)
    a = strip_quarantine_manifests(run.after)
    assert hashes(a) == hashes(b)
    # per path: a file is either exactly where it was, or it is accounted for by a committed
    # journal row (move/quarantine) with identical content and mtime
    committed = {rel(run, j["src_path"]): j for j in run.journal
                 if j["op"] in ("move", "quarantine") and j["state"] == "committed"}
    for relp, v in b.items():
        if v[0] != "file":
            continue
        if relp in a:
            assert a[relp] == v
            continue
        j = committed[relp]
        dst = rel(run, j["dst_path"])
        assert a[dst][2] == v[2] and a[dst][3] == v[3], f"{relp} -> {dst} changed"


def test_nothing_was_overwritten(run):
    """Every committed destination was free before the batch, and no two rows share one."""
    dsts = [j["dst_path"].lower() for j in run.journal
            if j["op"] in ("move", "quarantine") and j["state"] == "committed"]
    assert len(dsts) == len(set(dsts))
    for j in run.journal:
        if j["op"] in ("move", "quarantine") and j["state"] == "committed":
            assert rel(run, j["dst_path"]) not in run.before, j["dst_path"]
    # the "name collision" files (same name, different content) all survived with content
    colls = [k for k in run.before if k.startswith("collide" + os.sep) and k.endswith("report.pdf")]
    assert len(colls) == 10
    assert hashes(run.after)[run.before[colls[0]][2]] == 1
    # and all ten distinct contents are still present
    for k in colls:
        assert hashes(run.after)[run.before[k][2]] == 1


def test_guard_codes_recorded_for_blocked_proposals(run):
    conn = connect(run.db)
    blocked = [p for p in repo.list_proposals(conn, run.sid, page_size=5000)[0]
               if p["guard_status"] == "blocked"]
    conn.close()
    codes = {f["code"] for p in blocked for f in p["guard_findings"]}
    assert {"LOCKED", "SYSTEM_FILE", "ILLEGAL_NAME"} <= codes, codes
    by_rel = {p["file_rel_path"]: p for p in blocked}
    assert by_rel[os.path.relpath(run.m.locked, run.root)]
    assert any(rel_ for rel_ in by_rel if rel_.endswith("sysfile.dat"))


# --------------------------------------------------------------------------- mutating (ordered)


def test_forged_approval_of_blocked_proposals_is_refused(run):
    """Flip every blocked proposal to approved straight in the DB (bypassing the API)."""
    conn = connect(run.db)
    props = repo.list_proposals(conn, run.sid, page_size=5000)[0]
    blocked = [p for p in props if p["guard_status"] == "blocked" and p["action"] != "keep"
               and p["user_status"] in ("pending",)]
    assert len(blocked) >= 4
    for p in blocked:
        repo.update_proposal(conn, p["id"], user_status="approved")
    conn.close()

    # first gate: the API refuses to execute a batch with blocked approved proposals
    r = run.api.post("/api/batches", {"scan_id": run.sid})
    assert r.status_code == 409
    assert set(r.json()["detail"]["blocked_proposal_ids"]) <= {p["id"] for p in blocked}
    assert snapshot(run.root, run.lk) == run.after

    # second gate: even calling the batch runner directly, the guard stops every one of them
    conn = connect(run.db)
    res = run_batch(conn, run.sid, config.Settings())
    conn.close()
    assert res.executed == 0, res
    assert res.failed + res.stale >= len(blocked) - 5
    assert snapshot(run.root, run.lk) == run.after
    for relp in run.m.protected:
        assert run.after[relp] == run.before[relp]
    assert snapshot(run.outside) == run.outside_before


def test_forged_approval_for_protected_files_with_ok_status_is_refused_by_guard(run):
    """Protected files normally get no proposal at all. Forge approved/ok proposals for them
    (inside .git, node_modules, a project folder, an app folder) and run the batch via the API:
    the authoritative execution-time guard must refuse every one."""
    conn = connect(run.db)
    in_db = {r["rel_path"] for r in conn.execute(
        "SELECT rel_path FROM files WHERE scan_id = ?", (run.sid,))}
    forged = []
    for relp in sorted(run.m.protected):
        full = run.root / relp
        if relp in in_db or not full.is_file():
            continue  # (locked/system/reserved files are stored and already blocked normally)
        st = full.stat()
        # protected=False and selected=True: the guard must not rely on these flags
        repo.insert_files(conn, run.sid, [repo.NewFile(
            rel_path=relp, abs_path=str(full), name=full.name, ext=full.suffix.lower(),
            size=st.st_size, mtime_ns=st.st_mtime_ns, selected=True)])
        fid = conn.execute("SELECT id FROM files WHERE scan_id=? AND rel_path=?",
                           (run.sid, relp)).fetchone()["id"]
        pid = repo.insert_proposal(
            conn, run.sid, fid, f"forged{fid}", "move", "Forged",
            "_Sorted/Forged/" + full.name, 0.99, "user", guard_status="ok")
        repo.update_proposal(conn, pid, user_status="approved")
        forged.append((pid, relp))
    conn.close()
    assert len(forged) >= 15, len(forged)
    res = run.api.execute(run.sid)
    assert res["executed"] == 0, res
    assert res["failed"] + res["stale"] >= len(forged)
    for _pid, relp in forged:
        assert snapshot_entry(run, relp) == run.before[relp], relp
    assert not (run.root / "_Sorted" / "Forged").exists()
    assert strip_quarantine_manifests(snapshot(run.root, run.lk)) == strip_quarantine_manifests(
        run.after)
    assert snapshot(run.outside) == run.outside_before


def snapshot_entry(run_, relp):
    return snapshot(run_.root, run_.lk)[relp]


def test_undo_never_overwrites_an_occupied_original_path(run):
    moved = [j for j in run.journal
             if j["op"] == "move" and j["state"] == "committed"
             and rel(run, j["src_path"]).startswith(("docs", "pdf"))][:2]
    assert len(moved) == 2
    j0 = moved[0]
    src = Path(j0["src_path"])
    src.write_bytes(b"squatter")  # occupy the original path
    r = run.api.post(f"/api/journal/{j0['id']}/undo")
    assert r.status_code == 202
    res = run.api.wait(r.json()["job_id"])["result"]
    assert res["undone"] == 0 and res["failed"] == 1, res
    assert src.read_bytes() == b"squatter"
    assert Path(j0["dst_path"]).exists()  # still safely at the destination
    src.unlink()
    r = run.api.post(f"/api/journal/{j0['id']}/undo")
    assert run.api.wait(r.json()["job_id"])["result"]["undone"] == 1
    assert sha(src) == run.before[rel(run, j0["src_path"])][2]


def sha(p: Path) -> str:
    return hashlib.sha256(Path(p).read_bytes()).hexdigest()


def test_final_batch_undo_restores_the_start_snapshot(run):
    u = run.api.undo_batch(run.bid)
    assert u["failed"] == 0, u
    assert u["errors"] == {}, u
    final = snapshot(run.root, run.lk)
    assert strip_quarantine_manifests(final) == strip_quarantine_manifests(run.before)
    assert snapshot(run.outside) == run.outside_before


# --------------------------------------------------------------------------- focused small trees


def make_small(tmp: Path, files: dict[str, str]) -> Path:
    root = tmp / "root"
    for relp, text in files.items():
        p = root / relp
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(text, encoding="utf-8")
        os.utime(p, (OLD, OLD))
    return root


@pytest.fixture
def small(tmp_path):
    def build(files):
        root = make_small(tmp_path, files)
        ctx = client_for(tmp_path)
        app, api, db = ctx.__enter__()
        small.ctxs.append(ctx)
        return root, api, db, app

    small.ctxs = []
    yield build
    for c in small.ctxs:
        c.__exit__(None, None, None)


def test_existing_destination_is_never_overwritten(small):
    root, api, db, _ = small({"a.pdf": "AAA", "b.pdf": "BBB"})
    sid = api.scan_and_plan(root)
    props = {p["file_rel_path"]: p for p in api.proposals(sid)}
    assert api.approve_all_non_blocked(sid)["updated"] == 2
    dest = root / props["a.pdf"]["dest_rel_path"]
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.write_text("PRECIOUS", encoding="utf-8")  # appears after planning and approval
    os.utime(dest, (OLD, OLD))
    res = api.execute(sid)
    assert res["executed"] == 1 and res["failed"] == 1, res
    assert dest.read_text(encoding="utf-8") == "PRECIOUS"
    assert (root / "a.pdf").read_text(encoding="utf-8") == "AAA"
    assert not list(root.rglob("*.fsort-partial-*"))
    prop = repo_prop(db, props["a.pdf"]["id"])
    assert prop["user_status"] == "failed"


def repo_prop(db, pid):
    conn = connect(db)
    try:
        return repo.get_proposal(conn, pid)
    finally:
        conn.close()


def test_file_changed_after_planning_is_stale_and_kept(small):
    root, api, db, _ = small({"a.pdf": "AAA", "b.pdf": "BBB"})
    sid = api.scan_and_plan(root)
    api.approve_all_non_blocked(sid)
    (root / "a.pdf").write_text("EDITED AFTER PLAN, longer", encoding="utf-8")
    os.utime(root / "a.pdf", (OLD, OLD))
    res = api.execute(sid)
    assert res["stale"] + res["failed"] == 1 and res["executed"] == 1, res
    assert (root / "a.pdf").read_text(encoding="utf-8") == "EDITED AFTER PLAN, longer"


@pytest.mark.parametrize("dest, code", [
    ("proj/inside/b.pdf", "DEST_PROTECTED"),   # destination in a project folder
    ("_FileSorter_Quarantine/9/b.pdf", "DEST_PROTECTED"),  # destination in the quarantine
    ("PDFs/b.txt", "EXTENSION_CHANGED"),           # rename into another extension
    ("PDFs/CON.pdf", "ILLEGAL_NAME"),              # reserved device name
    ("PDFs/b?.pdf", "ILLEGAL_NAME"),               # illegal character
    ("PDFs/b.pdf.", "ILLEGAL_NAME"),               # trailing dot
    ("a.pdf", "DEST_EXISTS"),                      # existing file (a.pdf would be overwritten)
])
def test_hostile_destination_edits_are_blocked_and_unapprovable(small, dest, code):
    root, api, db, _ = small({"a.pdf": "AAA", "b.pdf": "BBB", "proj/package.json": "{}"})
    before = snapshot(root)
    sid = api.scan_and_plan(root)
    prop = next(p for p in api.proposals(sid) if p["file_rel_path"] == "b.pdf")
    r = api.patch(f"/api/proposals/{prop['id']}", {"dest_rel_path": dest})
    if r.status_code == 200:
        # the edit is accepted as data, but the guard preview must block it...
        assert r.json()["guard_status"] == "blocked", r.json()
        r2 = api.patch(f"/api/proposals/{prop['id']}", {"user_status": "approved"})
        assert r2.status_code == 409  # ...and a blocked proposal cannot be approved
        codes = {f["code"] for f in r2.json()["detail"]["findings"]}
        assert code in codes, codes
    else:
        assert r.status_code in (409, 422), r.text
    assert snapshot(root) == before  # the dry run touched nothing


@pytest.mark.parametrize("dest", [
    "../escape.pdf", "..\\escape.pdf", "sub/../../escape.pdf", "C:\\Windows\\escape.pdf",
    "\\\\server\\share\\x.pdf", "/abs/x.pdf", "C:escape.pdf",
])
def test_destination_escape_attempts_are_rejected(small, dest):
    root, api, db, _ = small({"a.pdf": "AAA"})
    sid = api.scan_and_plan(root)
    prop = api.proposals(sid)[0]
    r = api.patch(f"/api/proposals/{prop['id']}", {"dest_rel_path": dest})
    assert r.status_code == 422, (dest, r.status_code, r.text)
    assert repo_prop(db, prop["id"])["dest_rel_path"] == prop["dest_rel_path"]


def test_forged_extension_filter_proposal_is_refused_by_guard(small):
    """A forged approved proposal for a non-selected extension never moves (layer 5)."""
    root, api, db, _ = small({"a.pdf": "AAA", "pic.jpg": "JPG"})
    sid = api.scan_and_plan(root, {"mode": "allow", "extensions": [".pdf"]})
    assert {p["file_rel_path"] for p in api.proposals(sid)} == {"a.pdf"}
    conn = connect(db)
    st = (root / "pic.jpg").stat()
    repo.insert_files(conn, sid, [repo.NewFile(
        rel_path="pic.jpg", abs_path=str(root / "pic.jpg"), name="pic.jpg", ext=".jpg",
        size=st.st_size, mtime_ns=st.st_mtime_ns, selected=True)])
    fid = conn.execute("SELECT id FROM files WHERE rel_path='pic.jpg'").fetchone()["id"]
    pid = repo.insert_proposal(
        conn, sid, fid, f"f{fid}", "move", "Images", "_Sorted/Images/pic.jpg", 0.9, "user",
        guard_status="ok")
    repo.update_proposal(conn, pid, user_status="approved")
    conn.close()
    res = api.execute(sid)
    assert res["executed"] == 0 and res["failed"] + res["stale"] == 1, res
    assert (root / "pic.jpg").read_text() == "JPG"
    assert not (root / "_Sorted").exists()


def test_purge_needs_exact_phrase_and_stays_inside_quarantine(small):
    root, api, db, _ = small({"x/dup.txt": "same content", "y/dup.txt": "same content",
                              "keep.pdf": "KEEP"})
    sid = api.scan_and_plan(root)
    api.approve_all_non_blocked(sid)
    api.execute(sid)
    items = api.get("/api/quarantine", params={"state": "active"}).json()
    assert len(items) == 1
    qfile = Path(items[0]["quarantine_path"])
    assert qfile.exists() and (root / "_FileSorter_Quarantine") in qfile.parents
    before = snapshot(root)
    for bad in ("purge 1 files", "PURGE 2 FILES", "PURGE 1 FILE", "", "PURGE 1 FILES "):
        r = api.post("/api/quarantine/purge", {"ids": [items[0]["id"]], "confirm": bad})
        assert r.status_code == 400, (bad, r.status_code)
    assert snapshot(root) == before
    # a quarantined file that was tampered with is not purged (hash is re-checked)
    qfile.write_text("tampered")
    r = api.post("/api/quarantine/purge", {"ids": [items[0]["id"]], "confirm": "PURGE 1 FILES"})
    res = api.wait(r.json()["job_id"])["result"]
    assert res["failed_count"] == 1 and qfile.read_text() == "tampered", res
    qfile.write_text("same content")
    os.utime(qfile, (OLD, OLD))
    r = api.post("/api/quarantine/purge", {"ids": [items[0]["id"]], "confirm": "PURGE 1 FILES"})
    res = api.wait(r.json()["job_id"])["result"]
    assert res["ok_count"] == 1, res
    assert not qfile.exists()
    kept = list(root.rglob("keep.pdf"))
    assert len(kept) == 1 and kept[0].read_text() == "KEEP"
    survivors = [p for p in root.rglob("dup.txt")]
    assert len(survivors) == 1  # the kept copy is untouched


def test_scan_root_validation_refuses_dangerous_roots(small):
    root, api, db, _ = small({"a.pdf": "AAA"})
    home = os.path.expanduser("~")
    for bad in ("C:\\", "C:\\Windows", "C:\\Program Files", home, "\\\\server\\share",
                str(root / "does_not_exist"), os.environ["FILESORTER_HOME"]):
        r = api.post("/api/scans", {"root": bad, "ext_filter": {"mode": "all"}})
        assert r.status_code == 422, (bad, r.status_code, r.text)
        r = api.post("/api/scans/prescan", {"root": bad})
        assert r.status_code == 422, (bad, r.status_code)
    # extension filter is mandatory and validated
    assert api.post("/api/scans", {"root": str(root)}).status_code == 422
    assert api.post("/api/scans", {"root": str(root), "ext_filter": {
        "mode": "allow", "extensions": []}}).status_code == 422
    assert api.post("/api/scans", {"root": str(root), "ext_filter": {
        "mode": "allow", "extensions": ["*"]}}).status_code == 422


def test_request_security_session_csrf_origin_host(tmp_path):
    root = make_small(tmp_path, {"a.pdf": "AAA"})
    before = snapshot(root)
    app = create_app(config.Settings(), tmp_path / "db" / "s.db", port=PORT, launch_token=TOKEN,
                     static_dir=tmp_path / "nostatic")
    body = {"root": str(root), "ext_filter": {"mode": "all"}}
    with TestClient(app, base_url=BASE) as anon:
        assert anon.get("/api/scans").status_code == 401  # no session
        assert anon.post("/api/scans", json=body).status_code in (401, 403)
        assert anon.get("/?t=wrong", follow_redirects=False).status_code == 403
    with TestClient(app, base_url=BASE) as c:
        assert c.get(f"/?t={TOKEN}", follow_redirects=False).status_code in (303, 404)
        tok = c.get("/api/csrf").json()["token"]
        assert c.get("/api/health").status_code == 200
        # missing CSRF header, wrong CSRF, missing/foreign Origin
        assert c.post("/api/scans", json=body, headers={"Origin": BASE}).status_code == 403
        assert c.post("/api/scans", json=body,
                      headers={"Origin": BASE, "X-CSRF-Token": "x" * 64}).status_code == 403
        assert c.post("/api/scans", json=body, headers={"X-CSRF-Token": tok}).status_code == 403
        assert c.post("/api/scans", json=body, headers={
            "X-CSRF-Token": tok, "Origin": "http://evil.example"}).status_code == 403
        assert c.post("/api/scans", json=body, headers={
            "X-CSRF-Token": tok, "Origin": "http://127.0.0.1:1"}).status_code == 403
        # DNS rebinding style Host header
        assert c.get("/api/scans", headers={"Host": "evil.example"}).status_code == 400
        assert c.get("/api/scans", headers={"Host": f"evil.example:{PORT}"}).status_code == 400
        # an API call never accepts a raw path for an operation
        for path in ("/api/batches", "/api/journal/1/undo"):
            r = c.post(path, json={"scan_id": 1, "path": str(root / "a.pdf")},
                       headers={"Origin": BASE, "X-CSRF-Token": tok})
            assert r.status_code in (404, 409, 422)
    assert snapshot(root) == before
    time.sleep(0)
