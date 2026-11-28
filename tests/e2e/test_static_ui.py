"""T24: the dashboard shell is served with the security headers and every asset resolves."""
from __future__ import annotations

import re
from pathlib import Path

import pytest
from fastapi.testclient import TestClient

from filesorter import config
from filesorter.api.app import STATIC_DIR, create_app

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
TOKEN = "t24-static"

CSP = "default-src 'self'; frame-ancestors 'none'"


@pytest.fixture
def client(tmp_path):
    app = create_app(config.Settings(), tmp_path / "db" / "t.db", port=PORT, launch_token=TOKEN)
    with TestClient(app, base_url=BASE) as c:
        yield c


def static_files() -> list[Path]:
    return sorted(p for p in STATIC_DIR.rglob("*") if p.is_file())


def url_of(p: Path) -> str:
    return "/" + p.relative_to(STATIC_DIR).as_posix()


def test_index_served_with_security_headers(client):
    r = client.get("/")
    assert r.status_code == 200
    assert "text/html" in r.headers["content-type"]
    assert "AI File Sorter" in r.text
    assert r.headers["content-security-policy"] == CSP
    assert r.headers["x-content-type-options"] == "nosniff"
    assert r.headers["referrer-policy"] == "no-referrer"
    # no CORS, no permissive framing
    assert "access-control-allow-origin" not in r.headers


def test_every_static_file_returns_200_with_headers(client):
    files = static_files()
    js = [p for p in files if p.suffix == ".js"]
    assert len(js) >= 7, js  # api, app and the five views
    for p in files:
        r = client.get(url_of(p))
        assert r.status_code == 200, url_of(p)
        assert r.headers["content-security-policy"] == CSP, url_of(p)
        assert r.headers["x-content-type-options"] == "nosniff"
        assert r.content == p.read_bytes()
    for p in js:
        assert "javascript" in client.get(url_of(p)).headers["content-type"], url_of(p)


def test_references_in_index_and_js_imports_all_resolve(client):
    index = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    refs = set(re.findall(r'(?:src|href)="(/[^"#]+)"', index))
    for p in static_files():
        if p.suffix == ".js":
            text = p.read_text(encoding="utf-8")
            refs |= set(re.findall(r'(?:from\s+|import\s*\(\s*)["\'](/[^"\']+)["\']', text))
            refs |= set(re.findall(r'import\s+["\'](/[^"\']+)["\']', text))
    assert "/js/app.js" in refs and "/styles.css" in refs
    for ref in sorted(refs):
        assert client.get(ref).status_code == 200, ref


def test_no_external_resources_in_the_dashboard():
    """Strict CSP and offline use: no CDN, no remote URLs loaded by html/js/css."""
    bad = re.compile(r'(?:src|href)\s*=\s*["\']https?://|@import\s+url\(\s*["\']?https?://'
                     r'|from\s+["\']https?://|import\s*\(\s*["\']https?://')
    for p in static_files():
        if p.suffix in (".html", ".js", ".css"):
            assert not bad.search(p.read_text(encoding="utf-8")), p


def test_no_inline_script_in_index():
    index = (STATIC_DIR / "index.html").read_text(encoding="utf-8")
    for m in re.finditer(r"<script\b([^>]*)>(.*?)</script>", index, re.S):
        assert "src=" in m.group(1) and not m.group(2).strip(), "inline script violates CSP"
    assert not re.search(r"\son\w+\s*=", index), "inline event handler violates CSP"


def test_api_is_not_reachable_without_session_and_no_docs(client):
    assert client.get("/api/health").status_code == 200  # the one open endpoint
    assert client.get("/api/scans").status_code == 401
    assert client.get("/api/settings").status_code == 401
    assert client.get("/api/batches").status_code == 401
    assert client.get("/docs").status_code == 404
    assert client.get("/openapi.json").status_code == 404
    r = client.get("/api/health")
    assert r.headers["content-security-policy"] == CSP


def test_foreign_host_header_is_refused_even_for_static(client):
    assert client.get("/", headers={"Host": "evil.example"}).status_code == 400
    assert client.get("/js/app.js", headers={"Host": "evil.example:8765"}).status_code == 400


def test_path_traversal_out_of_static_dir_is_refused(client):
    for u in ("/../pyproject.toml", "/..%2f..%2fpyproject.toml", "/%2e%2e/%2e%2e/pyproject.toml",
              "/js/..%5c..%5c..%5cpyproject.toml"):
        r = client.get(u)
        assert r.status_code in (400, 404), (u, r.status_code)
        assert "[project]" not in r.text
