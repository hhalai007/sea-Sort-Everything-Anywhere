"""T19: quarantine and settings routes (TestClient with session + CSRF + Origin; tmp dirs only)."""
from __future__ import annotations

import time

import pytest
from fastapi.testclient import TestClient

from filesorter import config
from filesorter.api import routes_settings
from filesorter.api.app import create_app
from filesorter.classifier.claude_cli_provider import ClaudeCliProvider
from filesorter.db import repo
from filesorter.db.connection import connect
from filesorter.fsutil.probe import RealFsProbe
from filesorter.models import AGE_FILTER_OFF, ExtFilter, ExtFilterMode, JournalOp, JournalState
from filesorter.ops import quarantine as q

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
TOKEN = "t19-token"
OLD = time.time() - 3 * 24 * 3600
ALL = ExtFilter(ExtFilterMode.ALL)


@pytest.fixture
def app(tmp_path):
    return create_app(
        config.Settings(), tmp_path / "db" / "t.db", port=PORT, launch_token=TOKEN,
        static_dir=tmp_path / "nostatic",
    )


@pytest.fixture
def client(app):
    with TestClient(app, base_url=BASE) as c:
        assert c.get(f"/?t={TOKEN}", follow_redirects=False).status_code == 303
        yield c


def hdr(c):
    return {"X-CSRF-Token": c.get("/api/csrf").json()["token"], "Origin": BASE}


def wait_job(c, job_id, timeout=20):
    end = time.time() + timeout
    while time.time() < end:
        j = c.get(f"/api/jobs/{job_id}").json()
        if j["status"] in ("completed", "failed", "cancelled"):
            return j
        time.sleep(0.05)
    raise AssertionError("job timeout")


@pytest.fixture
def quarantined(app, tree):
    """Two files really quarantined in a tmp tree; returns (root, paths, ids)."""
    root, paths = tree({
        "a.pdf": {"content": "alpha" * 50, "mtime": OLD},
        "b.txt": {"content": "beta" * 50, "mtime": OLD},
    })
    conn = connect(app.state.db_path)
    st = app.state.settings
    scan = repo.create_scan(conn, str(root), ALL)
    batch = repo.create_batch(conn, scan, "execute")
    for rel in ("a.pdf", "b.txt"):
        p = paths[rel]
        s = p.stat()
        req = q.build_quarantine_request(root, st, batch, p, rel, s.st_size, s.st_mtime_ns, ALL,
                                         AGE_FILTER_OFF)
        (res,) = q.quarantine_group(conn, batch, [req], RealFsProbe(), st)
        assert res.ok, res.error
    ids = [r["id"] for r in repo.list_quarantine(conn)]
    conn.close()
    return root, paths, ids


# ---- quarantine ----------------------------------------------------------------------------


def test_requires_session(app):
    with TestClient(app, base_url=BASE) as anon:
        assert anon.get("/api/quarantine").status_code == 401
        assert anon.get("/api/settings").status_code == 401


def test_mutations_need_csrf_and_origin(client, quarantined):
    _, _, ids = quarantined
    body = {"ids": ids[:1]}
    assert client.post("/api/quarantine/restore", json=body).status_code == 403
    h = hdr(client)
    h["Origin"] = "http://evil.example"
    assert client.post("/api/quarantine/restore", json=body, headers=h).status_code == 403


def test_list_and_state_filter(client, quarantined):
    r = client.get("/api/quarantine")
    assert r.status_code == 200
    items = r.json()
    assert {i["name"] for i in items} == {"a.pdf", "b.txt"}
    assert all(i["state"] == "active" for i in items)
    assert len(client.get("/api/quarantine?state=active").json()) == 2
    assert client.get("/api/quarantine?state=purged").json() == []
    assert client.get("/api/quarantine?state=bogus").status_code == 422


def test_restore_works(client, quarantined):
    root, paths, ids = quarantined
    assert not paths["a.pdf"].exists()
    r = client.post("/api/quarantine/restore", json={"ids": ids[:1]}, headers=hdr(client))
    assert r.status_code == 200
    j = wait_job(client, r.json()["job_id"])
    assert j["status"] == "completed", j
    assert j["result"]["ok_count"] == 1 and j["result"]["failed_count"] == 0
    assert paths["a.pdf"].read_bytes() == b"alpha" * 50
    states = {i["id"]: i["state"] for i in client.get("/api/quarantine").json()}
    assert states[ids[0]] == "restored" and states[ids[1]] == "active"
    assert not paths["b.txt"].exists()


def test_restore_unknown_id_reports_failure(client):
    r = client.post("/api/quarantine/restore", json={"ids": [999]}, headers=hdr(client))
    j = wait_job(client, r.json()["job_id"])
    assert j["result"]["failed_count"] == 1 and j["result"]["ok_count"] == 0


def test_restore_empty_ids_is_422(client):
    r = client.post("/api/quarantine/restore", json={"ids": []}, headers=hdr(client))
    assert r.status_code == 422


WRONG_PHRASES = ["", "purge 2 files", "PURGE 1 FILES", "PURGE 2 FILES ", "PURGE 2"]


@pytest.mark.parametrize("phrase", WRONG_PHRASES)
def test_purge_wrong_phrase_400_and_changes_nothing(client, quarantined, phrase):
    _, _, ids = quarantined
    r = client.post(
        "/api/quarantine/purge", json={"ids": ids, "confirm": phrase}, headers=hdr(client)
    )
    assert r.status_code == 400
    items = client.get("/api/quarantine").json()
    assert len(items) == 2 and all(i["state"] == "active" for i in items)
    for i in items:
        from pathlib import Path
        assert Path(i["quarantine_path"]).exists()


def test_purge_duplicate_ids_400(client, quarantined):
    _, _, ids = quarantined
    r = client.post(
        "/api/quarantine/purge",
        json={"ids": [ids[0], ids[0]], "confirm": "PURGE 2 FILES"}, headers=hdr(client),
    )
    assert r.status_code == 400


def test_purge_with_exact_phrase(client, quarantined):
    from pathlib import Path
    _, paths, ids = quarantined
    qpaths = {i["id"]: Path(i["quarantine_path"]) for i in client.get("/api/quarantine").json()}
    r = client.post(
        "/api/quarantine/purge", json={"ids": ids[:1], "confirm": "PURGE 1 FILES"},
        headers=hdr(client),
    )
    assert r.status_code == 200
    j = wait_job(client, r.json()["job_id"])
    assert j["result"]["ok_count"] == 1
    assert not qpaths[ids[0]].exists() and qpaths[ids[1]].exists()
    assert not paths["a.pdf"].exists()
    assert len(client.get("/api/quarantine?state=purged").json()) == 1
    # a purged entry cannot be restored
    r = client.post("/api/quarantine/restore", json={"ids": ids[:1]}, headers=hdr(client))
    assert wait_job(client, r.json()["job_id"])["result"]["failed_count"] == 1


def test_manifest_still_readable_after_restore(client, quarantined):
    root, _, ids = quarantined
    client.post("/api/quarantine/restore", json={"ids": ids[:1]}, headers=hdr(client))
    # sanity: manifest module reachable from the API layer's data
    qroot = root / config.Settings().quarantine_dir
    assert q.rebuild_from_manifests(qroot) is not None


# ---- settings ------------------------------------------------------------------------------


def test_get_settings_defaults(client):
    s = client.get("/api/settings").json()
    assert s["provider"] == "rules" and s["allow_remote_ai"] is False
    assert s["claude_model"] == "claude-haiku-5-5"


def test_put_settings_merges_saves_and_publishes(client, app):
    r = client.put(
        "/api/settings", json={"recent_minutes": 42, "claude_effort": "high"},
        headers=hdr(client),
    )
    assert r.status_code == 200 and r.json()["recent_minutes"] == 42
    assert app.state.settings.recent_minutes == 42
    assert client.get("/api/settings").json()["claude_effort"] == "high"
    assert config.load().recent_minutes == 42  # persisted in the tmp app home
    # untouched fields keep their values
    assert client.get("/api/settings").json()["sorted_dir"] == "_Sorted"


def test_folder_rename_blocked_with_active_quarantine_then_allowed(client, app, quarantined):
    _, _, ids = quarantined
    for patch in ({"sorted_dir": "_Other"}, {"quarantine_dir": "_Q2"}):
        r = client.put("/api/settings", json=patch, headers=hdr(client))
        assert r.status_code == 409, r.text
        assert "restore" in r.json()["detail"].lower()
    assert app.state.settings.sorted_dir == "_Sorted"
    # unrelated settings and no-op folder values are unaffected
    r = client.put(
        "/api/settings", json={"recent_minutes": 7, "sorted_dir": "_Sorted"}, headers=hdr(client)
    )
    assert r.status_code == 200
    r = client.post("/api/quarantine/restore", json={"ids": ids}, headers=hdr(client))
    assert wait_job(client, r.json()["job_id"])["result"]["ok_count"] == 2
    r = client.put("/api/settings", json={"sorted_dir": "_Other"}, headers=hdr(client))
    assert r.status_code == 200 and r.json()["sorted_dir"] == "_Other"


def test_folder_rename_blocked_with_undoable_move(client, app, tmp_path):
    conn = connect(app.state.db_path)
    scan = repo.create_scan(conn, str(tmp_path), ALL)
    batch = repo.create_batch(conn, scan, "execute")
    jid = repo.insert_journal(
        conn, batch, JournalOp.MOVE, str(tmp_path / "a"), str(tmp_path / "_Sorted" / "a")
    )
    repo.update_journal_state(conn, jid, JournalState.COMMITTED, reversible=1)
    r = client.put("/api/settings", json={"quarantine_dir": "_Q2"}, headers=hdr(client))
    assert r.status_code == 409, r.text
    assert client.put(
        "/api/settings", json={"recent_minutes": 9}, headers=hdr(client)
    ).status_code == 200
    repo.update_journal_state(conn, jid, JournalState.UNDONE, reversible=0)
    conn.close()
    r = client.put("/api/settings", json={"quarantine_dir": "_Q2"}, headers=hdr(client))
    assert r.status_code == 200


def test_put_requires_csrf(client):
    assert client.put("/api/settings", json={"recent_minutes": 1}).status_code == 403


@pytest.mark.parametrize(
    "patch",
    [
        {"ollama_url": "http://example.com:11434"},
        {"ollama_url": "http://192.168.1.5:11434"},
        {"sorted_dir": "a/b"},
        {"sorted_dir": "a\\b"},
        {"quarantine_dir": ".."},
        {"claude_model": "--evil"},
        {"claude_model": "a b"},
        {"claude_effort": "ultra"},
        {"provider": "claude_cli"},
        {"provider": "nonsense"},
        {"allow_remote_ai": False, "provider": "claude_cli"},
        {"default_include_extensions": ["*"]},
        {"default_include_extensions": [".a.b"]},
        {"claude_timeout_s": 1},
        {"no_such_setting": 1},
    ],
)
def test_put_rejects_invalid_and_changes_nothing(client, app, patch):
    before = client.get("/api/settings").json()
    r = client.put("/api/settings", json=patch, headers=hdr(client))
    assert r.status_code == 422, r.text
    assert isinstance(r.json()["detail"], str) and r.json()["detail"]
    assert client.get("/api/settings").json() == before
    assert not (config.settings_path()).exists()  # nothing was saved


def test_put_rejects_cmd_cli_path(client, tmp_path):
    shim = tmp_path / "claude.cmd"
    shim.write_text("@echo off\n")
    r = client.put("/api/settings", json={"claude_cli_path": str(shim)}, headers=hdr(client))
    assert r.status_code == 422
    r = client.put("/api/settings", json={"claude_cli_path": "claude.exe"}, headers=hdr(client))
    assert r.status_code == 422
    r = client.put(
        "/api/settings", json={"claude_cli_path": str(tmp_path / "missing" / "claude.exe")},
        headers=hdr(client),
    )
    assert r.status_code == 422


def test_put_accepts_claude_exe_path_without_running_it(client, tmp_path):
    exe = tmp_path / "claude.exe"
    exe.write_bytes(b"not a real binary")
    r = client.put("/api/settings", json={"claude_cli_path": str(exe)}, headers=hdr(client))
    assert r.status_code == 200 and r.json()["claude_cli_path"] == str(exe)


def test_remote_enable_flow(client, app):
    # Selecting claude_cli first is refused ...
    r = client.put("/api/settings", json={"provider": "claude_cli"}, headers=hdr(client))
    assert r.status_code == 422
    # ... enabling remote AI alone is fine and leaves the provider on rules ...
    r = client.put("/api/settings", json={"allow_remote_ai": True}, headers=hdr(client))
    assert r.status_code == 200 and r.json()["provider"] == "rules"
    # ... then claude_cli with model and effort can be chosen ...
    r = client.put(
        "/api/settings",
        json={
            "provider": "claude_cli", "claude_model": "claude-sonnet-5-5",
            "claude_effort": "max",
        },
        headers=hdr(client),
    )
    assert r.status_code == 200
    assert app.state.settings.provider == "claude_cli"
    # ... and turning remote AI off while claude_cli is selected is refused.
    r = client.put("/api/settings", json={"allow_remote_ai": False}, headers=hdr(client))
    assert r.status_code == 422
    r = client.put(
        "/api/settings", json={"allow_remote_ai": False, "provider": "rules"}, headers=hdr(client)
    )
    assert r.status_code == 200 and r.json()["allow_remote_ai"] is False


def test_put_extensions_normalised(client):
    r = client.put(
        "/api/settings", json={"default_include_extensions": ["PDF", ".Jpg", "pdf"]},
        headers=hdr(client),
    )
    assert r.status_code == 200
    assert r.json()["default_include_extensions"] == [".jpg", ".pdf"]


def test_put_non_object_body_422(client):
    assert client.put("/api/settings", json=[1, 2], headers=hdr(client)).status_code == 422


# ---- providers (no real claude process) ----------------------------------------------------


@pytest.fixture(autouse=True)
def no_ollama(monkeypatch):
    monkeypatch.setattr(routes_settings, "check_ollama", lambda url: (False, "stubbed offline"))


def by_name(c):
    r = c.get("/api/providers")
    assert r.status_code == 200
    return {p["name"]: p for p in r.json()}


def test_providers_claude_available(client, monkeypatch):
    monkeypatch.setattr(
        ClaudeCliProvider, "detect",
        lambda self: {
            "available": True, "reason": "ok", "version": "x", "flags_missing": ["--effort"],
        },
    )
    p = by_name(client)
    assert p["rules"]["available"] is True and p["rules"]["is_local"] is True
    assert p["ollama"]["available"] is False and p["ollama"]["reason"] == "stubbed offline"
    c = p["claude_cli"]
    assert c["is_local"] is False and c["available"] is True
    assert c["flags_missing"] == ["--effort"]
    assert c["efforts"] == ["low", "medium", "high", "xhigh", "max"]
    assert c["models_presets"] == list(config.CLAUDE_MODEL_PRESETS)


def test_providers_claude_unavailable(client, monkeypatch):
    monkeypatch.setattr(
        ClaudeCliProvider, "detect",
        lambda self: {
            "available": False, "reason": "required flags missing: --tools",
            "version": None, "flags_missing": ["--tools"],
        },
    )
    c = by_name(client)["claude_cli"]
    assert c["available"] is False and "--tools" in c["reason"]
    assert c["flags_missing"] == ["--tools"]


def test_providers_detect_exception_is_contained(client, monkeypatch):
    def boom(self):
        raise RuntimeError("probe exploded")

    monkeypatch.setattr(ClaudeCliProvider, "detect", boom)
    c = by_name(client)["claude_cli"]
    assert c["available"] is False and "probe exploded" in c["reason"]


def test_providers_not_found_without_spawning(client, monkeypatch):
    # Real detect(): resolver cannot find a claude exe, so nothing is ever spawned.
    monkeypatch.setattr("shutil.which", lambda name: None)
    c = by_name(client)["claude_cli"]
    assert c["available"] is False and c["reason"]
