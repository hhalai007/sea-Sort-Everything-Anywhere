"""Cross-process instance lock (H1): a second serve/recover must exit 3 and touch nothing."""

from __future__ import annotations

import subprocess
import sys

import pytest

from filesorter import __main__ as cli
from filesorter.api.app import create_app
from filesorter.config import Settings
from filesorter.ops import instance_lock

HOLDER = (
    "import sys\n"
    "from filesorter.ops import instance_lock\n"
    "instance_lock.acquire(sys.argv[1])\n"
    "print('ready', flush=True)\n"
    "sys.stdin.readline()\n"
)


@pytest.fixture
def holder(tmp_path):
    home = tmp_path / "home"
    proc = subprocess.Popen(
        [sys.executable, "-c", HOLDER, str(home)],
        stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True,
    )
    assert proc.stdout.readline().strip() == "ready"
    try:
        yield home
    finally:
        proc.stdin.write("\n")
        proc.stdin.flush()
        proc.wait(timeout=20)


def test_reentrant_in_process(tmp_path):
    a = instance_lock.acquire(tmp_path / "h")
    b = instance_lock.acquire(tmp_path / "h")
    assert a is b
    instance_lock.release(tmp_path / "h")


def test_two_create_app_calls_work(tmp_path):
    s = Settings()
    create_app(s, tmp_path / "h" / "filesorter.db")
    create_app(s, tmp_path / "h" / "filesorter.db")
    instance_lock.release(tmp_path / "h")


def test_acquire_raises_when_held_elsewhere(holder):
    with pytest.raises(instance_lock.InstanceLocked):
        instance_lock.acquire(holder)


def test_create_app_refused_when_held(holder):
    with pytest.raises(instance_lock.InstanceLocked):
        create_app(Settings(), holder / "filesorter.db")
    assert not (holder / "filesorter.db").exists()


def test_recover_exits_3_without_touching_db(holder, monkeypatch, capsys):
    monkeypatch.setenv("FILESORTER_HOME", str(holder))
    called = []
    monkeypatch.setattr("filesorter.ops.recovery.recover", lambda *a, **k: called.append(1))
    assert cli.main(["recover"]) == 3
    assert not called
    assert not (holder / "filesorter.db").exists()
    assert "another File Sorter instance is running" in capsys.readouterr().err


def test_serve_exits_3_without_recovery_or_uvicorn(holder, monkeypatch, capsys):
    import uvicorn

    monkeypatch.setenv("FILESORTER_HOME", str(holder))
    called = []
    monkeypatch.setattr("filesorter.ops.recovery.recover", lambda *a, **k: called.append("r"))
    monkeypatch.setattr(uvicorn, "run", lambda *a, **k: called.append("u"))
    assert cli.main(["serve", "--no-browser", "--port", "0"]) == 3
    assert not called
    assert not (holder / "filesorter.db").exists()
    assert "another File Sorter instance is running" in capsys.readouterr().err
