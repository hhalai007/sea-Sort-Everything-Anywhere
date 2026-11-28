"""Isolation fixtures. FROZEN after T01: do not change without a follow-up plan."""
from __future__ import annotations

import os
import subprocess

import pytest


@pytest.fixture(autouse=True)
def _isolated_home(tmp_path, monkeypatch):
    """Point FILESORTER_HOME at a per-test tmp dir so tests never touch real app data."""
    home = tmp_path / "_app_home"
    home.mkdir()
    monkeypatch.setenv("FILESORTER_HOME", str(home))
    return home


def _is_claude(args) -> bool:
    if isinstance(args, (list, tuple)):
        first = args[0] if args else ""
    else:
        first = str(args).strip().split(" ", 1)[0].strip("\"'")
    base = os.path.basename(os.fspath(first)).lower()
    return base in ("claude", "claude.exe")


@pytest.fixture(autouse=True)
def _block_real_claude(request, monkeypatch):
    """Block any subprocess launch of the real `claude` CLI unless marked claude_live."""
    if request.node.get_closest_marker("claude_live"):
        return
    real_popen_init = subprocess.Popen.__init__

    def guarded_init(self, args, *a, **kw):
        if _is_claude(args):
            raise RuntimeError("blocked: real claude CLI invoked in a non-claude_live test")
        return real_popen_init(self, args, *a, **kw)

    # subprocess.run / check_output / etc. all go through Popen.__init__
    monkeypatch.setattr(subprocess.Popen, "__init__", guarded_init)


@pytest.fixture
def tree(tmp_path):
    from tests.helpers.tree import build_tree

    def _build(spec, root=None):
        r = root or (tmp_path / "root")
        r.mkdir(parents=True, exist_ok=True)
        return r, build_tree(r, spec)

    return _build
