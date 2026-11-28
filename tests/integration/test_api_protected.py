"""T4: protected-entry visibility in the prescan job result and the scan detail response."""
from __future__ import annotations

import json
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from filesorter import config
from filesorter.api.app import create_app

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
TOKEN = "t4-token"
ALL = {"mode": "all"}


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

    def wait(self, job_id: str, timeout: float = 30.0) -> dict:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            j = self.get(f"/api/jobs/{job_id}").json()
            if j["status"] in ("completed", "failed", "cancelled"):
                return j
            time.sleep(0.02)
        raise AssertionError("job timeout")


@pytest.fixture
def make_app(tmp_path):
    def _make(st):
        return create_app(st, tmp_path / "db" / "t.db", port=PORT, launch_token=TOKEN,
                          static_dir=tmp_path / "nostatic")
    return _make


@pytest.fixture
def api(make_app):
    with TestClient(make_app(config.Settings()), base_url=BASE) as c:
        assert c.get(f"/?t={TOKEN}", follow_redirects=False).status_code == 303
        yield Api(c)


def _touch(root: Path, rel: str, data: bytes = b"x") -> None:
    p = root / rel
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)


def _make_app_dir(d: Path) -> None:
    for n in ("App.exe", "App.ini", "a.dll", "b.dll"):
        _touch(d, n)


def downloads_like(root: Path) -> Path:
    for i in range(30):
        _touch(root, f"doc{i}.pdf")
    for i in range(12):
        _touch(root, f"setup{i}_installer.exe")
    _touch(root, "gcapi.dll")
    _touch(root, "plain/readme.txt")
    _make_app_dir(root / "AcmeApp")
    for n in ("FlashTool.exe", "FlashTool.ini", "SS_DL.dll", "x.tar.md5"):
        _touch(root / "FlashKit", n)
    _touch(root, "repo/.git/config")  # project folder (a .git directly in root would flag the root)
    return root


def prescan(api: Api, root: Path) -> dict:
    r = api.post("/api/scans/prescan", {"root": str(root)})
    assert r.status_code == 200, r.text
    j = api.wait(r.json()["job_id"])
    assert j["status"] == "completed", j
    return j["result"]


def scan(api: Api, root: Path) -> int:
    r = api.post("/api/scans", {"root": str(root), "ext_filter": ALL})
    assert r.status_code == 200, r.text
    assert api.wait(r.json()["job_id"])["status"] == "completed"
    return r.json()["scan_id"]


def assert_no_abs(obj, root: Path) -> None:
    """No absolute path (and not the tmp root) appears in the protected fields."""
    # (scan detail legitimately carries root_path; only the protected fields are checked)
    fields = {k: v for k, v in obj.items() if k.startswith(("protected", "root_protected"))}
    text = json.dumps(fields)
    assert str(root) not in text
    assert str(root).replace("\\", "\\\\") not in text
    for it in obj.get("protected_items", []):
        assert not Path(it["rel_path"]).is_absolute()
        assert ".." not in Path(it["rel_path"]).parts


def test_prescan_downloads_like(api, tmp_path):
    root = downloads_like(tmp_path / "dl")
    res = prescan(api, root)
    assert res["total_files"] > 0
    assert res["root_protected"] is None
    assert res["protected_total"] == res["protected_skipped"] == 3
    items = {i["rel_path"]: i["reason"] for i in res["protected_items"]}
    assert set(items) == {"AcmeApp", "FlashKit", "repo"}
    assert items["AcmeApp"].startswith("application folder")
    assert items["FlashKit"].startswith("application folder")
    assert all(items.values())
    assert [i["rel_path"] for i in res["protected_items"]] == sorted(items)
    assert_no_abs(res, root)
    # The stray DLL and installers are counted, not blocked.
    assert {e["ext"] for e in res["extensions"]} >= {".pdf", ".exe", ".dll"}


def test_prescan_app_folder_root(api, tmp_path):
    root = tmp_path / "program"
    _make_app_dir(root)
    res = prescan(api, root)
    assert res["root_protected"]["reason"].startswith("application folder")
    assert res["total_files"] == 0
    assert res["extensions"] == []
    assert res["protected_total"] == res["protected_skipped"] == 1
    assert res["protected_items"][0]["rel_path"] == "."
    assert_no_abs(res, root)


def test_scan_detail_protected(api, tmp_path):
    root = downloads_like(tmp_path / "dl")
    sid = scan(api, root)
    d = api.get(f"/api/scans/{sid}").json()
    assert d["protected_total"] == 3
    assert d["root_protected_reason"] is None
    assert [i["rel_path"] for i in d["protected_items"]] == ["AcmeApp", "FlashKit", "repo"]
    assert all(i["reason"] for i in d["protected_items"])
    assert d["skipped_count"] == 3
    assert_no_abs(d, root)
    lst = [s for s in api.get("/api/scans").json() if s["id"] == sid][0]
    assert lst["skipped_count"] == 3
    assert "protected_items" not in lst


def test_scan_detail_root_protected(api, tmp_path):
    root = tmp_path / "program"
    _make_app_dir(root)
    sid = scan(api, root)
    d = api.get(f"/api/scans/{sid}").json()
    assert d["root_protected_reason"].startswith("application folder")
    assert d["protected_total"] == 1
    assert d["protected_items"] == [
        {"rel_path": ".", "reason": d["root_protected_reason"]}
    ]


def test_cap_at_50_with_larger_total(api, tmp_path):
    root = tmp_path / "many"
    _touch(root, "a.txt")
    for i in range(60):
        _touch(root, f"proj{i:02d}/.git/config")  # name-protected dirs
    # protect directly: a ".git"-named dir per subfolder is below proj; use top-level names
    res = prescan(api, root)
    # proj dirs are plain; protection is of their .git children
    assert res["protected_total"] == res["protected_skipped"] == 60
    assert len(res["protected_items"]) == 50
    paths = [i["rel_path"] for i in res["protected_items"]]
    assert paths == sorted(paths)
    sid = scan(api, root)
    d = api.get(f"/api/scans/{sid}").json()
    assert d["protected_total"] == 60
    assert len(d["protected_items"]) == 50
    assert [i["rel_path"] for i in d["protected_items"]] == sorted(
        i["rel_path"] for i in d["protected_items"]
    )
    assert_no_abs(d, root)


def test_nothing_protected_unchanged(api, tmp_path):
    root = tmp_path / "clean"
    _touch(root, "a.pdf")
    _touch(root, "sub/b.txt")
    res = prescan(api, root)
    assert res["protected_skipped"] == 0
    assert res["protected_total"] == 0
    assert res["protected_items"] == []
    assert res["root_protected"] is None
    assert res["total_files"] == 2
    sid = scan(api, root)
    d = api.get(f"/api/scans/{sid}").json()
    assert d["protected_total"] == 0
    assert d["protected_items"] == []
    assert d["root_protected_reason"] is None
    assert d["skipped_count"] == 0


def test_session_csrf_origin_enforced(make_app, tmp_path):
    root = downloads_like(tmp_path / "dl")
    st = config.Settings()
    with TestClient(make_app(st), base_url=BASE) as anon:
        assert anon.post("/api/scans/prescan", json={"root": str(root)}).status_code == 401
        assert anon.get("/api/scans/1").status_code == 401
    with TestClient(make_app(st), base_url=BASE) as c:
        c.get(f"/?t={TOKEN}", follow_redirects=False)
        assert c.post("/api/scans/prescan", json={"root": str(root)}).status_code == 403
        tok = c.get("/api/csrf").json()["token"]
        r = c.post("/api/scans/prescan", json={"root": str(root)},
                   headers={"X-CSRF-Token": tok, "Origin": "http://evil.example"})
        assert r.status_code == 403
