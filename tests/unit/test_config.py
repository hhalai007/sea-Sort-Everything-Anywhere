from __future__ import annotations

import json
import os
from pathlib import Path

import pytest

from filesorter import config
from filesorter.config import CLAUDE_MODEL_PRESETS, Settings
from filesorter.errors import ConfigError


def test_defaults():
    s = Settings()
    assert s.taxonomy[-1] == "Other" and len(s.taxonomy) == 13
    assert s.sorted_dir == "_Sorted"
    assert s.quarantine_dir == "_FileSorter_Quarantine"
    assert s.dest_pattern == "{category}"
    assert s.provider == "rules"
    assert s.ollama_url == "http://127.0.0.1:11434"
    assert s.send_excerpt is False and s.excerpt_bytes == 512
    assert s.quarantine_min_confidence == 0.9
    assert s.recent_minutes == 10 and s.block_hidden is False
    assert s.max_path == 259 and s.extra_protected_names == []
    assert s.default_include_extensions == [] and s.prescan_max_files == 200000
    assert s.allow_remote_ai is False and s.allow_remote_excerpt is False
    assert s.claude_cli_path is None
    assert s.claude_model == "claude-haiku-5-5" and s.claude_effort == "low"
    assert (s.claude_timeout_s, s.claude_batch_size) == (120, 25)
    assert s.claude_max_consecutive_failures == 3 and s.claude_max_turns == 1
    assert s.claude_max_budget_usd is None
    assert CLAUDE_MODEL_PRESETS == ("claude-opus-5-5", "claude-sonnet-5-5", "claude-haiku-5-5")
    assert s.category_for_ext(".PDF") == "PDFs"
    assert s.category_for_ext(".zzz") == "Other"


def test_app_home_env_and_fallback(monkeypatch, tmp_path):
    monkeypatch.setenv("FILESORTER_HOME", str(tmp_path / "h"))
    assert config.app_home() == tmp_path / "h"
    monkeypatch.delenv("FILESORTER_HOME")
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    assert config.app_home() == tmp_path / "local" / "FileSorter"


def test_round_trip(monkeypatch, tmp_path):
    monkeypatch.setenv("FILESORTER_HOME", str(tmp_path / "home"))
    assert config.load() == Settings()  # missing file -> defaults
    s = Settings(
        recent_minutes=3,
        default_include_extensions=["PDF", ".Jpg", "(none)"],
        provider="ollama",
        claude_max_budget_usd=0.5,
    )
    assert s.default_include_extensions == ["", ".jpg", ".pdf"]
    p = config.save(s)
    assert p == tmp_path / "home" / "settings.json"
    assert config.load() == s
    assert [x.name for x in (tmp_path / "home").iterdir()] == ["settings.json"]


def test_save_refuses_outside_home(monkeypatch, tmp_path):
    monkeypatch.setenv("FILESORTER_HOME", str(tmp_path / "home"))
    with pytest.raises(ConfigError):
        config.save(Settings(), tmp_path / "elsewhere.json")
    assert not (tmp_path / "elsewhere.json").exists()


def test_load_corrupt_and_unknown(monkeypatch, tmp_path):
    monkeypatch.setenv("FILESORTER_HOME", str(tmp_path))
    (tmp_path / "settings.json").write_text("{not json", encoding="utf-8")
    with pytest.raises(ConfigError):
        config.load()
    (tmp_path / "settings.json").write_text(json.dumps({"bogus": 1}), encoding="utf-8")
    with pytest.raises(ConfigError):
        config.load()


@pytest.mark.parametrize(
    "kwargs",
    [
        {"sorted_dir": "a/b"},
        {"sorted_dir": ".."},
        {"quarantine_dir": "x\\y"},
        {"quarantine_dir": ""},
        {"dest_pattern": "../{category}"},
        {"dest_pattern": "nocategory"},
        {"dest_pattern": "C:/{category}"},
        {"ollama_url": "http://example.com:11434"},
        {"ollama_url": "http://192.168.1.5:11434"},
        {"ollama_url": "ftp://127.0.0.1"},
        {"claude_model": "--evil"},
        {"claude_model": "a b"},
        {"claude_effort": "ultra"},
        {"provider": "bogus"},
        {"provider": "claude_cli"},  # remote not enabled
        {"claude_timeout_s": 5},
        {"claude_timeout_s": 601},
        {"claude_batch_size": 0},
        {"claude_batch_size": 101},
        {"claude_max_budget_usd": 0},
        {"quarantine_min_confidence": 1.5},
        {"default_include_extensions": ["a*"]},
        {"extra_protected_names": ["a/b"]},
        {"claude_cli_path": "claude.exe"},
    ],
)
def test_invalid_values_raise_config_error(kwargs):
    with pytest.raises(ConfigError):
        Settings(**kwargs)


def test_assignment_validated():
    s = Settings()
    with pytest.raises(ConfigError):
        s.claude_model = "--evil"


def test_ollama_loopback_variants():
    for url in ("http://localhost:11434", "http://127.0.0.1:1", "http://[::1]:11434"):
        assert Settings(ollama_url=url).ollama_url == url


def test_claude_cli_path_rules(tmp_path):
    cmd = tmp_path / "claude.cmd"
    cmd.write_text("x")
    with pytest.raises(ConfigError):
        Settings(claude_cli_path=str(cmd))
    with pytest.raises(ConfigError):
        Settings(claude_cli_path=str(tmp_path / "claude.exe"))  # missing
    exe = tmp_path / "claude.exe"
    exe.write_bytes(b"MZ")
    assert Settings(claude_cli_path=str(exe)).claude_cli_path == str(exe)
    other = tmp_path / "other.exe"
    other.write_bytes(b"MZ")
    with pytest.raises(ConfigError):
        Settings(claude_cli_path=str(other))


def test_claude_cli_provider_with_remote_enabled():
    s = Settings(provider="claude_cli", allow_remote_ai=True, claude_model="claude-sonnet-5-5",
                 claude_effort="max")
    assert s.provider == "claude_cli"


def test_extension_map_must_match_taxonomy():
    with pytest.raises(ConfigError):
        Settings(extension_map={"Nope": [".x"]})
    assert os.name  # keep import used
    assert isinstance(Path("."), Path)
