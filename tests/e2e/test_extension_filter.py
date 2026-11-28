"""T28: end-to-end extension allow-list over the real HTTP API (TestClient, tmp trees only).

Flow: prescan -> scan({.pdf,.html,.7z}) -> plan -> approve -> execute -> undo. Proves that
non-selected extensions are never listed as proposals, moved or touched, and that the guard
and DB defenses hold even when the database is tampered with.
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.helpers.tree import build_tree

from filesorter import config
from filesorter.api.app import create_app
from filesorter.db import repo
from filesorter.db.connection import connect

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
TOKEN = "t28-ext-token"
OLD = 1_600_000_000  # not "recently modified"

SELECTED_EXTS = {".pdf", ".html"}
NON_SELECTED = [
    "photo.jpg", "doc.docx", "X_files/style.css", "X_files/logo.png",
    "arch.7z.001", "arch.7z.002", "IMG_0001.CR2", "IMG_0001.xmp",
]

SPEC = {
    "a.pdf": {"content": "pdf-one", "mtime": OLD},
    "sub/b.pdf": {"content": "pdf-two-different", "mtime": OLD},
    "photo.jpg": {"content": "jpg-bytes", "mtime": OLD},
    "doc.docx": {"content": "docx-bytes", "mtime": OLD},
    "X.html": {"content": "<html>x</html>", "mtime": OLD},
    "X_files/style.css": {"content": "body{}", "mtime": OLD},
    "X_files/logo.png": {"content": "png-bytes", "mtime": OLD},
    "arch.7z.001": {"content": "part-one", "mtime": OLD},
    "arch.7z.002": {"content": "part-two", "mtime": OLD},
    "IMG_0001.CR2": {"content": "raw-bytes", "mtime": OLD},
    "IMG_0001.xmp": {"content": "<xmp/>", "mtime": OLD},
}
ALLOW = [".pdf", ".html", ".7z"]


def snapshot(root: Path) -> dict[str, tuple[str, int]]:
    """rel path -> (sha256 or '<dir>', mtime_ns) for every file and directory."""
    out: dict[str, tuple[str, int]] = {}
    for dp, dns, fns in os.walk(root):
        for d in dns:
            p = Path(dp) / d
            out[os.path.relpath(p, root) + os.sep] = ("<dir>", 0)
        for f in fns:
            p = Path(dp) / f
            out[os.path.relpath(p, root)] = (
                hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
    return out


def content_only(snap: dict[str, tuple[str, int]]) -> dict[str, str]:
    return {k: v[0] for k, v in snap.items()}


class Api:
    def __init__(self, c: TestClient) -> None:
        self.c = c
        self._h: dict[str, str] | None = None

    def hdr(self) -> dict[str, str]:
        if self._h is None:
            tok = self.c.get("/api/csrf").json()["token"]
            self._h = {"X-CSRF-Token": tok, "Origin": BASE}
        return self._h

    def get(self, url, **kw):
        return self.c.get(url, **kw)

    def post(self, url, json=None):
        return self.c.post(url, json=json, headers=self.hdr())

    def patch(self, url, json=None):
        return self.c.patch(url, json=json, headers=self.hdr())

    def wait(self, job_id: str, timeout: float = 30.0) -> dict:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            j = self.get(f"/api/jobs/{job_id}").json()
            if j["status"] in ("completed", "failed", "cancelled"):
                return j
            time.sleep(0.02)
        raise AssertionError("job timeout")

    def scan(self, root: Path, ext_filter: dict) -> int:
        r = self.post("/api/scans", {"root": str(root), "ext_filter": ext_filter})
        assert r.status_code == 200, r.text
        j = self.wait(r.json()["job_id"])
        assert j["status"] == "completed", j
        return r.json()["scan_id"]

    def plan(self, sid: int, body: dict | None = None) -> dict:
        r = self.post(f"/api/scans/{sid}/plan", body or {"provider": "rules"})
        assert r.status_code == 200, r.text
        j = self.wait(r.json()["job_id"])
        assert j["status"] == "completed", j
        return j["result"]

    def proposals(self, sid: int) -> list[dict]:
        r = self.get(f"/api/proposals?scan_id={sid}&page_size=500")
        assert r.status_code == 200, r.text
        return r.json()["items"]

    def execute(self, sid: int) -> dict:
        r = self.post("/api/batches", {"scan_id": sid})
        assert r.status_code == 202, r.text
        j = self.wait(r.json()["job_id"])
        assert j["status"] == "completed", j
        return j["result"]

    def undo(self, batch_id: int) -> dict:
        r = self.post(f"/api/batches/{batch_id}/undo")
        assert r.status_code == 202, r.text
        j = self.wait(r.json()["job_id"])
        assert j["status"] == "completed", j
        return j["result"]


@pytest.fixture
def world(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    build_tree(root, SPEC)
    db = tmp_path / "db" / "t.db"
    app = create_app(config.Settings(), db, port=PORT, launch_token=TOKEN,
                     static_dir=tmp_path / "nostatic")
    with TestClient(app, base_url=BASE) as c:
        assert c.get(f"/?t={TOKEN}", follow_redirects=False).status_code in (303, 404)
        yield Api(c), root, db


def name_ext(p: dict) -> str:
    return os.path.splitext(p["file_name"])[1].lower()


# ------------------------------------------------------------------------------ main flow


def test_prescan_counts_are_correct_and_read_only(world):
    api, root, _ = world
    before = snapshot(root)
    r = api.post("/api/scans/prescan", {"root": str(root)})
    assert r.status_code == 200, r.text
    j = api.wait(r.json()["job_id"])
    assert j["status"] == "completed", j
    res = j["result"]
    by = {e["ext"]: e["count"] for e in res["extensions"]}
    assert by == {
        ".pdf": 2, ".jpg": 1, ".docx": 1, ".html": 1, ".css": 1, ".png": 1,
        ".001": 1, ".002": 1, ".cr2": 1, ".xmp": 1,
    }
    assert res["total_files"] == len(SPEC) and res["truncated"] is False
    sizes = {e["ext"]: e["bytes"] for e in res["extensions"]}
    assert sizes[".pdf"] == len("pdf-one") + len("pdf-two-different")
    assert snapshot(root) == before  # prescan changed nothing (content and mtimes)
    assert api.get("/api/scans").json() == []  # and wrote no scan rows


def test_full_flow_scan_plan_approve_execute_undo(world):
    api, root, db = world
    initial = snapshot(root)

    sid = api.scan(root, {"mode": "allow", "extensions": ALLOW})
    detail = api.get(f"/api/scans/{sid}").json()
    assert detail["ext_filter"] == {"mode": "allow", "extensions": [".7z", ".html", ".pdf"]}
    assert detail["partial_bundle_count"] == 1  # X.html selected, X_files/* not
    assert snapshot(root) == initial  # scanning is read only

    # DB: exactly the pdf/html rows are selected; the rest are recorded but unselected
    conn = connect(db)
    rows = conn.execute("SELECT rel_path, ext, selected FROM files WHERE scan_id=?",
                        (sid,)).fetchall()
    conn.close()
    selected = {r["rel_path"] for r in rows if r["selected"]}
    assert {os.path.splitext(p)[1].lower() for p in selected} == SELECTED_EXTS
    assert selected == {"a.pdf", os.path.join("sub", "b.pdf"), "X.html"}

    # plan: only pdf/html are proposed
    res = api.plan(sid)
    assert res["provider_used"] == "rules"
    props = api.proposals(sid)
    assert {name_ext(p) for p in props} == SELECTED_EXTS
    names = {p["file_name"] for p in props}
    assert names == {"a.pdf", "b.pdf", "X.html"}
    for forbidden in ("photo.jpg", "doc.docx", "style.css", "logo.png", "arch.7z.001",
                      "arch.7z.002", "IMG_0001.CR2", "IMG_0001.xmp"):
        assert forbidden not in names
        assert not any(forbidden in str(p.get("dest_rel_path")) for p in props)
    assert all(p["user_status"] == "pending" for p in props)
    assert snapshot(root) == initial  # plan is a dry run

    # the html bundle proposal is blocked BUNDLE_PARTIAL_SELECTION; nothing from 7z is proposed
    html = next(p for p in props if p["file_name"] == "X.html")
    assert html["guard_status"] == "blocked"
    assert "BUNDLE_PARTIAL_SELECTION" in {f["code"] for f in html["guard_findings"]}
    assert not any("7z" in p["file_name"] for p in props)
    others = [p for p in props if p["file_name"] != "X.html"]
    assert all(p["guard_status"] != "blocked" for p in others) and len(others) == 2

    # approve all non-blocked; the blocked one cannot be approved
    r = api.post("/api/proposals/bulk", {"filter": {"scan_id": sid}, "user_status": "approved"})
    assert r.status_code == 200 and r.json()["updated"] == 2
    assert r.json()["skipped_blocked"] == 1
    assert api.patch(f"/api/proposals/{html['id']}",
                     {"user_status": "approved"}).status_code == 409

    # execute: pdfs move, everything else is byte-identical and in place
    res = api.execute(sid)
    assert res["executed"] == 2 and res["failed"] == 0 and res["stale"] == 0
    after = snapshot(root)
    assert not (root / "a.pdf").exists() and not (root / "sub" / "b.pdf").exists()
    untouched = [*NON_SELECTED, "X.html"]
    for rel in untouched:
        key = os.path.normpath(rel)
        assert after[key] == initial[key], f"{rel} was touched"  # incl. mtime
    assert (root / "X_files" / "style.css").read_bytes() == b"body{}"
    moved = {k for k in after if k not in initial and not k.endswith(os.sep)}
    assert {os.path.splitext(k)[1] for k in moved} == {".pdf"} and len(moved) == 2

    # undo restores the original snapshot exactly
    u = api.undo(res["batch_id"])
    assert u["undone"] == 2 and u["errors"] == {}
    assert content_only(snapshot(root)) == content_only(initial)


def test_filter_all_would_have_selected_everything(world):
    """Control: with mode=all the same tree selects every file (the filter is what limits it)."""
    api, root, db = world
    sid = api.scan(root, {"mode": "all"})
    conn = connect(db)
    n = conn.execute("SELECT COUNT(*) c FROM files WHERE scan_id=? AND selected=1",
                     (sid,)).fetchone()["c"]
    conn.close()
    assert n == len(SPEC)


# ------------------------------------------------------------------------------ defense in depth


def _planned(api, root):
    sid = api.scan(root, {"mode": "allow", "extensions": ALLOW})
    api.plan(sid)
    return sid, {p["file_name"]: p for p in api.proposals(sid)}


def test_forged_approval_of_blocked_bundle_proposal_is_refused(world):
    api, root, db = world
    initial = snapshot(root)
    sid, props = _planned(api, root)
    html = props["X.html"]
    assert html["guard_status"] == "blocked"

    conn = connect(db)
    repo.update_proposal(conn, html["id"], user_status="approved")  # forged: skips the API
    # first line of defense: the API refuses to run a blocked proposal
    r = api.post("/api/batches", {"scan_id": sid})
    assert r.status_code == 409
    assert html["id"] in r.json()["detail"]["blocked_proposal_ids"]
    assert snapshot(root) == initial

    # forge the stored guard verdict as well: the execution-time guard must still refuse
    repo.update_proposal(conn, html["id"], guard_status="ok", guard_findings=[])
    res = api.execute(sid)
    assert res["executed"] == 0 and res["failed"] + res["stale"] == 1
    assert "BUNDLE_PARTIAL_SELECTION" in " ".join(res["errors"].values())
    assert repo.get_proposal(conn, html["id"])["user_status"] in ("failed", "stale")
    conn.close()
    assert snapshot(root) == initial  # html and its _files assets untouched, nothing created


def test_forged_proposal_for_non_selected_jpg_is_refused(world):
    api, root, db = world
    initial = snapshot(root)
    sid, props = _planned(api, root)
    jpg = root / "photo.jpg"

    conn = connect(db)
    # a non-selected jpg is not even recorded in the files table ...
    assert conn.execute("SELECT 1 FROM files WHERE scan_id=? AND name='photo.jpg'",
                        (sid,)).fetchone() is None
    # ... and the DB trigger refuses a proposal for a recorded-but-unselected file (css asset)
    jrow = conn.execute("SELECT id, selected FROM files WHERE scan_id=? AND name='style.css'",
                        (sid,)).fetchone()
    assert jrow is not None and jrow["selected"] == 0
    with pytest.raises(sqlite3.IntegrityError, match="non-selected"):
        repo.insert_proposal(conn, sid, jrow["id"], f"file:{jrow['id']}", "move", "Other",
                             "Other/style.css", 0.9, "forged", guard_status="ok")

    # forge a selected=1 row for the jpg (a scanner bug / tampered DB) and an approved proposal
    st = jpg.stat()
    repo.insert_files(conn, sid, [repo.NewFile(
        rel_path="photo.jpg", abs_path=str(jpg), name="photo.jpg", ext=".jpg", size=st.st_size,
        mtime_ns=st.st_mtime_ns, selected=True)])
    fid = conn.execute("SELECT MAX(id) m FROM files WHERE scan_id=?", (sid,)).fetchone()["m"]
    forged = repo.insert_proposal(conn, sid, fid, f"file:{fid}", "move", "Images",
                                  "Images/photo.jpg", 0.99, "forged", guard_status="ok")
    repo.update_proposal(conn, forged, user_status="approved")

    res = api.execute(sid)
    assert res["executed"] == 0 and res["failed"] + res["stale"] == 1
    assert "EXTENSION_NOT_SELECTED" in " ".join(res["errors"].values())
    assert repo.get_proposal(conn, forged)["user_status"] in ("failed", "stale")
    conn.close()
    assert snapshot(root) == initial
    assert jpg.read_bytes() == b"jpg-bytes" and not (root / "Images").exists()

    # same forged jpg proposal via a quarantine action is refused too
    conn = connect(db)
    repo.update_proposal(conn, forged, user_status="approved", action="quarantine",
                         dest_rel_path=None)
    res = api.execute(sid)
    assert res["executed"] == 0
    conn.close()
    assert snapshot(root) == initial


def test_db_refuses_filter_update_and_non_selected_proposals(world):
    api, root, db = world
    sid, _ = _planned(api, root)
    conn = connect(db)
    for sql in (
        "UPDATE scans SET ext_filter_mode='all' WHERE id=?",
        "UPDATE scans SET include_extensions_json='[\".jpg\"]' WHERE id=?",
    ):
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(sql, (sid,))
    with pytest.raises(ValueError):
        repo.update_scan(conn, sid, ext_filter_mode="all")  # not an updatable column either
    conn.close()
    # the stored filter is unchanged
    d = api.get(f"/api/scans/{sid}").json()
    assert d["ext_filter"] == {"mode": "allow", "extensions": [".7z", ".html", ".pdf"]}


def test_tampered_destination_extension_is_refused_at_every_layer(world):
    api, root, db = world
    initial = snapshot(root)
    sid, props = _planned(api, root)
    a = props["a.pdf"]

    # API layer: an edit that changes the extension is blocked and cannot be approved
    r = api.patch(f"/api/proposals/{a['id']}", {"dest_rel_path": "Images/a.jpg"})
    assert r.status_code == 200 and r.json()["guard_status"] == "blocked"
    assert "EXTENSION_CHANGED" in {f["code"] for f in r.json()["guard_findings"]}
    assert api.patch(f"/api/proposals/{a['id']}",
                     {"user_status": "approved"}).status_code == 409

    # DB layer: force the tampered destination to approved with a fake "ok" verdict
    conn = connect(db)
    repo.update_proposal(conn, a["id"], guard_status="ok", guard_findings=[],
                         user_status="approved", dest_rel_path="Images/a.jpg")
    res = api.execute(sid)
    assert res["executed"] == 0 and res["failed"] + res["stale"] == 1
    assert "EXTENSION_CHANGED" in " ".join(res["errors"].values())
    conn.close()
    assert snapshot(root) == initial
    assert not (root / "Images").exists()


def test_partial_bundle_selection_cannot_move_any_member(world):
    api, root, db = world
    initial = snapshot(root)
    sid = api.scan(root, {"mode": "allow", "extensions": [".html"]})
    api.plan(sid)
    props = api.proposals(sid)
    assert [p["file_name"] for p in props] == ["X.html"]
    assert props[0]["guard_status"] == "blocked"
    r = api.post("/api/proposals/bulk", {"filter": {"scan_id": sid}, "user_status": "approved"})
    assert r.json()["updated"] == 0 and r.json()["skipped_blocked"] == 1
    assert api.post("/api/batches", {"scan_id": sid}).status_code == 409  # nothing approved
    assert snapshot(root) == initial


def test_selecting_the_whole_bundle_moves_it_together_and_undo_restores(world):
    api, root, _ = world
    initial = snapshot(root)
    sid = api.scan(root, {"mode": "allow", "extensions": [".html", ".css", ".png"]})
    assert api.get(f"/api/scans/{sid}").json()["partial_bundle_count"] == 0
    api.plan(sid)
    props = api.proposals(sid)
    assert {p["file_name"] for p in props} == {"X.html", "style.css", "logo.png"}
    assert all(p["guard_status"] != "blocked" for p in props)
    api.post("/api/proposals/bulk", {"filter": {"scan_id": sid}, "user_status": "approved"})
    res = api.execute(sid)
    assert res["executed"] == 3 and res["failed"] == 0
    after = snapshot(root)
    for rel in ("photo.jpg", "doc.docx", "a.pdf", os.path.join("sub", "b.pdf"),
                "arch.7z.001", "arch.7z.002", "IMG_0001.CR2", "IMG_0001.xmp"):
        assert after[rel] == initial[rel]
    api.undo(res["batch_id"])
    assert content_only(snapshot(root)) == content_only(initial)


def test_sidecar_pair_and_split_set_untouched_when_only_other_types_selected(world):
    api, root, _ = world
    initial = snapshot(root)
    sid = api.scan(root, {"mode": "allow", "extensions": [".jpg", ".7z"]})
    api.plan(sid)
    props = api.proposals(sid)
    assert {p["file_name"] for p in props} == {"photo.jpg"}  # .7z alone matches no file
    api.post("/api/proposals/bulk", {"filter": {"scan_id": sid}, "user_status": "approved"})
    res = api.execute(sid)
    assert res["failed"] == 0
    after = snapshot(root)
    for rel in ("arch.7z.001", "arch.7z.002", "IMG_0001.CR2", "IMG_0001.xmp", "doc.docx"):
        assert after[rel] == initial[rel]
    api.undo(res["batch_id"])
    assert content_only(snapshot(root)) == content_only(initial)
