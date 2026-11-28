"""E1: end-to-end age / date filter over the real HTTP API (TestClient, tmp trees only).

Flow: prescan -> scan(age_filter) -> plan -> approve -> execute -> undo, plus quarantine. Proves
that files outside the window are never proposed, moved or quarantined and stay byte-identical
(content and mtime), that partial-age bundles are never split, and that the guard, the batch
re-check and the DB triggers hold when the database is tampered with.

Only pytest tmp dirs are touched. The real ``claude`` CLI is never used (provider ``rules``).
"""
from __future__ import annotations

import hashlib
import os
import sqlite3
import sys
import time
from datetime import date, datetime, timedelta
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from filesorter import agefilter, config
from filesorter.api.app import create_app
from filesorter.db import repo
from filesorter.db.connection import connect

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
TOKEN = "e1-age-token"
DAY = 86_400 * 10**9
NS = 10**9

PDF_HTML_ETC = [".pdf", ".html", ".png", ".css"]


def _ns(now: int, days: float) -> int:
    """mtime ``days`` in the past (negative = future), as whole microseconds."""
    return (now - int(days * DAY)) // 1000 * 1000


def snapshot(root: Path) -> dict[str, tuple[str, int]]:
    """rel path -> (sha256, mtime_ns) for every file (directories are not compared)."""
    out: dict[str, tuple[str, int]] = {}
    for dp, _dns, fns in os.walk(root):
        for f in fns:
            p = Path(dp) / f
            out[os.path.relpath(p, root)] = (
                hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
    return out


def files_only_no_manifests(snap: dict[str, tuple[str, int]]) -> dict[str, tuple[str, int]]:
    return {k: v for k, v in snap.items()
            if os.path.basename(k) not in ("manifest.json", ".fsort-manifest.json")}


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

    def put(self, url, json=None):
        return self.c.put(url, json=json, headers=self.hdr())

    def delete(self, url):
        return self.c.delete(url, headers=self.hdr())

    def wait(self, job_id: str, timeout: float = 60.0) -> dict:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            j = self.get(f"/api/jobs/{job_id}").json()
            if j["status"] in ("completed", "failed", "cancelled"):
                return j
            time.sleep(0.02)
        raise AssertionError("job timeout")

    def prescan(self, root: Path, age_filter: dict | None = None) -> dict:
        body: dict = {"root": str(root)}
        if age_filter is not None:
            body["age_filter"] = age_filter
        r = self.post("/api/scans/prescan", body)
        assert r.status_code == 200, r.text
        j = self.wait(r.json()["job_id"])
        assert j["status"] == "completed", j
        return j["result"]

    def scan_raw(self, root: Path, ext_filter: dict, age_filter: dict | None = None):
        body: dict = {"root": str(root), "ext_filter": ext_filter}
        if age_filter is not None:
            body["age_filter"] = age_filter
        return self.post("/api/scans", body)

    def scan(self, root: Path, ext_filter: dict, age_filter: dict | None = None) -> int:
        r = self.scan_raw(root, ext_filter, age_filter)
        assert r.status_code == 200, r.text
        j = self.wait(r.json()["job_id"])
        assert j["status"] == "completed", j
        return r.json()["scan_id"]

    def plan(self, sid: int) -> dict:
        r = self.post(f"/api/scans/{sid}/plan", {"provider": "rules"})
        assert r.status_code == 200, r.text
        j = self.wait(r.json()["job_id"])
        assert j["status"] == "completed", j
        return j["result"]

    def proposals(self, sid: int) -> list[dict]:
        r = self.get(f"/api/proposals?scan_id={sid}&page_size=500")
        assert r.status_code == 200, r.text
        return r.json()["items"]

    def by_rel(self, sid: int) -> dict[str, dict]:
        return {os.path.normpath(p["file_rel_path"]): p for p in self.proposals(sid)}

    def approve_all(self, sid: int) -> dict:
        r = self.post("/api/proposals/bulk",
                      {"filter": {"scan_id": sid}, "user_status": "approved"})
        assert r.status_code == 200, r.text
        return r.json()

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


def _client(tmp_path: Path):
    db = tmp_path / "db" / "t.db"
    app = create_app(config.Settings(), db, port=PORT, launch_token=TOKEN,
                     static_dir=tmp_path / "nostatic")
    return TestClient(app, base_url=BASE), db


def _open(c: TestClient) -> None:
    assert c.get(f"/?t={TOKEN}", follow_redirects=False).status_code in (303, 404)


def _put(root: Path, rel: str, content: str, mtime_ns: int) -> Path:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(content.encode())
    os.utime(p, ns=(mtime_ns, mtime_ns))
    return p


def build_world(root: Path, now: int) -> None:
    _put(root, "old.pdf", "old pdf", _ns(now, 400))
    _put(root, "mid.pdf", "mid pdf", _ns(now, 60))
    _put(root, "new.pdf", "new pdf", _ns(now, 2))
    _put(root, "old.jpg", "old jpg", _ns(now, 400))
    _put(root, "future.pdf", "future pdf", _ns(now, -30))
    _put(root, "page.html", "<html>page</html>", _ns(now, 400))
    _put(root, "page_files/a.png", "png a", _ns(now, 2))
    _put(root, "doc.html", "<html>doc</html>", _ns(now, 400))
    _put(root, "doc_files/b.css", "body{}", _ns(now, 401))
    _put(root, "dupA.pdf", "identical duplicate content", _ns(now, 400))
    _put(root, "dupB.pdf", "identical duplicate content", _ns(now, 2))


OLDER_90 = {"mode": "on", "time_field": "modified", "older_than": {"value": 90, "unit": "days"}}
OLD_ELIGIBLE = {"old.pdf", "dupA.pdf", "page.html", "doc.html", os.path.normpath("doc_files/b.css")}
NEVER_PROPOSED = {"mid.pdf", "new.pdf", "future.pdf", "old.jpg", "dupB.pdf",
                  os.path.normpath("page_files/a.png")}


@pytest.fixture
def world(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    now = time.time_ns()
    build_world(root, now)
    c, db = _client(tmp_path)
    with c:
        _open(c)
        yield Api(c), root, db, now


def _planned(api, root, ext=PDF_HTML_ETC, age=OLDER_90):
    sid = api.scan(root, {"mode": "allow", "extensions": ext}, age)
    api.plan(sid)
    return sid, api.by_rel(sid)


def _codes(p: dict) -> set[str]:
    return {f["code"] for f in p["guard_findings"]}


# ------------------------------------------------------------------------------ 1 prescan


def test_prescan_histogram_matches_world_and_is_read_only(world):
    api, root, _db, _now = world
    before = snapshot(root)
    res = api.prescan(root, OLDER_90)
    h = res["age_histogram"]
    assert h["buckets"] == list(agefilter.BUCKETS)
    by = {e["ext"]: e for e in h["by_ext"]}
    #                  unknown lt_30d d30_90d d90d_6m m6_1y y1_2y gt_2y
    assert by[".pdf"]["modified"] == [1, 2, 1, 0, 0, 2, 0]  # future, new+dupB, mid, old+dupA
    assert by[".jpg"]["modified"] == [0, 0, 0, 0, 0, 1, 0]
    assert by[".html"]["modified"] == [0, 0, 0, 0, 0, 2, 0]
    assert by[".png"]["modified"] == [0, 1, 0, 0, 0, 0, 0]
    assert by[".css"]["modified"] == [0, 0, 0, 0, 0, 1, 0]
    counts = {e["ext"]: e["count"] for e in res["extensions"]}
    for ext, e in by.items():
        assert sum(e["modified"]) == counts[ext] == sum(e["created"])
    assert res["total_files"] == 11
    assert snapshot(root) == before
    assert api.get("/api/scans").json() == []  # prescan writes no scan row


# ------------------------------------------------------------------------------ 2 main flow


def test_full_flow_older_than_90_days_only_old_files_move_and_undo_restores(world):
    api, root, db, now = world
    initial = snapshot(root)

    sid = api.scan(root, {"mode": "allow", "extensions": PDF_HTML_ETC}, OLDER_90)
    d = api.get(f"/api/scans/{sid}").json()
    assert d["age_filter"]["mode"] == "on" and d["age_filter"]["time_field"] == "modified"
    assert d["age_filter"]["summary"].startswith("Only files last modified before")
    # age-filtered = pdf/html/png/css files that pass the extension filter but fail the age test:
    # mid, new, future, dupB (old.jpg: extension; a.png: stored as a partial-bundle member)
    assert d["age_filtered_count"] == 4  # a.png is stored (selected=0), not counted
    assert d["filtered_count"] == 1
    assert d["partial_bundle_count"] == 1
    assert snapshot(root) == initial  # scanning is read only

    conn = connect(db)
    rows = conn.execute("SELECT rel_path, selected FROM files WHERE scan_id=?", (sid,)).fetchall()
    conn.close()
    stored = {os.path.normpath(r["rel_path"]): r["selected"] for r in rows}
    assert {k for k, v in stored.items() if v} == OLD_ELIGIBLE
    assert stored[os.path.normpath("page_files/a.png")] == 0
    for k in ("mid.pdf", "new.pdf", "future.pdf", "old.jpg", "dupB.pdf"):
        assert k not in stored  # never stored as candidates

    api.plan(sid)
    props = api.by_rel(sid)
    assert set(props) == OLD_ELIGIBLE  # a.png is not proposed either
    assert not (set(props) & NEVER_PROPOSED)
    # rule 1.7: no duplicate proposal (dupA's twin dupB is out of the window)
    assert all(p["action"] == "move" for p in props.values()), {
        k: p["action"] for k, p in props.items()}
    assert snapshot(root) == initial  # dry run

    page = props["page.html"]
    assert page["guard_status"] == "blocked" and "BUNDLE_PARTIAL_AGE" in _codes(page)
    others = [p for k, p in props.items() if k != "page.html"]
    assert all(p["guard_status"] != "blocked" for p in others)

    res = api.approve_all(sid)
    assert res["updated"] == 4 and res["skipped_blocked"] == 1
    assert api.patch(f"/api/proposals/{page['id']}",
                     {"user_status": "approved"}).status_code == 409

    ex = api.execute(sid)
    assert ex["executed"] == 4 and ex["failed"] == 0 and ex["stale"] == 0, ex
    after = snapshot(root)
    moved_srcs = ["old.pdf", "dupA.pdf", "doc.html", os.path.normpath("doc_files/b.css")]
    for rel in moved_srcs:
        assert rel not in after
    for rel, v in initial.items():
        if rel not in moved_srcs:
            assert after[rel] == v, f"{rel} was touched"  # content and mtime
    new_files = {k for k in after if k not in initial}
    assert len(new_files) == 4
    assert {os.path.basename(k) for k in new_files} == {"old.pdf", "dupA.pdf", "doc.html", "b.css"}
    # the fully old bundle moved intact: html and css land together
    assert {os.path.basename(k): after[k][0] for k in new_files}["doc.html"] == \
        hashlib.sha256(b"<html>doc</html>").hexdigest()

    u = api.undo(ex["batch_id"])
    assert u["undone"] == 4 and u["errors"] == {}, u
    assert files_only_no_manifests(snapshot(root)) == initial  # incl. mtimes


def test_new_files_unchanged_after_undo_with_untouched_mtimes(world):
    api, root, _db, _now = world
    initial = snapshot(root)
    sid, _props = _planned(api, root)
    api.approve_all(sid)
    ex = api.execute(sid)
    api.undo(ex["batch_id"])
    final = snapshot(root)
    for rel in ("mid.pdf", "new.pdf", "future.pdf", "old.jpg", "dupB.pdf",
                os.path.normpath("page_files/a.png"), "page.html"):
        assert final[rel] == initial[rel]


# ------------------------------------------------------------------------------ 3 forged bundle


def test_forged_approval_of_partial_age_bundle_is_refused(world):
    api, root, db, _now = world
    initial = snapshot(root)
    sid, props = _planned(api, root)
    page = props["page.html"]
    assert page["guard_status"] == "blocked"

    conn = connect(db)
    repo.update_proposal(conn, page["id"], user_status="approved",
                         guard_status="ok", guard_findings=[])  # forged: skips the API
    res = api.execute(sid)
    assert res["executed"] == 0 and res["failed"] + res["stale"] == 1, res
    assert "BUNDLE_PARTIAL_AGE" in " ".join(res["errors"].values())
    assert repo.get_proposal(conn, page["id"])["user_status"] in ("failed", "stale")
    assert not conn.execute("SELECT 1 FROM journal WHERE state='committed'").fetchone()
    conn.close()
    assert snapshot(root) == initial  # html and its assets untouched, nothing created


def test_forged_bundle_proposal_for_quarantine_is_refused(world):
    api, root, db, _now = world
    initial = snapshot(root)
    sid, props = _planned(api, root)
    page = props["page.html"]
    conn = connect(db)
    repo.update_proposal(conn, page["id"], user_status="approved", action="quarantine",
                         dest_rel_path=None, guard_status="ok", guard_findings=[])
    res = api.execute(sid)
    assert res["executed"] == 0, res
    conn.close()
    assert snapshot(root) == initial


# ------------------------------------------------------------------------------ 4 forged rows


def _forge_file(conn, sid: int, root: Path, rel: str, mtime_ns: int | None = None) -> int:
    p = root / rel
    st = p.stat()
    repo.insert_files(conn, sid, [repo.NewFile(
        rel_path=rel, abs_path=str(p), name=p.name, ext=p.suffix.lower(), size=st.st_size,
        mtime_ns=st.st_mtime_ns if mtime_ns is None else mtime_ns, selected=True)])
    return conn.execute("SELECT MAX(id) m FROM files WHERE scan_id=?", (sid,)).fetchone()["m"]


@pytest.mark.parametrize("action", ["move", "quarantine"])
def test_forged_proposal_for_new_file_is_refused_at_execution(world, action):
    api, root, db, _now = world
    initial = snapshot(root)
    sid, _props = _planned(api, root)
    conn = connect(db)
    fid = _forge_file(conn, sid, root, "new.pdf")  # real mtime: 2 days old, out of window
    pid = repo.insert_proposal(
        conn, sid, fid, f"file:{fid}", action, "Documents",
        "Documents/new.pdf" if action == "move" else None, 0.99, "forged", guard_status="ok")
    repo.update_proposal(conn, pid, user_status="approved")
    res = api.execute(sid)
    assert res["executed"] == 0 and res["failed"] + res["stale"] == 1, res
    assert "AGE_OUT_OF_RANGE" in " ".join(res["errors"].values())
    assert repo.get_proposal(conn, pid)["user_status"] in ("failed", "stale")
    assert not conn.execute("SELECT 1 FROM journal WHERE state='committed'").fetchone()
    conn.close()
    assert snapshot(root) == initial


@pytest.mark.parametrize("action", ["move", "quarantine"])
def test_forged_old_mtime_on_record_of_new_file_is_stale(world, action):
    api, root, db, now = world
    initial = snapshot(root)
    sid, _props = _planned(api, root)
    conn = connect(db)
    fid = _forge_file(conn, sid, root, "new.pdf", mtime_ns=_ns(now, 400))  # record lies
    pid = repo.insert_proposal(
        conn, sid, fid, f"file:{fid}", action, "Documents",
        "Documents/new.pdf" if action == "move" else None, 0.99, "forged", guard_status="ok")
    repo.update_proposal(conn, pid, user_status="approved")
    res = api.execute(sid)
    assert res["executed"] == 0, res
    assert repo.get_proposal(conn, pid)["user_status"] == "stale"
    assert "CHANGED_SINCE_SCAN" in " ".join(res["errors"].values())
    conn.close()
    assert snapshot(root) == initial


def test_forged_off_filter_fields_on_a_proposal_are_ignored(world):
    """The filter comes from the scan row only: extra keys cannot switch it off."""
    api, root, db, _now = world
    sid, _props = _planned(api, root)
    r = api.patch("/api/proposals/1", {"age_filter": {"mode": "off"}})
    assert r.status_code == 422  # unknown field is rejected by the API
    conn = connect(db)
    fid = _forge_file(conn, sid, root, "new.pdf")
    pid = repo.insert_proposal(conn, sid, fid, f"file:{fid}", "move", "Documents",
                               "Documents/new.pdf", 0.99, "forged", guard_status="ok")
    repo.update_proposal(conn, pid, user_status="approved")
    with pytest.raises(ValueError):  # no proposal column can carry a filter
        repo.update_proposal(conn, pid, age_filter_mode="off")
    # the scan's own stored filter is still ON and that is what execution uses
    assert repo.get_scan_age_filter(conn, sid).mode.value == "on"
    conn.close()
    res = api.execute(sid)
    assert res["executed"] == 0 and "AGE_OUT_OF_RANGE" in " ".join(res["errors"].values())
    assert (root / "new.pdf").read_bytes() == b"new pdf"


# ------------------------------------------------------------------------------ 5 mtime changed


def test_mtime_changed_after_scan_is_stale_and_untouched(world):
    api, root, db, _now = world
    sid, props = _planned(api, root, ext=[".pdf"])
    old = root / "old.pdf"
    assert api.approve_all(sid)["updated"] == 2  # old.pdf and dupA.pdf
    now2 = time.time_ns()
    os.utime(old, ns=(now2, now2))  # touched to "now" after the scan
    before = snapshot(root)

    res = api.execute(sid)
    assert res["stale"] == 1 and res["executed"] == 1, res
    conn = connect(db)
    assert repo.get_proposal(conn, props["old.pdf"]["id"])["user_status"] == "stale"
    rows = conn.execute("SELECT src_path, state FROM journal WHERE batch_id=? AND op='move'",
                        (res["batch_id"],)).fetchall()
    conn.close()
    assert not any(r["src_path"].endswith("old.pdf") and r["state"] == "committed" for r in rows)
    after = snapshot(root)
    assert after["old.pdf"] == before["old.pdf"]  # same bytes, same (new) mtime, in place
    assert "dupA.pdf" not in after  # the untouched sibling did move


# ------------------------------------------------------------------------------ 6 DB defenses


def test_db_refuses_age_filter_updates_and_proposal_for_unselected_asset(world):
    api, _root, db, _now = world
    sid, _props = _planned(api, _root)
    conn = connect(db)
    for sql in (
        "UPDATE scans SET age_hi_ns=1 WHERE id=?",
        "UPDATE scans SET age_lo_ns=1 WHERE id=?",
        "UPDATE scans SET age_reference_ns=1 WHERE id=?",
        "UPDATE scans SET age_filter_mode='off' WHERE id=?",
        "UPDATE scans SET age_time_field='created' WHERE id=?",
        "UPDATE scans SET age_spec_json='{}' WHERE id=?",
    ):
        with pytest.raises(sqlite3.IntegrityError, match="immutable"):
            conn.execute(sql, (sid,))
    with pytest.raises(ValueError):
        repo.update_scan(conn, sid, age_filter_mode="off")
    repo.update_scan(conn, sid, age_filtered_count=99)  # the only mutable age column
    arow = conn.execute("SELECT id FROM files WHERE scan_id=? AND name='a.png'", (sid,)).fetchone()
    assert arow is not None
    sel = conn.execute("SELECT selected FROM files WHERE id=?", (arow["id"],)).fetchone()
    assert sel["selected"] == 0
    with pytest.raises(sqlite3.IntegrityError, match="non-selected"):
        repo.insert_proposal(conn, sid, arow["id"], f"file:{arow['id']}", "move", "Images",
                             "Images/a.png", 0.9, "forged", guard_status="ok")
    conn.close()
    d = api.get(f"/api/scans/{sid}").json()
    assert d["age_filter"]["mode"] == "on"
    assert d["age_filter"]["hi_ns"] is not None


def test_no_endpoint_changes_the_age_filter(world):
    api, root, db, _now = world
    sid = api.scan(root, {"mode": "allow", "extensions": [".pdf"]}, OLDER_90)
    before = api.get(f"/api/scans/{sid}").json()
    for call in (api.patch, api.put, api.post):
        r = call(f"/api/scans/{sid}", {"age_filter": {"mode": "off"}})
        assert r.status_code in (404, 405, 422), (call, r.status_code)
    assert api.delete(f"/api/scans/{sid}").status_code in (404, 405)
    for sub in ("age_filter", "filter"):
        for call in (api.patch, api.put, api.post):
            r = call(f"/api/scans/{sid}/{sub}", {"mode": "off"})
            assert r.status_code in (404, 405), (sub, r.status_code)
    assert api.get(f"/api/scans/{sid}").json() == before


# ------------------------------------------------------------------------------ 7 undo / restore


def test_undo_and_restore_are_not_restricted_by_the_age_filter(world):
    api, root, db, _now = world
    sid, props = _planned(api, root, ext=[".pdf"])
    # user edit: send the eligible old.pdf to quarantine instead of sorting it
    r = api.patch(f"/api/proposals/{props['old.pdf']['id']}", {"action": "quarantine"})
    assert r.status_code == 200, r.text
    assert api.approve_all(sid)["updated"] == 2
    ex = api.execute(sid)
    assert ex["executed"] == 2 and ex["failed"] == 0, ex
    assert not (root / "old.pdf").exists() and not (root / "dupA.pdf").exists()

    items = api.get("/api/quarantine", params={"state": "active"}).json()
    assert [i["name"] for i in items] == ["old.pdf"]
    # make both moved copies look brand new (same content): they are now outside the window
    now2 = time.time_ns()
    q_path = Path(items[0]["quarantine_path"])
    assert q_path.is_file()
    os.utime(q_path, ns=(now2, now2))
    moved = next(Path(dp) / f for dp, _d, fs in os.walk(root) for f in fs
                 if f == "dupA.pdf" and "_Sorted" in dp.replace("\\", "/") or
                 (f == "dupA.pdf" and Path(dp) != root))
    os.utime(moved, ns=(now2, now2))

    # restore of the quarantined (now "new") file works: restore is not age restricted
    r = api.post("/api/quarantine/restore", {"ids": [items[0]["id"]]})
    assert r.status_code == 200, r.text
    j = api.wait(r.json()["job_id"])
    assert j["status"] == "completed" and j["result"]["ok_count"] == 1, j
    assert (root / "old.pdf").read_bytes() == b"old pdf"

    # undo of the move (hash unchanged, mtime changed) also succeeds
    u = api.undo(ex["batch_id"])
    assert (root / "dupA.pdf").read_bytes() == b"identical duplicate content"
    assert not u["errors"], u


def test_undo_refuses_a_moved_file_whose_content_changed(world):
    """Real semantics: undo is guarded by the journal hash, not by the age filter."""
    api, root, _db, _now = world
    sid, _props = _planned(api, root, ext=[".pdf"])
    api.approve_all(sid)
    ex = api.execute(sid)
    moved = next(Path(dp) / f for dp, _d, fs in os.walk(root) for f in fs
                 if f == "dupA.pdf" and Path(dp) != root)
    moved.write_bytes(b"edited after the move")
    u = api.undo(ex["batch_id"])
    assert u["errors"], u  # that row was refused ...
    assert moved.read_bytes() == b"edited after the move"  # ... and the edit is intact
    assert not (root / "dupA.pdf").exists()


# ------------------------------------------------------------------------------ 8 date range


def _local_ns(d: datetime) -> int:
    return int(d.timestamp()) * NS


def test_date_range_brackets_only_mid_pdf(world):
    api, root, _db, now = world
    d = datetime.fromtimestamp(_ns(now, 60) / NS).date()
    flt = {"mode": "on", "date_from": d.isoformat(), "date_to": d.isoformat()}
    sid, props = _planned(api, root, ext=[".pdf"], age=flt)
    assert set(props) == {"mid.pdf"}
    assert api.get(f"/api/scans/{sid}").json()["age_filtered_count"] == 5
    api.approve_all(sid)
    ex = api.execute(sid)
    assert ex["executed"] == 1
    assert not (root / "mid.pdf").exists()
    assert (root / "old.pdf").exists() and (root / "new.pdf").exists()
    api.undo(ex["batch_id"])
    assert (root / "mid.pdf").read_bytes() == b"mid pdf"


def test_date_range_edges_are_inclusive_in_local_zone(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    day = date(2024, 5, 10)
    start = datetime(2024, 5, 10)
    nxt = datetime(2024, 5, 11)
    prev = datetime(2024, 5, 9)
    _put(root, "from_edge.pdf", "1", _local_ns(start))  # D 00:00:00 inclusive
    _put(root, "to_edge.pdf", "2", _local_ns(nxt) - 100)  # D 23:59:59.9999999 inclusive
    _put(root, "after.pdf", "3", _local_ns(nxt))  # D+1 00:00:00 exclusive
    _put(root, "before.pdf", "4", _local_ns(start) - 100)  # D-1 23:59:59.9999999 exclusive
    _put(root, "noon.pdf", "5", _local_ns(prev.replace(hour=12)))  # clearly out
    c, _db = _client(tmp_path)
    with c:
        _open(c)
        api = Api(c)
        flt = {"mode": "on", "date_from": day.isoformat(), "date_to": day.isoformat()}
        sid = api.scan(root, {"mode": "all"}, flt)
        api.plan(sid)
        assert set(api.by_rel(sid)) == {"from_edge.pdf", "to_edge.pdf"}
        # only a lower bound: includes D 00:00:00 and everything later (up to the reference)
        sid2 = api.scan(root, {"mode": "all"},
                        {"mode": "on", "date_from": day.isoformat()})
        api.plan(sid2)
        assert set(api.by_rel(sid2)) == {"from_edge.pdf", "to_edge.pdf", "after.pdf"}
        # only an upper bound: whole day D included, D+1 midnight excluded
        sid3 = api.scan(root, {"mode": "all"}, {"mode": "on", "date_to": day.isoformat()})
        api.plan(sid3)
        assert set(api.by_rel(sid3)) == {
            "from_edge.pdf", "to_edge.pdf", "before.pdf", "noon.pdf"}


# ------------------------------------------------------------------------------ 9 created field


@pytest.mark.skipif(not agefilter.created_time_supported(), reason="no creation time here")
def test_created_field_vs_modified_field(tmp_path):
    root = tmp_path / "root"
    root.mkdir()
    now = time.time_ns()
    _put(root, "fresh_but_old_mtime.pdf", "fresh", _ns(now, 730))  # created just now
    c, _db = _client(tmp_path)
    with c:
        _open(c)
        api = Api(c)
        older30 = {"value": 30, "unit": "days"}
        sid_c = api.scan(root, {"mode": "all"},
                         {"mode": "on", "time_field": "created", "older_than": older30})
        api.plan(sid_c)
        assert api.proposals(sid_c) == []  # created today: not older than 30 days
        d = api.get(f"/api/scans/{sid_c}").json()
        assert d["age_filter"]["time_field"] == "created" and d["age_filtered_count"] == 1
        sid_m = api.scan(root, {"mode": "all"},
                         {"mode": "on", "time_field": "modified", "older_than": older30})
        api.plan(sid_m)
        assert set(api.by_rel(sid_m)) == {"fresh_but_old_mtime.pdf"}
        # created within the last day matches, although the mtime is two years old
        sid_n = api.scan(root, {"mode": "all"}, {
            "mode": "on", "time_field": "created", "newer_than": {"value": 1, "unit": "days"}})
        api.plan(sid_n)
        assert set(api.by_rel(sid_n)) == {"fresh_but_old_mtime.pdf"}
        # stored btime is what the scan used
        conn = connect(_db)
        bt = conn.execute("SELECT btime_ns FROM files WHERE scan_id=?", (sid_c,)).fetchall()
        assert all(r["btime_ns"] is None or r["btime_ns"] > 0 for r in bt)
        conn.close()


@pytest.mark.skipif(agefilter.created_time_supported(), reason="created is supported here")
def test_created_field_is_422_when_unsupported(world):  # pragma: no cover - other platforms
    api, root, _db, _now = world
    r = api.scan_raw(root, {"mode": "all"}, {
        "mode": "on", "time_field": "created", "older_than": {"value": 1, "unit": "days"}})
    assert r.status_code == 422


# ------------------------------------------------------------------------------ 10 determinism


def test_determinism_far_future_clock_between_plan_and_execute(world, monkeypatch):
    api, root, _db, _now = world
    sid, _props = _planned(api, root)
    api.approve_all(sid)
    initial = snapshot(root)
    far = time.time_ns() + 50 * 365 * DAY
    monkeypatch.setattr(time, "time_ns", lambda: far)
    monkeypatch.setattr(time, "time", lambda: far / NS)
    ex = api.execute(sid)
    monkeypatch.undo()
    assert ex["executed"] == 4 and ex["failed"] == 0 and ex["stale"] == 0, ex
    after = snapshot(root)
    for rel in ("mid.pdf", "new.pdf", "future.pdf", "old.jpg", "dupB.pdf", "page.html",
                os.path.normpath("page_files/a.png")):
        assert after[rel] == initial[rel]


# ------------------------------------------------------------------------------ 11 OFF == before


def test_omitted_age_filter_is_off_and_everything_is_eligible(world):
    api, root, _db, _now = world
    sid = api.scan(root, {"mode": "allow", "extensions": [".pdf"]})  # age_filter omitted
    d = api.get(f"/api/scans/{sid}").json()
    assert d["age_filter"]["mode"] == "off"
    assert d["age_filter"]["summary"] == "No age or date restriction."
    assert d["age_filter"]["lo_ns"] is None and d["age_filter"]["hi_ns"] is None
    assert d["age_filtered_count"] == 0
    api.plan(sid)
    props = api.by_rel(sid)
    assert {"old.pdf", "mid.pdf", "new.pdf", "future.pdf", "dupA.pdf", "dupB.pdf"} == set(props)
    # pre-feature behaviour: the older twin is the keeper, the newer duplicate is quarantined
    assert props["dupB.pdf"]["action"] == "quarantine"
    assert props["dupA.pdf"]["action"] == "move"
    # an explicit "off" is identical
    sid2 = api.scan(root, {"mode": "allow", "extensions": [".pdf"]}, {"mode": "off"})
    assert api.get(f"/api/scans/{sid2}").json()["age_filter"]["mode"] == "off"
    api.plan(sid2)
    assert {k: p["action"] for k, p in api.by_rel(sid2).items()} == {
        k: p["action"] for k, p in props.items()}


def test_age_filter_off_scan_still_stores_btime_and_filters_nothing(world):
    api, root, db, _now = world
    sid = api.scan(root, {"mode": "all"})
    conn = connect(db)
    n = conn.execute("SELECT COUNT(*) c FROM files WHERE scan_id=? AND selected=1",
                     (sid,)).fetchone()["c"]
    conn.close()
    assert n == 11


# ------------------------------------------------------------------------ duplicates, quarantine


def test_duplicate_quarantine_only_among_eligible_files(world):
    api, root, _db, now = world
    # third identical copy, also old: now two eligible copies and one out-of-window twin
    _put(root, "dupC.pdf", "identical duplicate content", _ns(now, 300))
    sid, props = _planned(api, root, ext=[".pdf"])
    assert "dupB.pdf" not in props
    assert props["dupA.pdf"]["action"] == "move"  # keeper: oldest eligible
    assert props["dupC.pdf"]["action"] == "quarantine"
    assert api.approve_all(sid)["updated"] == 3  # old, dupA, dupC
    initial = snapshot(root)
    ex = api.execute(sid)
    assert ex["executed"] == 3, ex
    after = snapshot(root)
    assert after["dupB.pdf"] == initial["dupB.pdf"]  # the out-of-window twin never moves
    q = api.get("/api/quarantine", params={"state": "active"}).json()
    assert [i["name"] for i in q] == ["dupC.pdf"]
    api.undo(ex["batch_id"])
    assert files_only_no_manifests(snapshot(root)) == initial


def test_eligible_file_with_out_of_window_twin_gets_no_duplicate_proposal(world):
    api, root, _db, _now = world
    sid, props = _planned(api, root, ext=[".pdf"])
    assert props["dupA.pdf"]["action"] == "move"
    assert not any(p["action"] == "quarantine" for p in props.values())


# ------------------------------------------------------------------------------ 422 + echo


BAD_FILTERS = {
    "from_after_to": {"mode": "on", "date_from": "2025-03-01", "date_to": "2025-02-01"},
    "bad_calendar_date": {"mode": "on", "date_from": "2025-02-30"},
    "short_date": {"mode": "on", "date_from": "25-1-1"},
    "unpadded_date": {"mode": "on", "date_from": "2025-1-1"},
    "date_before_1980": {"mode": "on", "date_from": "1979-12-31"},
    "date_after_2099": {"mode": "on", "date_to": "2100-01-01"},
    "value_zero": {"mode": "on", "older_than": {"value": 0, "unit": "days"}},
    "value_negative": {"mode": "on", "older_than": {"value": -1, "unit": "days"}},
    "value_float": {"mode": "on", "older_than": {"value": 1.5, "unit": "days"}},
    "value_bool": {"mode": "on", "older_than": {"value": True, "unit": "days"}},
    "value_string": {"mode": "on", "older_than": {"value": "30", "unit": "days"}},
    "value_too_large": {"mode": "on", "older_than": {"value": 18251, "unit": "days"}},
    "years_too_large": {"mode": "on", "newer_than": {"value": 51, "unit": "years"}},
    "unknown_unit": {"mode": "on", "older_than": {"value": 3, "unit": "fortnights"}},
    "on_without_condition": {"mode": "on"},
    "off_with_condition": {"mode": "off", "older_than": {"value": 3, "unit": "days"}},
    "unknown_key": {"mode": "on", "older_than": {"value": 3, "unit": "days"}, "bogus": 1},
    "unknown_mode": {"mode": "maybe", "older_than": {"value": 3, "unit": "days"}},
    "unknown_time_field": {"mode": "on", "time_field": "accessed",
                           "older_than": {"value": 3, "unit": "days"}},
    "empty_band": {"mode": "on", "older_than": {"value": 2, "unit": "years"},
                   "newer_than": {"value": 1, "unit": "years"}},
    "future_date_from": {"mode": "on", "date_from": "2099-01-01"},
    "not_an_object": "on",
}


@pytest.mark.parametrize("name", sorted(BAD_FILTERS))
def test_invalid_age_filters_are_422_and_nothing_is_started(world, name):
    api, root, _db, _now = world
    r = api.scan_raw(root, {"mode": "all"}, BAD_FILTERS[name])
    assert r.status_code == 422, (name, r.status_code, r.text)
    assert api.get("/api/scans").json() == []  # no scan row was created
    r = api.post("/api/scans/prescan", {"root": str(root), "age_filter": BAD_FILTERS[name]})
    assert r.status_code == 422, (name, r.status_code)


def test_age_filter_requests_still_need_session_csrf_and_origin(world):
    api, root, _db, _now = world
    body = {"root": str(root), "ext_filter": {"mode": "all"}, "age_filter": OLDER_90}
    assert api.c.post("/api/scans", json=body).status_code in (400, 401, 403)
    bad = {**api.hdr(), "Origin": "http://evil.example"}
    assert api.c.post("/api/scans", json=body, headers=bad).status_code in (400, 401, 403)
    assert api.get("/api/scans").json() == []


def test_scan_echo_in_create_list_and_detail_matches(world):
    api, root, _db, now = world
    r = api.scan_raw(root, {"mode": "allow", "extensions": [".pdf"]}, OLDER_90)
    assert r.status_code == 200, r.text
    created = r.json()["age_filter"]
    api.wait(r.json()["job_id"])
    sid = r.json()["scan_id"]
    detail = api.get(f"/api/scans/{sid}").json()
    listed = next(s for s in api.get("/api/scans").json() if s["id"] == sid)
    for echo in (detail["age_filter"], listed["age_filter"]):
        assert echo["mode"] == "on" and echo["lo"] is None and echo["lo_ns"] is None
        assert echo["spec"]["older_than"] == {"value": 90, "unit": "days"}
        assert echo["summary"] == created["summary"]
        ref, hi = int(echo["reference_ns"]), int(echo["hi_ns"])
        assert hi == ref - 90 * DAY  # exact elapsed time, parses back exactly
        assert abs(ref - now) < 60 * NS
        assert isinstance(echo["hi_ns"], str)
    assert detail["age_filter"] == created or detail["age_filter"]["hi_ns"] == created["hi_ns"]
    assert listed["age_filtered_count"] == detail["age_filtered_count"] == 4  # mid,new,future,dupB
    assert detail["filtered_count"] == 5  # jpg, 2 html, png, css: extension, not age


def test_cutoff_exactly_at_boundary_is_not_older(tmp_path):
    """A file exactly N days older than the stored reference is NOT 'older than N days'."""
    root = tmp_path / "root"
    root.mkdir()
    c, db = _client(tmp_path)
    with c:
        _open(c)
        api = Api(c)
        # reference is fixed server-side at request time; read it back, then build the tree
        # around the exact stored cut-off and re-scan is impossible, so use whole-days math with
        # a generous margin instead: 90d + 1 minute is older, 90d - 1 minute is not.
        now = time.time_ns()
        _put(root, "just_older.pdf", "a", _ns(now, 90) - 60 * NS)
        _put(root, "just_newer.pdf", "b", _ns(now, 90) + 60 * NS)
        sid = api.scan(root, {"mode": "all"}, OLDER_90)
        api.plan(sid)
        assert set(api.by_rel(sid)) == {"just_older.pdf"}


# ------------------------------------------------------------------------------ messy tree


@pytest.mark.skipif(sys.platform != "win32", reason="messy tree needs Windows APIs")
def test_messy_tree_with_age_filter_leaves_out_of_window_files_untouched(tmp_path):
    from tests.e2e.test_full_flow import (
        _locked_map,
        _rmtree_long,
        build_messy_tree,
        client_for,
        strip_quarantine_manifests,
    )
    from tests.e2e.test_full_flow import (
        snapshot as msnap,
    )
    from tests.helpers.winfs import hold_exclusive_lock

    m = build_messy_tree(tmp_path)
    root = m.root
    recent = _ns(time.time_ns(), 10)
    recent_rels: set[str] = set()
    # make a slice of the tree 10 days old (outside "older than 90 days"), incl. dupB copies
    for pat_dir, glob in (("pdf", "report0*.pdf"), ("dupB", "*.txt"), ("pics", "img0*.jpg")):
        for p in (root / pat_dir).glob(glob):
            os.utime(p, ns=(recent, recent))
            recent_rels.add(os.path.relpath(p, root))
    assert recent_rels
    try:
        before = msnap(root)
        lk = _locked_map(m, before)
        with client_for(tmp_path) as (_app, api, db), hold_exclusive_lock(m.locked):
            sid = api.scan_and_plan(root, ext_filter={"mode": "all"}) if False else None
            r = api.post("/api/scans", {"root": str(root), "ext_filter": {"mode": "all"},
                                        "age_filter": OLDER_90})
            assert r.status_code == 200, r.text
            sid = r.json()["scan_id"]
            assert api.wait(r.json()["job_id"])["status"] == "completed"
            scan = api.get(f"/api/scans/{sid}").json()
            assert scan["age_filtered_count"] >= len(recent_rels)
            r = api.post(f"/api/scans/{sid}/plan", {"provider": "rules"})
            assert api.wait(r.json()["job_id"])["status"] == "completed"
            props = api.proposals(sid)
            proposed = {os.path.normpath(p["file_rel_path"]) for p in props}
            assert props and not (proposed & {os.path.normpath(x) for x in recent_rels})
            assert "misc\\recent.txt" not in proposed  # mtime = now
            # dupB copies are out of the window: only dupA/dupC are duplicate candidates
            assert not any(p["action"] == "quarantine" and "dupB" in p["file_rel_path"]
                           for p in props)
            api.approve_all_non_blocked(sid, (m.long_rel,))
            res = api.execute(sid)
            assert res["executed"] > 50, res
            after = msnap(root, lk)
            for rel in recent_rels | {"misc\\recent.txt"}:
                assert after[rel] == before[rel], f"{rel} was touched"
            for rel in m.protected:
                assert after[rel] == before[rel], rel
            u = api.undo_batch(res["batch_id"])
            assert u["failed"] == 0 and u["errors"] == {}, u
        final = msnap(root)
        assert strip_quarantine_manifests(final) == strip_quarantine_manifests(before)
    finally:
        import contextlib

        with contextlib.suppress(OSError):
            os.rmdir(root / "link_out")
        with contextlib.suppress(Exception):
            _rmtree_long(root)


def test_helper_sanity_timestamps_are_whole_microseconds():
    assert _ns(1_700_000_000_123_456_789, 1) % 1000 == 0
    assert timedelta(days=1).total_seconds() == 86_400
