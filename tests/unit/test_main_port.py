"""Port selection and browser-open timing for ``filesorter serve``."""

from __future__ import annotations

import socket
import threading
import time

import pytest
import uvicorn

from filesorter import __main__ as cli
from filesorter.ops import instance_lock


@pytest.fixture
def env(tmp_path, monkeypatch):
    home = tmp_path / "home"
    monkeypatch.setenv("FILESORTER_HOME", str(home))
    run_calls: list[int] = []
    opened: list[str] = []
    monkeypatch.setattr(uvicorn, "run", lambda app, **k: run_calls.append(k["port"]))
    monkeypatch.setattr(cli.webbrowser, "open", lambda url, *a, **k: opened.append(url))
    yield home, run_calls, opened
    instance_lock.release(home)


@pytest.fixture
def listener():
    socks = []

    def make() -> tuple[socket.socket, int]:
        s = socket.socket()
        s.bind((cli.LOOPBACK, 0))
        s.listen()
        socks.append(s)
        return s, s.getsockname()[1]

    yield make
    for s in socks:
        s.close()


def test_explicit_busy_port_exits_4(env, listener, capsys):
    home, run_calls, opened = env
    _, port = listener()
    assert cli.main(["serve", "--port", str(port)]) == 4
    assert not run_calls and not opened
    assert not (home / "filesorter.db").exists()
    err = capsys.readouterr().err
    assert f"port {port} is already in use" in err and "--port" in err


def test_default_port_busy_picks_other(env, listener, monkeypatch, capsys):
    _, run_calls, _ = env
    _, busy = listener()
    monkeypatch.setattr(cli, "PREFERRED_PORT", busy)
    assert cli.main(["serve", "--no-browser"]) == 0
    assert len(run_calls) == 1 and run_calls[0] not in (0, busy)
    assert f"Port {busy} is in use" in capsys.readouterr().out


def test_default_port_free_is_used(env, monkeypatch):
    _, run_calls, _ = env
    free = cli._free_port()
    monkeypatch.setattr(cli, "PREFERRED_PORT", free)
    assert cli.main(["serve", "--no-browser"]) == 0
    assert run_calls == [free]


def test_port_zero_gets_free_port(env):
    _, run_calls, _ = env
    assert cli.main(["serve", "--no-browser", "--port", "0"]) == 0
    assert run_calls and run_calls[0] > 0


def test_browser_opens_only_after_server_accepts(env, monkeypatch):
    _, _, opened = env
    port = cli._free_port()
    done = threading.Event()

    def fake_open(url, *a, **k):
        opened.append(url)
        done.set()

    monkeypatch.setattr(cli.webbrowser, "open", fake_open)
    states = {}

    def fake_run(app, **k):
        time.sleep(0.4)  # poller is running but nothing listens yet
        states["early"] = list(opened)
        s = socket.socket()
        s.bind((cli.LOOPBACK, port))
        s.listen()
        try:
            states["opened_after"] = done.wait(5)
        finally:
            s.close()

    monkeypatch.setattr(uvicorn, "run", fake_run)
    assert cli.main(["serve", "--port", str(port)]) == 0
    assert states["early"] == []
    assert states["opened_after"] is True
    assert len(opened) == 1 and opened[0].startswith(f"http://127.0.0.1:{port}/?t=")


def test_browser_never_opens_if_server_never_comes_up(env, monkeypatch):
    _, _, opened = env
    monkeypatch.setattr(cli, "READY_TIMEOUT", 0.2)
    monkeypatch.setattr(uvicorn, "run", lambda app, **k: time.sleep(0.8))
    assert cli.main(["serve", "--port", "0"]) == 0
    assert opened == []


def test_uvicorn_bind_failure_exits_nonzero_with_message(env, monkeypatch, capsys):
    def boom(app, **k):
        raise SystemExit(1)

    monkeypatch.setattr(uvicorn, "run", boom)
    assert cli.main(["serve", "--no-browser", "--port", "0"]) == 1
    assert "could not start" in capsys.readouterr().err
