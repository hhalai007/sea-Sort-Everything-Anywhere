"""Scan-root validation uses the live settings (custom sorted_dir / quarantine_dir are refused)."""
from __future__ import annotations

import pytest
from fastapi.testclient import TestClient

from filesorter import config
from filesorter.api.app import create_app

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
TOKEN = "roots-settings-token"


@pytest.fixture
def api(tmp_path):
    app = create_app(config.Settings(), tmp_path / "db" / "t.db", port=PORT,
                     launch_token=TOKEN, static_dir=tmp_path / "nostatic")
    with TestClient(app, base_url=BASE) as c:
        assert c.get(f"/?t={TOKEN}", follow_redirects=False).status_code == 303
        tok = c.get("/api/csrf").json()["token"]
        c.headers.update({"X-CSRF-Token": tok, "Origin": BASE})
        yield c


@pytest.fixture
def roots(tmp_path):
    good = tmp_path / "scanme"
    good.mkdir()
    (good / "a.txt").write_text("x")
    bad = tmp_path / "MyCustomSorted" / "inner"
    bad.mkdir(parents=True)
    badq = tmp_path / "MyCustomQuarantine" / "inner"
    badq.mkdir(parents=True)
    return good, bad, badq


def _set(api, **kw):
    r = api.put("/api/settings", json=kw)
    assert r.status_code == 200, r.text


def test_custom_sorted_dir_refused_everywhere(api, roots):
    good, bad, _ = roots
    _set(api, sorted_dir="MyCustomSorted")

    r = api.post("/api/roots/validate", json={"path": str(bad)})
    assert r.status_code == 200 and r.json()["ok"] is False
    assert r.json()["reasons"]

    assert api.post("/api/scans/prescan", json={"root": str(bad)}).status_code == 422
    r = api.post("/api/scans", json={"root": str(bad), "ext_filter": {"mode": "all"}})
    assert r.status_code == 422
    assert "mycustomsorted" in r.text.lower() or "sorted" in r.text.lower()

    # same body with a normal root passes validation (proves the 422 above is the root check)
    ok = api.post("/api/scans", json={"root": str(good), "ext_filter": {"mode": "all"}})
    assert ok.status_code == 200, ok.text


def test_custom_quarantine_dir_refused(api, roots):
    _, _, badq = roots
    _set(api, quarantine_dir="MyCustomQuarantine")
    r = api.post("/api/roots/validate", json={"path": str(badq)})
    assert r.json()["ok"] is False
    assert api.post("/api/scans/prescan", json={"root": str(badq)}).status_code == 422


def test_normal_root_still_accepted(api, roots):
    good, _, _ = roots
    _set(api, sorted_dir="MyCustomSorted")
    r = api.post("/api/roots/validate", json={"path": str(good)})
    assert r.json()["ok"] is True, r.text
    assert api.post("/api/scans/prescan", json={"root": str(good)}).status_code == 200
