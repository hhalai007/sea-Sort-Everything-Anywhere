"""Root validation gaps (plan 04, F8 / M5). Tmp dirs only."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from filesorter.config import Settings
from filesorter.errors import RootRefused
from filesorter.guard.roots import check_scan_root, validate_scan_root


@pytest.fixture
def fake_env(tmp_path, monkeypatch):
    profile = tmp_path / "Users" / "x"
    local = profile / "AppData" / "Local"
    roaming = profile / "AppData" / "Roaming"
    for d in (local / "Temp", roaming, profile / "Documents"):
        d.mkdir(parents=True)
    monkeypatch.setenv("USERPROFILE", str(profile))
    monkeypatch.setenv("LOCALAPPDATA", str(local))
    monkeypatch.setenv("APPDATA", str(roaming))
    monkeypatch.setenv("TEMP", str(local / "Temp"))
    monkeypatch.setenv("TMP", str(local / "Temp"))
    home = tmp_path / "home"
    home.mkdir()
    return profile, local, roaming, home


def _refused(path, home, settings=None) -> bool:
    return bool(check_scan_root(path, home, settings))


def test_appdata_subfolders_refused(fake_env):
    profile, local, roaming, home = fake_env
    for sub in (roaming / "SomeApp", local / "Programs", profile / "AppData" / "LocalLow"):
        sub.mkdir(parents=True, exist_ok=True)
        assert _refused(sub, home), sub
    deep = roaming / "SomeApp" / "deep"
    deep.mkdir()
    assert _refused(deep, home)


def test_appdata_temp_is_still_allowed(fake_env):
    profile, local, roaming, home = fake_env
    scratch = local / "Temp" / "pytest-1" / "docs"
    scratch.mkdir(parents=True)
    assert check_scan_root(scratch, home) == []
    assert check_scan_root(profile / "Documents", home) == []


def test_real_tmp_still_accepted(tmp_path):
    d = tmp_path / "plain"
    d.mkdir()
    assert check_scan_root(d, tmp_path / "elsewhere_home") == []


def test_root_containing_app_home_refused(tmp_path):
    outer = tmp_path / "outer"
    home = outer / "FileSorterHome"
    home.mkdir(parents=True)
    assert _refused(outer, home)
    other = tmp_path / "other"
    other.mkdir()
    assert check_scan_root(other, home) == []


def test_output_folders_refused(tmp_path):
    home = tmp_path / "h"
    home.mkdir()
    sorted_sub = tmp_path / "_Sorted" / "PDFs"
    sorted_sub.mkdir(parents=True)
    quar = tmp_path / "_FileSorter_Quarantine"
    quar.mkdir()
    assert _refused(sorted_sub, home)
    assert _refused(tmp_path / "_Sorted", home)
    assert _refused(quar, home)
    ok = tmp_path / "plain"
    ok.mkdir()
    assert check_scan_root(ok, home) == []


def test_custom_names_from_settings(tmp_path):
    home = tmp_path / "h"
    home.mkdir()
    s = Settings(sorted_dir="Ordered", quarantine_dir="Held")
    for name in ("ordered", "HELD"):
        d = tmp_path / name
        d.mkdir()
        assert _refused(d, home, s)
        assert not _refused(d, home)


def test_validate_raises(tmp_path):
    home = tmp_path / "h"
    home.mkdir()
    d = tmp_path / "_Sorted"
    d.mkdir()
    with pytest.raises(RootRefused):
        validate_scan_root(d, home)
    ok = tmp_path / "fine"
    ok.mkdir()
    assert Path(validate_scan_root(ok, home)) == Path(os.path.realpath(ok))
