"""T17: scan / pre-scan / plan / proposal routes over the TestClient on a tmp tree."""
from __future__ import annotations

import hashlib
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from filesorter import config
from filesorter.api.app import create_app
from filesorter.classifier import registry
from filesorter.models import Action, Suggestion

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
TOKEN = "t17-token"
OLD = 1_600_000_000

SPEC = {
    "a.pdf": {"content": "pdf-one", "mtime": OLD},
    "b.PDF": {"content": "pdf-two", "mtime": OLD},
    "pic.jpg": {"content": "jpg", "mtime": OLD},
    "notes.docx": {"content": "docx", "mtime": OLD},
    "sub/c.pdf": {"content": "pdf-three", "mtime": OLD},
    "noext": {"content": "x", "mtime": OLD},
}


def snapshot(root: Path) -> dict[str, str]:
    return {
        str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
        for p in sorted(root.rglob("*")) if p.is_file()
    } | {str(p.relative_to(root)) + "/": "" for p in sorted(root.rglob("*")) if p.is_dir()}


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


@pytest.fixture
def settings():
    return config.Settings()


@pytest.fixture
def make_app(tmp_path):
    def _make(st):
        return create_app(st, tmp_path / "db" / "t.db", port=PORT, launch_token=TOKEN,
                          static_dir=tmp_path / "nostatic")
    return _make


@pytest.fixture
def api(make_app, settings):
    with TestClient(make_app(settings), base_url=BASE) as c:
        assert c.get(f"/?t={TOKEN}", follow_redirects=False).status_code == 303
        yield Api(c)


@pytest.fixture
def root(tree):
    r, _ = tree(SPEC)
    return r


def do_scan(api: Api, root: Path, ext_filter: dict) -> int:
    r = api.post("/api/scans", {"root": str(root), "ext_filter": ext_filter})
    assert r.status_code == 200, r.text
    j = api.wait(r.json()["job_id"])
    assert j["status"] == "completed", j
    return r.json()["scan_id"]


def do_plan(api: Api, scan_id: int, body: dict | None = None) -> dict:
    r = api.post(f"/api/scans/{scan_id}/plan", body or {"provider": "rules"})
    assert r.status_code == 200, r.text
    j = api.wait(r.json()["job_id"])
    assert j["status"] == "completed", j
    return j["result"]


def listing(api: Api, scan_id: int, **params) -> dict:
    q = "&".join(f"{k}={v}" for k, v in params.items())
    r = api.get(f"/api/proposals?scan_id={scan_id}" + (f"&{q}" if q else ""))
    assert r.status_code == 200, r.text
    return r.json()


# ----------------------------------------------------------------------------- pre-scan


def test_prescan_counts_and_changes_nothing(api, root):
    before = snapshot(root)
    r = api.post("/api/scans/prescan", {"root": str(root)})
    assert r.status_code == 200, r.text
    j = api.wait(r.json()["job_id"])
    assert j["status"] == "completed"
    res = j["result"]
    by_ext = {e["ext"]: e for e in res["extensions"]}
    assert by_ext[".pdf"]["count"] == 3
    assert by_ext[".pdf"]["bytes"] == len("pdf-one") + len("pdf-two") + len("pdf-three")
    assert by_ext[".jpg"]["count"] == 1
    assert by_ext[""]["count"] == 1
    assert res["total_files"] == 6
    assert res["truncated"] is False
    assert snapshot(root) == before
    # pre-scan writes no scan rows
    assert api.get("/api/scans").json() == []


def test_prescan_refuses_bad_root(api, tmp_path):
    r = api.post("/api/scans/prescan", {"root": "C:\\Windows"})
    assert r.status_code == 422
    r = api.post("/api/scans/prescan", {"root": str(tmp_path / "does-not-exist")})
    assert r.status_code == 422


def test_prescan_truncates_at_cap(make_app, root):
    st = config.Settings(prescan_max_files=2)
    with TestClient(make_app(st), base_url=BASE) as c:
        c.get(f"/?t={TOKEN}", follow_redirects=False)
        a = Api(c)
        r = a.post("/api/scans/prescan", {"root": str(root)})
        res = a.wait(r.json()["job_id"])["result"]
        assert res["truncated"] is True and res["total_files"] == 2


# ----------------------------------------------------------------------------- scan


def test_scan_requires_ext_filter(api, root):
    assert api.post("/api/scans", {"root": str(root)}).status_code == 422
    r = api.post("/api/scans", {"root": str(root), "ext_filter": {"mode": "allow",
                                                                  "extensions": []}})
    assert r.status_code == 422
    r = api.post("/api/scans", {"root": str(root), "ext_filter": {"mode": "allow",
                                                                  "extensions": ["*.pdf"]}})
    assert r.status_code == 422


def test_scan_refuses_bad_root(api):
    r = api.post("/api/scans", {"root": "C:\\Windows", "ext_filter": {"mode": "all"}})
    assert r.status_code == 422


def test_scan_detail_list_and_filter(api, root):
    sid = do_scan(api, root, {"mode": "allow", "extensions": ["PDF"]})
    d = api.get(f"/api/scans/{sid}").json()
    assert d["id"] == sid and d["status"] == "completed"
    assert d["root_path"].lower() == str(root.resolve()).lower()
    assert d["file_count"] == 3
    assert d["filtered_count"] == 3
    assert d["partial_bundle_count"] == 0
    assert d["ext_filter"] == {"mode": "allow", "extensions": [".pdf"]}
    lst = api.get("/api/scans").json()
    assert isinstance(lst, list) and [s["id"] for s in lst] == [sid]
    assert api.get("/api/scans/9999").status_code == 404


def test_scan_partial_bundle_count(api, tree):
    r, _ = tree({
        "page.html": {"content": "<html/>", "mtime": OLD},
        "page_files/img.png": {"content": "png", "mtime": OLD},
    })
    sid = do_scan(api, r, {"mode": "allow", "extensions": [".html"]})
    d = api.get(f"/api/scans/{sid}").json()
    assert d["partial_bundle_count"] == 1


def test_cancel_unknown_and_finished(api, root):
    assert api.post("/api/scans/12345/cancel").status_code == 404
    sid = do_scan(api, root, {"mode": "all"})
    assert api.post(f"/api/scans/{sid}/cancel").status_code == 409  # already finished


def test_cancel_running_scan(api, root, monkeypatch):
    import filesorter.scanner.scanner as sc

    def blocked_walk(root_, opts=None, cancel_event=None):
        end = time.monotonic() + 10
        while not cancel_event.is_set() and time.monotonic() < end:
            time.sleep(0.01)
        return
        yield  # pragma: no cover  (makes this a generator)

    monkeypatch.setattr(sc, "walk", blocked_walk)
    r = api.post("/api/scans", {"root": str(root), "ext_filter": {"mode": "all"}})
    assert r.status_code == 200, r.text
    sid, jid = r.json()["scan_id"], r.json()["job_id"]
    assert api.get(f"/api/scans/{sid}").json()["status"] == "running"
    c = api.post(f"/api/scans/{sid}/cancel")
    assert c.status_code == 200 and c.json()["cancel_requested"] is True
    assert api.wait(jid)["status"] == "cancelled"
    assert api.get(f"/api/scans/{sid}").json()["status"] == "cancelled"
    # a cancelled scan cannot be planned
    assert api.post(f"/api/scans/{sid}/plan", {}).status_code == 409


# ----------------------------------------------------------------------------- plan


def test_plan_list_filter_paginate(api, root):
    before = snapshot(root)
    sid = do_scan(api, root, {"mode": "allow", "extensions": [".pdf"]})
    res = do_plan(api, sid)
    assert res["provider_used"] == "rules"
    assert res["fallback_count"] == 0
    assert isinstance(res["warnings"], list)
    assert res["proposal_count"] == 3

    page = listing(api, sid)
    assert page["total"] == 3
    assert all(p["file_name"].lower().endswith(".pdf") for p in page["items"])
    assert all(p["user_status"] == "pending" for p in page["items"])
    assert all("guard_findings" in p and "guard_findings_json" not in p for p in page["items"])
    assert listing(api, sid, page_size=2)["items"].__len__() == 2
    assert listing(api, sid, page=2, page_size=2)["items"].__len__() == 1
    assert listing(api, sid, q="sub")["total"] == 1
    assert listing(api, sid, action="move")["total"] == 3
    assert listing(api, sid, user_status="approved")["total"] == 0
    assert api.get(f"/api/proposals?scan_id={sid}&page_size=100000").status_code == 422
    assert api.get("/api/proposals?scan_id=999").status_code == 404

    summ = api.get(f"/api/proposals/summary?scan_id={sid}").json()
    assert summ["user_status"] == {"pending": 3}
    assert snapshot(root) == before  # dry run: nothing on disk changed


def test_plan_requires_completed_scan(api):
    assert api.post("/api/scans/77/plan", {}).status_code == 404


def test_plan_validation(api, root):
    sid = do_scan(api, root, {"mode": "all"})
    assert api.post(f"/api/scans/{sid}/plan", {"model": "--x"}).status_code == 422
    assert api.post(f"/api/scans/{sid}/plan", {"effort": "ultra"}).status_code == 422
    assert api.post(f"/api/scans/{sid}/plan", {"provider": "nope"}).status_code == 422


def test_plan_claude_cli_blocked_without_remote_opt_in(api, root):
    sid = do_scan(api, root, {"mode": "all"})
    r = api.post(f"/api/scans/{sid}/plan", {"provider": "claude_cli"})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "REMOTE_AI_NOT_ENABLED"


class FakeRemote:
    name = "claude_cli"
    is_local = False
    instances: list = []

    def __init__(self, cfg):
        self.cfg = cfg
        self.last_run_report = {"provider_used": "claude_cli", "fallback_count": 1,
                                "warnings": ["fake warning"], "flags_missing": []}
        FakeRemote.instances.append(self)

    def classify(self, descriptors, taxonomy):
        out = []
        for d in descriptors:
            src = ("classifier:rules(fallback:claude_cli:timeout)" if d.id == 0
                   else "classifier:claude_cli")
            out.append(Suggestion(d.id, "PDFs", Action.MOVE, 0.9, "fake", src))
        return out


def test_plan_claude_cli_with_fake_runner(make_app, root):
    st = config.Settings(allow_remote_ai=True)
    FakeRemote.instances.clear()
    registry.register_provider("claude_cli", FakeRemote)
    try:
        with TestClient(make_app(st), base_url=BASE) as c:
            c.get(f"/?t={TOKEN}", follow_redirects=False)
            a = Api(c)
            sid = do_scan(a, root, {"mode": "allow", "extensions": [".pdf"]})
            res = do_plan(a, sid, {"provider": "claude_cli", "model": "claude-sonnet-5-5",
                                   "effort": "high"})
            assert res["provider_used"] == "claude_cli"
            assert res["fallback_count"] == 1
            assert "fake warning" in res["warnings"]
            cfg = FakeRemote.instances[-1].cfg
            assert cfg.claude_model == "claude-sonnet-5-5" and cfg.claude_effort == "high"
            # overrides are per request: stored settings are untouched
            assert st.claude_model == "claude-haiku-5-5"
            items = listing(a, sid)["items"]
            assert any(p["is_fallback"] for p in items)
    finally:
        registry.unregister_provider("claude_cli")


# ----------------------------------------------------------------------------- decide / edit


@pytest.fixture
def planned(api, root):
    sid = do_scan(api, root, {"mode": "allow", "extensions": [".pdf"]})
    do_plan(api, sid)
    return sid, listing(api, sid)["items"]


def test_approve_reject_and_pending(api, planned):
    sid, items = planned
    pid = items[0]["id"]
    r = api.patch(f"/api/proposals/{pid}", {"user_status": "approved"})
    assert r.status_code == 200 and r.json()["user_status"] == "approved"
    assert r.json()["decided_at"]
    r = api.patch(f"/api/proposals/{pid}", {"user_status": "rejected"})
    assert r.json()["user_status"] == "rejected"
    r = api.patch(f"/api/proposals/{pid}", {"user_status": "pending"})
    assert r.json()["user_status"] == "pending" and r.json()["decided_at"] is None
    assert api.patch("/api/proposals/99999", {"user_status": "approved"}).status_code == 404
    assert api.patch(f"/api/proposals/{pid}", {"user_status": "executed"}).status_code == 422


@pytest.mark.parametrize("bad", ["../x/a.pdf", "C:\\x\\a.pdf", "/abs/a.pdf", "\\\\srv\\s\\a.pdf",
                                 "ok/../../a.pdf"])
def test_bad_dest_rel_path_is_422(api, planned, bad):
    _, items = planned
    r = api.patch(f"/api/proposals/{items[0]['id']}", {"dest_rel_path": bad})
    assert r.status_code == 422


def test_edit_reruns_guard_and_extension_change_blocks(api, planned, root):
    sid, items = planned
    p = items[0]
    ext = Path(p["file_name"]).suffix
    # a valid edit keeps the extension and stays ok, reverting any approval to pending
    api.patch(f"/api/proposals/{p['id']}", {"user_status": "approved"})
    r = api.patch(f"/api/proposals/{p['id']}", {"dest_rel_path": f"_Sorted/Mine/renamed{ext}"})
    assert r.status_code == 200
    body = r.json()
    assert body["guard_status"] != "blocked"
    assert body["dest_rel_path"].replace("\\", "/") == f"_Sorted/Mine/renamed{ext}"
    assert body["user_status"] == "pending"
    # changing the extension is blocked by the guard and cannot be approved
    r = api.patch(f"/api/proposals/{p['id']}", {"dest_rel_path": "_Sorted/Mine/renamed.txt"})
    assert r.status_code == 200
    assert r.json()["guard_status"] == "blocked"
    codes = {f["code"] for f in r.json()["guard_findings"]}
    assert "EXTENSION_CHANGED" in codes
    r = api.patch(f"/api/proposals/{p['id']}", {"user_status": "approved"})
    assert r.status_code == 409
    # nothing moved on disk
    assert (root / p["file_rel_path"]).exists()
    assert not (root / "_Sorted").exists()


def test_dest_collision_between_proposals_is_409(api, planned):
    _, items = planned
    a, b = items[0], items[1]
    ext_a = Path(a["file_name"]).suffix
    ext_b = Path(b["file_name"]).suffix
    assert ext_a.lower() == ext_b.lower()
    r = api.patch(f"/api/proposals/{a['id']}", {"dest_rel_path": f"_Sorted/Same/x{ext_a}"})
    assert r.status_code == 200
    r = api.patch(f"/api/proposals/{b['id']}", {"dest_rel_path": f"_Sorted/Same/x{ext_b}"})
    assert r.status_code == 409


def test_action_edit_to_keep_and_back(api, planned):
    _, items = planned
    pid = items[0]["id"]
    r = api.patch(f"/api/proposals/{pid}", {"action": "keep"})
    assert r.status_code == 200
    assert r.json()["action"] == "keep" and r.json()["dest_rel_path"] is None
    assert r.json()["guard_status"] == "ok"
    r = api.patch(f"/api/proposals/{pid}", {"action": "move", "category": "Docs"})
    assert r.status_code == 200
    assert r.json()["action"] == "move" and r.json()["dest_rel_path"]
    assert "Docs" in r.json()["dest_rel_path"]


def test_bulk_approve_skips_blocked(api, planned):
    sid, items = planned
    blocked = items[0]["id"]
    api.patch(f"/api/proposals/{blocked}", {"dest_rel_path": "_Sorted/x/x.txt"})
    r = api.post("/api/proposals/bulk", {"filter": {"scan_id": sid}, "user_status": "approved"})
    assert r.status_code == 200
    assert r.json() == {"updated": 2, "skipped_blocked": 1, "skipped_other": 0}
    assert listing(api, sid, user_status="approved")["total"] == 2
    # explicit ids; reject is allowed even for blocked rows
    r = api.post("/api/proposals/bulk", {"ids": [blocked, 99999], "user_status": "rejected"})
    assert r.json() == {"updated": 1, "skipped_blocked": 0, "skipped_other": 1}
    # ids xor filter
    assert api.post("/api/proposals/bulk", {"user_status": "approved"}).status_code == 422
    assert api.post("/api/proposals/bulk", {"ids": [1], "filter": {"scan_id": sid},
                                            "user_status": "approved"}).status_code == 422


def test_only_selected_extension_proposals_and_disk_untouched(api, root):
    before = snapshot(root)
    sid = do_scan(api, root, {"mode": "allow", "extensions": [".pdf"]})
    do_plan(api, sid)
    names = {Path(p["file_name"]).suffix.lower() for p in listing(api, sid)["items"]}
    assert names == {".pdf"}
    assert snapshot(root) == before


def test_mutations_require_csrf_and_session(make_app, settings, root):
    with TestClient(make_app(settings), base_url=BASE) as anon:
        assert anon.post("/api/scans/prescan", json={"root": str(root)}).status_code == 401
    with TestClient(make_app(settings), base_url=BASE) as c:
        c.get(f"/?t={TOKEN}", follow_redirects=False)
        r = c.post("/api/scans/prescan", json={"root": str(root)})  # no CSRF header
        assert r.status_code == 403
        tok = c.get("/api/csrf").json()["token"]
        r = c.post("/api/scans/prescan", json={"root": str(root)},
                   headers={"X-CSRF-Token": tok, "Origin": "http://evil.example"})
        assert r.status_code == 403
