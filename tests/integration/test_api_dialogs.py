"""POST /api/dialogs/pick-folder. The real dialog is never opened: the runner is replaced."""
from __future__ import annotations

import json
import os
import threading

import pytest
from fastapi.testclient import TestClient

from filesorter import config
from filesorter.api import routes_dialogs
from filesorter.api.app import create_app

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
TOKEN = "dialogs-token"
URL = "/api/dialogs/pick-folder"


@pytest.fixture
def app(tmp_path, monkeypatch):
    monkeypatch.setenv("FILESORTER_HOME", str(tmp_path / "apphome"))
    return create_app(config.Settings(), tmp_path / "db" / "t.db", port=PORT,
                      launch_token=TOKEN, static_dir=tmp_path / "nostatic")


@pytest.fixture
def api(app):
    with TestClient(app, base_url=BASE) as c:
        assert c.get(f"/?t={TOKEN}", follow_redirects=False).status_code == 303
        tok = c.get("/api/csrf").json()["token"]
        c.headers.update({"X-CSRF-Token": tok, "Origin": BASE})
        yield c


@pytest.fixture
def calls(monkeypatch):
    """Install a fake runner; set calls.reply to a string or an Exception to raise."""
    class Calls:
        reply: object = json.dumps({"path": ""})
        seen: list = []

    c = Calls()
    c.seen = []

    def fake(initial, timeout=0):
        c.seen.append((initial, timeout))
        if isinstance(c.reply, Exception):
            raise c.reply
        return c.reply

    monkeypatch.setattr(routes_dialogs, "run_picker_subprocess", fake)
    return c


def _line(path):
    return json.dumps({"path": path}) + "\n"


# ------------------------------------------------------------------ security middleware

def test_requires_session_csrf_and_origin(app, calls):
    with TestClient(app, base_url=BASE) as anon:
        assert anon.post(URL, json={}).status_code == 401
    with TestClient(app, base_url=BASE) as c:
        c.get(f"/?t={TOKEN}", follow_redirects=False)
        tok = c.get("/api/csrf").json()["token"]
        assert c.post(URL, json={}, headers={"Origin": BASE}).status_code == 403   # no CSRF
        assert c.post(URL, json={}, headers={"X-CSRF-Token": tok}).status_code == 403  # no Origin
        evil = {"X-CSRF-Token": tok, "Origin": "http://evil.example"}
        assert c.post(URL, json={}, headers=evil).status_code == 403
    assert calls.seen == []   # the picker never ran for a refused request


# ------------------------------------------------------------------ results

def test_success_returns_normalised_path(api, calls, tmp_path):
    d = tmp_path / "pick" / "sub"
    d.mkdir(parents=True)
    # tkinter style: forward slashes and a redundant segment
    calls.reply = _line(str(d).replace("\\", "/") + "/../sub")
    r = api.post(URL, json={})
    assert r.status_code == 200, r.text
    j = r.json()
    assert j == {"path": os.path.normpath(str(d)), "cancelled": False, "ok": True, "reasons": []}


@pytest.mark.parametrize("reply", [_line(""), json.dumps({"path": None}) + "\n"])
def test_cancelled(api, calls, reply):
    calls.reply = reply
    r = api.post(URL, json={})
    assert r.status_code == 200
    assert r.json() == {"path": None, "cancelled": True, "ok": False, "reasons": []}


def test_refused_inside_app_home(api, calls, tmp_path):
    inside = tmp_path / "apphome" / "data"
    inside.mkdir(parents=True)
    calls.reply = _line(str(inside))
    j = api.post(URL, json={}).json()
    assert j["ok"] is False and j["cancelled"] is False and j["path"] is None
    assert j["reasons"]


@pytest.mark.skipif(os.name != "nt", reason="drive roots are a Windows concept")
def test_refused_drive_root(api, calls):
    calls.reply = _line("C:\\")
    j = api.post(URL, json={}).json()
    assert j["ok"] is False and j["reasons"]


def test_bad_paths_from_child_rejected(api, calls, tmp_path):
    f = tmp_path / "file.txt"
    f.write_text("x")
    for bad in (str(tmp_path / "missing"), "relative/dir", str(f), "C:\\a\x00b", "x" * 5000,
                "\\\\server\\share\\x"):
        calls.reply = _line(bad)
        r = api.post(URL, json={})
        assert r.status_code == 200, bad
        j = r.json()
        assert j["ok"] is False and j["path"] is None and j["cancelled"] is False, bad
        assert j["reasons"], bad


@pytest.mark.parametrize("garbage", ["", "not json\n", "[1,2]\n", '{"nope": 1}\n',
                                     '{"path": 5}\n', "A" * 50000])
def test_garbage_output_is_503(api, calls, garbage):
    calls.reply = garbage
    r = api.post(URL, json={})
    assert r.status_code == 503
    assert "Type the folder path instead" in r.json()["detail"]


def test_tkinter_missing_is_503(api, calls):
    calls.reply = routes_dialogs.PickerUnavailable("exit 1")
    r = api.post(URL, json={})
    assert r.status_code == 503
    assert r.json()["detail"] == routes_dialogs.UNAVAILABLE_MSG


def test_timeout_is_504_and_lock_released(api, calls, tmp_path):
    calls.reply = routes_dialogs.PickerTimeout()
    r = api.post(URL, json={})
    assert r.status_code == 504 and r.json()["detail"]
    d = tmp_path / "again"
    d.mkdir()
    calls.reply = _line(str(d))
    assert api.post(URL, json={}).json()["ok"] is True


# ------------------------------------------------------------------ concurrency

def test_second_call_while_open_is_409(api, monkeypatch, tmp_path):
    started, release = threading.Event(), threading.Event()
    d = tmp_path / "picked"
    d.mkdir()

    def slow(initial, timeout=0):
        started.set()
        assert release.wait(10)
        return _line(str(d))

    monkeypatch.setattr(routes_dialogs, "run_picker_subprocess", slow)
    first: dict = {}
    t = threading.Thread(target=lambda: first.update(r=api.post(URL, json={})))
    t.start()
    try:
        assert started.wait(10)
        r2 = api.post(URL, json={})
        assert r2.status_code == 409
        assert "already open" in r2.json()["detail"]
    finally:
        release.set()
        t.join(15)
    assert first["r"].status_code == 200 and first["r"].json()["ok"] is True


# ------------------------------------------------------------------ initial dir

def test_initial_only_used_when_existing_directory(api, calls, tmp_path):
    d = tmp_path / "start"
    d.mkdir()
    f = tmp_path / "f.txt"
    f.write_text("x")
    api.post(URL, json={"initial": str(d)})
    api.post(URL, json={"initial": str(f)})
    api.post(URL, json={"initial": str(tmp_path / "nope")})
    api.post(URL, json={"initial": "relative"})
    api.post(URL, json={"initial": "\\\\server\\share"})
    api.post(URL, json={"initial": "C:\\x\x00y"})
    api.post(URL, json={"initial": None})
    api.post(URL, json={})
    got = [s[0] for s in calls.seen]
    assert got == [os.path.normpath(str(d))] + [None] * 7
    assert all(s[1] == routes_dialogs.PICKER_TIMEOUT_S for s in calls.seen)


# ------------------------------------------------------------------ runner unit tests (no window)

def test_runner_argv_env_and_timeout_kill(monkeypatch):
    seen = {}

    class FakeProc:
        returncode = 0
        killed = False

        def communicate(self, timeout=None):
            if timeout is not None and seen.get("hang"):
                import subprocess
                raise subprocess.TimeoutExpired("x", timeout)
            return b'{"path": ""}\n', b""

        def kill(self):
            FakeProc.killed = True

    def fake_popen(argv, **kw):
        seen["argv"], seen["kw"] = argv, kw
        return FakeProc()

    monkeypatch.setattr(routes_dialogs.subprocess, "Popen", fake_popen)
    monkeypatch.setenv("FILESORTER_HOME", "secret")
    monkeypatch.setenv("FILESORTER_TOKEN", "secret")
    out = routes_dialogs.run_picker_subprocess("C:\\start dir; calc", 5)
    assert out.strip() == '{"path": ""}'
    argv = seen["argv"]
    assert argv[1:3] == ["-I", "-c"] and argv[-1] == "C:\\start dir; calc"
    assert "start dir" not in argv[3]          # initial dir never interpolated into the script
    assert seen["kw"]["shell"] is False
    assert not any(k.upper().startswith("FILESORTER_") for k in seen["kw"]["env"])

    seen["hang"] = True
    with pytest.raises(routes_dialogs.PickerTimeout):
        routes_dialogs.run_picker_subprocess(None, 0.01)
    assert FakeProc.killed is True


def test_runner_nonzero_exit_is_unavailable(monkeypatch):
    class P:
        returncode = 1

        def communicate(self, timeout=None):
            return b"", b""

    monkeypatch.setattr(routes_dialogs.subprocess, "Popen", lambda *a, **k: P())
    with pytest.raises(routes_dialogs.PickerUnavailable):
        routes_dialogs.run_picker_subprocess(None, 1)
