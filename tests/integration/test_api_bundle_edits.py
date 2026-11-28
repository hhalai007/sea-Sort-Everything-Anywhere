"""F3: bundle members are edited as a unit; per-member action/destination/category edits are 409."""
from __future__ import annotations

import hashlib
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from filesorter import config
from filesorter.api.app import create_app

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
TOKEN = "f3-token"
OLD = 1_600_000_000

SPEC = {
    "X.html": {"content": "<html/>", "mtime": OLD},
    "X_files/a.png": {"content": "png", "mtime": OLD},
    "X_files/b.css": {"content": "css", "mtime": OLD},
    "solo.pdf": {"content": "pdf", "mtime": OLD},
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

    def get(self, url):
        return self.c.get(url)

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
def api(tmp_path):
    app = create_app(config.Settings(), tmp_path / "db" / "t.db", port=PORT,
                     launch_token=TOKEN, static_dir=tmp_path / "nostatic")
    with TestClient(app, base_url=BASE) as c:
        assert c.get(f"/?t={TOKEN}", follow_redirects=False).status_code == 303
        yield Api(c)


@pytest.fixture
def planned(api, tree):
    root, _ = tree(SPEC)
    r = api.post("/api/scans", {"root": str(root), "ext_filter": {"mode": "all"}})
    assert r.status_code == 200, r.text
    assert api.wait(r.json()["job_id"])["status"] == "completed"
    sid = r.json()["scan_id"]
    r = api.post(f"/api/scans/{sid}/plan", {"provider": "rules"})
    assert r.status_code == 200, r.text
    assert api.wait(r.json()["job_id"])["status"] == "completed"
    items = api.get(f"/api/proposals?scan_id={sid}").json()["items"]
    members = [p for p in items if p["group_key"].startswith("bundle:")]
    solo = [p for p in items if not p["group_key"].startswith("bundle:")]
    assert len(members) == 3 and solo
    return root, sid, members, solo[0]


@pytest.mark.parametrize("body", [
    {"action": "keep"},
    {"action": "quarantine"},
    {"dest_rel_path": "Elsewhere/X.html"},
    {"category": "Other Stuff"},
])
def test_member_edit_refused_nothing_changes(api, planned, body):
    root, sid, members, _ = planned
    before = snapshot(root)
    for m in members:
        r = api.patch(f"/api/proposals/{m['id']}", body)
        assert r.status_code == 409, r.text
        assert "bundle members move together" in r.text
    after = api.get(f"/api/proposals?scan_id={sid}").json()["items"]
    keyed = {p["id"]: p for p in after}
    for m in members:
        n = keyed[m["id"]]
        assert (n["action"], n["category"], n["dest_rel_path"], n["user_status"]) == (
            m["action"], m["category"], m["dest_rel_path"], m["user_status"])
    assert snapshot(root) == before


def test_member_decision_still_allowed(api, planned):
    _, _, members, _ = planned
    ok = [m for m in members if m["guard_status"] != "blocked"]
    assert ok
    r = api.patch(f"/api/proposals/{ok[0]['id']}", {"user_status": "rejected"})
    assert r.status_code == 200 and r.json()["user_status"] == "rejected"


def test_non_bundle_edit_unaffected(api, planned):
    _, _, _, solo = planned
    r = api.patch(f"/api/proposals/{solo['id']}", {"category": "Receipts"})
    assert r.status_code == 200, r.text
    assert r.json()["category"] == "Receipts"
