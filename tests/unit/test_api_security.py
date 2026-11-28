"""T16: dashboard security, job runner, schemas, entrypoint."""
from __future__ import annotations

import threading
import time

import pytest
from fastapi.testclient import TestClient
from pydantic import ValidationError

from filesorter import config
from filesorter.__main__ import main
from filesorter.api.app import create_app
from filesorter.api.jobs import JobRunner
from filesorter.api.schemas import (
    ExtFilterIn,
    PlanRequest,
    ProposalBulk,
    ProposalPatch,
    ScanCreate,
)
from filesorter.models import ExtFilterMode

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
TOKEN = "test-launch-token"


@pytest.fixture
def app(tmp_path):
    static = tmp_path / "static"
    static.mkdir()
    (static / "index.html").write_text("<html>ok</html>", encoding="utf-8")
    return create_app(
        config.Settings(), tmp_path / "db" / "t.db", port=PORT, launch_token=TOKEN,
        static_dir=static,
    )


@pytest.fixture
def anon(app):
    with TestClient(app, base_url=BASE) as c:
        yield c


@pytest.fixture
def client(app):
    """A client holding a valid session cookie (via the launch token exchange)."""
    with TestClient(app, base_url=BASE) as c:
        r = c.get(f"/?t={TOKEN}", follow_redirects=False)
        assert r.status_code == 303
        yield c


def _csrf_headers(c: TestClient, origin: str = BASE) -> dict[str, str]:
    tok = c.get("/api/csrf").json()["token"]
    return {"X-CSRF-Token": tok, "Origin": origin}


# ---- host header ----

def test_bad_host_gets_400(anon):
    r = anon.get("/api/health", headers={"Host": "evil.example.com"})
    assert r.status_code == 400
    r = anon.get("/api/health", headers={"Host": "127.0.0.1:9999"})
    assert r.status_code == 400
    assert anon.get("/api/health", headers={"Host": f"localhost:{PORT}"}).status_code == 200


def test_bad_host_also_blocks_static(anon):
    assert anon.get("/", headers={"Host": "evil.example.com"}).status_code == 400


# ---- session ----

def test_health_needs_no_session(anon):
    r = anon.get("/api/health")
    assert r.status_code == 200 and r.json()["ok"] is True


def test_api_without_session_is_401(anon):
    for path in ("/api/csrf", "/api/jobs/x", "/api/scans", "/api/anything"):
        assert anon.get(path).status_code == 401, path


def test_bad_launch_token_rejected_and_gives_no_session(anon):
    r = anon.get("/?t=wrong", follow_redirects=False)
    assert r.status_code == 403
    assert "set-cookie" not in r.headers
    assert anon.get("/api/csrf").status_code == 401


def test_forged_session_cookie_is_401(anon):
    anon.cookies.set("fs_session", "forged")
    assert anon.get("/api/csrf").status_code == 401


def test_token_exchange_sets_httponly_strict_cookie(app):
    with TestClient(app, base_url=BASE) as c:
        r = c.get(f"/?t={TOKEN}", follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"] == "/"
        cookie = r.headers["set-cookie"].lower()
        assert "httponly" in cookie and "samesite=strict" in cookie
        assert c.get("/api/csrf").status_code == 200


# ---- CSRF / Origin ----

def test_post_without_csrf_is_403(client):
    r = client.post("/api/roots/validate", json={"path": "x"}, headers={"Origin": BASE})
    assert r.status_code == 403
    assert r.json()["error"] == "BAD_CSRF"


def test_post_with_wrong_csrf_is_403(client):
    client.get("/api/csrf")
    r = client.post(
        "/api/roots/validate", json={"path": "x"},
        headers={"Origin": BASE, "X-CSRF-Token": "nope"},
    )
    assert r.status_code == 403


def test_csrf_header_must_match_cookie(client):
    h = _csrf_headers(client)
    client.cookies.set("fs_csrf", "different")
    r = client.post("/api/roots/validate", json={"path": "x"}, headers=h)
    assert r.status_code == 403


def test_foreign_origin_is_403(client):
    h = _csrf_headers(client, origin="http://evil.example.com")
    r = client.post("/api/roots/validate", json={"path": "x"}, headers=h)
    assert r.status_code == 403
    assert r.json()["error"] == "BAD_ORIGIN"


def test_missing_origin_and_referer_is_403(client):
    h = _csrf_headers(client)
    del h["Origin"]
    r = client.post("/api/roots/validate", json={"path": "x"}, headers=h)
    assert r.status_code == 403


def test_referer_fallback_accepted(client):
    h = _csrf_headers(client)
    del h["Origin"]
    h["Referer"] = f"{BASE}/some/page"
    r = client.post("/api/roots/validate", json={"path": "x"}, headers=h)
    assert r.status_code == 200


def test_csrf_token_from_other_session_rejected(app):
    with TestClient(app, base_url=BASE) as a, TestClient(app, base_url=BASE) as b:
        a.get(f"/?t={TOKEN}", follow_redirects=False)
        b.get(f"/?t={TOKEN}", follow_redirects=False)
        tok_a = a.get("/api/csrf").json()["token"]
        b.get("/api/csrf")
        b.cookies.set("fs_csrf", tok_a)
        r = b.post(
            "/api/roots/validate", json={"path": "x"},
            headers={"Origin": BASE, "X-CSRF-Token": tok_a},
        )
        assert r.status_code == 403


def test_valid_post_passes(client):
    r = client.post("/api/roots/validate", json={"path": "relative"}, headers=_csrf_headers(client))
    assert r.status_code == 200
    assert r.json()["ok"] is False


# ---- headers ----

def test_security_headers_everywhere(client, anon):
    for resp in (
        client.get("/api/health"),
        client.get("/"),
        anon.get("/api/csrf"),  # 401
        anon.get("/api/health", headers={"Host": "evil.example.com"}),  # 400
    ):
        assert resp.headers["content-security-policy"] == (
            "default-src 'self'; frame-ancestors 'none'"
        )
        assert resp.headers["x-content-type-options"] == "nosniff"
        assert resp.headers["referrer-policy"] == "no-referrer"


def test_no_cors_headers_and_no_docs(client):
    r = client.get("/api/health", headers={"Origin": "http://evil.example.com"})
    assert "access-control-allow-origin" not in r.headers
    assert client.get("/docs").status_code in (404, 200)  # static fallback, not swagger
    assert "swagger" not in client.get("/docs").text.lower()
    assert client.get("/openapi.json").status_code == 404


# ---- roots / jobs endpoints ----

def test_root_validate_refuses_windows_dir(client):
    r = client.post("/api/roots/validate", json={"path": r"C:\Windows"},
                    headers=_csrf_headers(client))
    body = r.json()
    assert r.status_code == 200 and body["ok"] is False and body["reasons"]


def test_root_validate_accepts_tmp_dir(client, tmp_path):
    d = tmp_path / "ok_root"
    d.mkdir()
    r = client.post("/api/roots/validate", json={"path": str(d)}, headers=_csrf_headers(client))
    body = r.json()
    assert body["ok"] is True and body["reasons"] == [] and body["normalized"]


def test_unknown_job_404_and_job_status(client, app):
    assert client.get("/api/jobs/nope").status_code == 404
    job = app.state.jobs.submit("t", lambda j: {"x": 1})
    for _ in range(100):
        body = client.get(f"/api/jobs/{job.id}").json()
        if body["status"] == "completed":
            break
        time.sleep(0.02)
    assert body["result"] == {"x": 1}


def test_startup_recovery_runs_on_lifespan(app):
    with TestClient(app, base_url=BASE):
        pass
    assert app.state.recovery_report is not None


def test_stub_routers_mounted(app):
    from filesorter.api import (
        routes_batches,
        routes_proposals,
        routes_quarantine,
        routes_scans,
        routes_settings,
    )

    for m in (routes_scans, routes_proposals, routes_batches, routes_quarantine, routes_settings):
        assert m.router is not None


# ---- job runner ----

def test_job_runner_progress_cancel_and_serial():
    r = JobRunner()
    running = []
    max_concurrent = [0]

    def work(job):
        running.append(1)
        max_concurrent[0] = max(max_concurrent[0], len(running))
        job.progress(1, 2)
        time.sleep(0.05)
        running.pop()
        return "done"

    jobs = [r.submit("k", work) for _ in range(3)]
    deadline = time.time() + 5
    while time.time() < deadline and any(j.status not in ("completed", "failed") for j in jobs):
        time.sleep(0.02)
    assert [j.status for j in jobs] == ["completed"] * 3
    assert max_concurrent[0] == 1
    assert jobs[0].to_dict()["progress"] == {"done": 1, "total": 2}

    started = threading.Event()

    def cancellable(job):
        started.set()
        while not job.cancel_event.is_set():
            time.sleep(0.01)
        return "stopped"

    j = r.submit("c", cancellable)
    assert started.wait(2)
    assert r.busy("c")
    assert r.cancel(j.id)
    while j.status == "running":
        time.sleep(0.01)
    assert j.status == "cancelled"
    r.shutdown()


def test_job_failure_does_not_kill_worker():
    r = JobRunner()

    def boom(job):
        raise RuntimeError("bad")

    j1 = r.submit("x", boom)
    j2 = r.submit("x", lambda j: 5)
    deadline = time.time() + 5
    while time.time() < deadline and j2.status != "completed":
        time.sleep(0.02)
    assert j1.status == "failed" and "bad" in j1.error
    assert j2.status == "completed" and j2.result == 5
    r.shutdown()


# ---- schemas ----

def test_ext_filter_in_validation():
    with pytest.raises(ValidationError):
        ExtFilterIn(mode="allow", extensions=[])
    with pytest.raises(ValidationError):
        ExtFilterIn(mode="allow", extensions=["*.pdf"])
    with pytest.raises(ValidationError):
        ExtFilterIn(mode="all", extensions=[".pdf"])
    with pytest.raises(ValidationError):
        ExtFilterIn(mode="nope", extensions=[".pdf"])
    f = ExtFilterIn(mode="allow", extensions=["PDF", ".pdf", "Jpg"])
    assert f.extensions == [".jpg", ".pdf"]
    m = f.to_model()
    assert m.mode is ExtFilterMode.ALLOW and m.extensions == frozenset({".pdf", ".jpg"})
    assert ExtFilterIn(mode="all").to_model().mode is ExtFilterMode.ALL


def test_scan_create_requires_ext_filter():
    with pytest.raises(ValidationError):
        ScanCreate(root="x")
    with pytest.raises(ValidationError):
        ScanCreate(root="x", ext_filter={"mode": "allow", "extensions": []})
    assert ScanCreate(root="x", ext_filter={"mode": "all"}).ext_filter.mode == "all"


def test_plan_request_validation():
    with pytest.raises(ValidationError):
        PlanRequest(model="--x")
    with pytest.raises(ValidationError):
        PlanRequest(model="a b")
    with pytest.raises(ValidationError):
        PlanRequest(effort="ultra")
    with pytest.raises(ValidationError):
        PlanRequest(provider="gpt")
    p = PlanRequest(provider="claude_cli", model="claude-haiku-5-5", effort="low")
    assert p.model == "claude-haiku-5-5"


@pytest.mark.parametrize("bad", ["..\\x", "a/../b", "/abs", "\\abs", "C:\\x", "C:x", ""])
def test_proposal_patch_rejects_bad_dest(bad):
    with pytest.raises(ValidationError):
        ProposalPatch(dest_rel_path=bad)


def test_proposal_patch_and_bulk_ok():
    assert ProposalPatch(dest_rel_path="Docs/a.pdf").dest_rel_path == "Docs/a.pdf"
    with pytest.raises(ValidationError):
        ProposalBulk(user_status="approved")
    with pytest.raises(ValidationError):
        ProposalBulk(ids=[1], filter={"scan_id": 1}, user_status="approved")
    assert ProposalBulk(ids=[1, 2], user_status="rejected").ids == [1, 2]


# ---- entrypoint ----

def test_serve_refuses_non_loopback_host(capsys):
    for host in ("0.0.0.0", "192.168.1.5", "localhost", "::"):
        with pytest.raises(SystemExit) as ei:
            main(["serve", "--host", host, "--no-browser"])
        assert ei.value.code not in (0, None)
    assert "refusing" in capsys.readouterr().err


def test_python_dash_m_refuses_host():
    import subprocess
    import sys

    p = subprocess.run(
        [sys.executable, "-m", "filesorter", "serve", "--host", "0.0.0.0", "--no-browser"],
        capture_output=True, text=True, timeout=60,
    )
    assert p.returncode != 0
    assert "refusing" in p.stderr
