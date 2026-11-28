from __future__ import annotations

import json
import os
import subprocess
from pathlib import Path

import pytest

from filesorter.classifier import claude_cli_provider as ccp
from filesorter.classifier.base import FileDescriptor
from filesorter.classifier.claude_cli_provider import ClaudeCliProvider, create_provider
from filesorter.classifier.registry import get_provider
from filesorter.errors import ConfigError, ProviderUnavailable
from filesorter.models import Action

FIX = Path(__file__).resolve().parent.parent / "fixtures" / "claude_cli"
HELP = (FIX / "help.txt").read_text(encoding="utf-8")
TAXONOMY = ["Documents", "PDFs", "Images", "Other"]
EXE = r"C:\fake\claude.exe"


def fx(name: str) -> str:
    return (FIX / name).read_text(encoding="utf-8")


def descs(n: int, name_fmt: str = "secret_{i}.pdf") -> list[FileDescriptor]:
    return [
        FileDescriptor(i, name_fmt.format(i=i), ".pdf", "<100KB", "application/pdf", "Parent")
        for i in range(n)
    ]


class FakeRunner:
    def __init__(self, responder=None):
        self.calls: list[dict] = []
        self.responder = responder or (lambda call: (0, fx("envelope_success.json"), ""))

    def __call__(self, argv, stdin, timeout, cwd, env):
        call = {
            "argv": list(argv), "stdin": stdin, "timeout": timeout, "cwd": cwd, "env": dict(env),
            "cwd_exists": os.path.isdir(cwd), "cwd_entries": os.listdir(cwd),
        }
        self.calls.append(call)
        r = self.responder(call)
        if isinstance(r, Exception):
            raise r
        return r


def make(runner=None, help_text=HELP, **kw):
    runner = runner or FakeRunner()
    p = ClaudeCliProvider(
        exe_path_resolver=lambda: EXE,
        runner=runner,
        help_text_provider=lambda: help_text,
        **kw,
    )
    return p, runner


def ok_envelope(ids):
    items = [
        {"id": i, "category": "PDFs", "action": "move", "confidence": 0.9, "rationale": "x"}
        for i in ids
    ]
    return json.dumps({"is_error": False, "result": json.dumps({"items": items})})


def test_is_remote_and_registry_gate():
    p, _ = make()
    assert p.is_local is False and p.name == "claude_cli"
    with pytest.raises(ConfigError, match="REMOTE_AI_NOT_ENABLED"):
        get_provider("claude_cli", None, allow_remote=False)


def test_real_help_fixture_flags():
    flags = ccp.parse_flags(HELP)
    for f in ccp.REQUIRED_FLAGS:
        assert f in flags
    assert "--effort" in flags and "--json-schema" in flags and "--restricted" in flags


def test_argv_and_stdin_contract():
    p, r = make(effort="medium", max_budget_usd=0.5)
    out = p.classify(descs(2), TAXONOMY)
    assert len(r.calls) == 1
    argv = r.calls[0]["argv"]
    assert argv[0] == EXE
    assert "-p" in argv
    assert argv[argv.index("--output-format") + 1] == "json"
    t = argv.index("--tools")
    assert argv[t + 1] == "" and argv[t + 2].startswith("--")
    assert "--no-session-persistence" in argv
    assert "--model=claude-haiku-5-5" in argv
    assert "--effort=medium" in argv
    assert "--restricted" in argv and "--strict-mcp-config" in argv
    assert argv[argv.index("--max-budget-usd") + 1] == "0.5"
    assert not any("secret_" in a for a in argv)
    assert [s.file_id for s in out] == [0, 1]
    assert all(s.source == "classifier:claude_cli" for s in out)
    assert out[0].action is Action.MOVE


def test_stdin_has_only_descriptor_fields():
    p, r = make()
    p.classify(descs(2), TAXONOMY)
    payload = json.loads(r.calls[0]["stdin"])
    assert set(payload) == {"taxonomy", "files"}
    assert payload["taxonomy"] == TAXONOMY
    for f in payload["files"]:
        assert set(f) == {"id", "name", "ext", "size_bucket", "mime", "parent_folder"}
    assert "excerpt" not in r.calls[0]["stdin"]
    assert "C:\\" not in r.calls[0]["stdin"]


def test_excerpt_passed_only_when_descriptor_has_it():
    p, r = make()
    d = [FileDescriptor(0, "a.txt", ".txt", "<100KB", "text/plain", "P", excerpt="hello")]
    p.classify(d, TAXONOMY)
    assert json.loads(r.calls[0]["stdin"])["files"][0]["excerpt"] == "hello"


def test_cwd_is_empty_temp_dir_removed_and_env_clean(monkeypatch):
    monkeypatch.setenv("FILESORTER_HOME", "x")
    monkeypatch.setenv("FILESORTER_OTHER", "y")
    p, r = make()
    p.classify(descs(2), TAXONOMY)
    c = r.calls[0]
    assert c["cwd_exists"] and c["cwd_entries"] == []
    assert not os.path.exists(c["cwd"])
    assert not any(k.upper().startswith("FILESORTER_") for k in c["env"])


def test_default_runner_never_uses_shell(monkeypatch):
    seen = {}

    class FakePopen:
        returncode = 0

        def __init__(self, argv, **kw):
            seen["argv"], seen["kw"] = argv, kw

        def communicate(self, inp=None, timeout=None):
            return "out", "err"

    monkeypatch.setattr(ccp.subprocess, "Popen", FakePopen)
    rc, out, _ = ccp.default_runner(["x.exe", "-p"], "in", 5, ".", {})
    assert (rc, out) == (0, "out")
    assert isinstance(seen["argv"], list)
    assert seen["kw"]["shell"] is False


def test_default_runner_kills_on_timeout(monkeypatch):
    events = []

    class FakePopen:
        returncode = None

        def __init__(self, argv, **kw):
            pass

        def communicate(self, inp=None, timeout=None):
            if timeout is not None:
                raise subprocess.TimeoutExpired("x", timeout)
            events.append("reaped")
            return "", ""

        def kill(self):
            events.append("killed")

    monkeypatch.setattr(ccp.subprocess, "Popen", FakePopen)
    with pytest.raises(TimeoutError):
        ccp.default_runner(["x.exe"], "", 1, ".", {})
    assert events == ["killed", "reaped"]


def test_missing_tools_flag_is_unavailable_and_never_runs():
    help_text = "\n".join(
        ln for ln in HELP.splitlines() if "--tools" not in ln
    )
    assert "--tools" not in help_text
    p, r = make(help_text=help_text)
    with pytest.raises(ProviderUnavailable):
        p.classify(descs(2), TAXONOMY)
    assert r.calls == []
    assert p.detect()["available"] is False


def test_missing_effort_runs_with_warning():
    help_text = "\n".join(ln for ln in HELP.splitlines() if "--effort" not in ln)
    p, r = make(help_text=help_text)
    p.classify(descs(2), TAXONOMY)
    assert not any(a.startswith("--effort") for a in r.calls[0]["argv"])
    assert any("--effort" in w for w in p.last_run_report["warnings"])
    assert "--effort" in p.last_run_report["flags_missing"]


def test_max_turns_added_only_if_present():
    p, r = make()
    p.classify(descs(2), TAXONOMY)
    assert "--max-turns" not in r.calls[0]["argv"]  # real help text has no --max-turns
    p2, r2 = make(help_text=HELP + "\n  --max-turns <n>  cap\n", max_turns=2)
    p2.classify(descs(2), TAXONOMY)
    a = r2.calls[0]["argv"]
    assert a[a.index("--max-turns") + 1] == "2"


def test_cmd_shim_refused(tmp_path):
    shim = tmp_path / "claude.cmd"
    shim.write_text("@echo off")
    p = ClaudeCliProvider(
        exe_path_resolver=ccp.default_exe_resolver(str(shim)), runner=FakeRunner(),
        help_text_provider=lambda: HELP,
    )
    with pytest.raises(ProviderUnavailable):
        p.classify(descs(1), TAXONOMY)
    d = p.detect()
    assert d["available"] is False and "claude.cmd" in d["reason"]


def test_exe_not_found_unavailable(monkeypatch):
    monkeypatch.setattr(ccp.shutil, "which", lambda _n: None)
    p = ClaudeCliProvider(
        exe_path_resolver=ccp.default_exe_resolver(None), runner=FakeRunner(),
        help_text_provider=lambda: HELP,
    )
    d = p.detect()
    assert d["available"] is False and "not found" in d["reason"]


def test_which_returning_cmd_is_refused(monkeypatch):
    monkeypatch.setattr(ccp.shutil, "which", lambda _n: r"C:\x\claude.cmd")
    with pytest.raises(ProviderUnavailable):
        ccp.default_exe_resolver(None)()


def test_detect_available_and_version():
    def responder(call):
        if "--version" in call["argv"]:
            return 0, "2.1.295 (Claude Code)\n", ""
        return 0, HELP, ""

    p = ClaudeCliProvider(exe_path_resolver=lambda: EXE, runner=FakeRunner(responder))
    d = p.detect()
    assert d["available"] is True and d["version"].startswith("2.1.295")
    assert "--max-turns" in d["flags_missing"]


@pytest.mark.parametrize("model", ["--x", "a b", "a" * 101, "", "-p"])
def test_bad_model_rejected(model):
    with pytest.raises(ConfigError):
        ClaudeCliProvider(model=model)


def test_bad_effort_rejected():
    with pytest.raises(ConfigError):
        ClaudeCliProvider(effort="ultra")


@pytest.mark.parametrize(
    "responder,reason",
    [
        (lambda c: TimeoutError("t"), "timeout"),
        (lambda c: (1, "", "boom"), "exit_code"),
        (lambda c: (0, fx("envelope_is_error.json"), ""), "is_error"),
        (lambda c: (0, "not json", ""), "bad_json"),
        (lambda c: (0, fx("envelope_extra_fields.json"), ""), "schema"),
        (lambda c: (0, ok_envelope([0, 99]), ""), "unknown_ids"),
        (lambda c: (0, ok_envelope([0, 0]), ""), "duplicate_ids"),
    ],
)
def test_failures_fall_back_to_rules(responder, reason):
    p, r = make(FakeRunner(responder))
    out = p.classify(descs(2), TAXONOMY)
    assert len(out) == 2
    assert all("fallback:claude_cli" in s.source and reason in s.source for s in out)
    assert p.last_run_report["fallback_count"] == 2
    assert p.last_run_report["provider_used"] == "rules"


def test_missing_ids_fall_back_for_those_only():
    p, _ = make(FakeRunner(lambda c: (0, ok_envelope([0]), "")))
    out = {s.file_id: s for s in p.classify(descs(3), TAXONOMY)}
    assert out[0].source == "classifier:claude_cli"
    assert "fallback:claude_cli:missing_id" in out[1].source
    assert "fallback:claude_cli:missing_id" in out[2].source
    assert p.last_run_report["fallback_count"] == 2


def test_circuit_breaker_after_three_failures():
    p, r = make(FakeRunner(lambda c: (1, "", "x")), batch_size=1)
    out = p.classify(descs(6), TAXONOMY)
    assert len(r.calls) == 3
    assert len(out) == 6
    assert "circuit_open" in out[5].source
    assert any("circuit" in w for w in p.last_run_report["warnings"])


def test_success_resets_failure_counter():
    seq = iter([(1, "", "x"), (1, "", "x"), None, (1, "", "x"), (1, "", "x")])

    def responder(call):
        n = next(seq)
        if n is None:
            ids = [d["id"] for d in json.loads(call["stdin"])["files"]]
            return 0, ok_envelope(ids), ""
        return n

    p, r = make(FakeRunner(responder), batch_size=1)
    p.classify(descs(5), TAXONOMY)
    assert len(r.calls) == 5


def test_batching_60_with_25_is_three_calls():
    def responder(call):
        ids = [d["id"] for d in json.loads(call["stdin"])["files"]]
        return 0, ok_envelope(ids), ""

    p, r = make(FakeRunner(responder), batch_size=25)
    out = p.classify(descs(60), TAXONOMY)
    assert len(r.calls) == 3
    assert [len(json.loads(c["stdin"])["files"]) for c in r.calls] == [25, 25, 10]
    assert len(out) == 60 and p.last_run_report["fallback_count"] == 0
    assert p.last_run_report["provider_used"] == "claude_cli"


@pytest.mark.parametrize("name", ["envelope_success.json", "envelope_fenced.json"])
def test_success_envelopes(name):
    p, _ = make(FakeRunner(lambda c: (0, fx(name), "")))
    out = p.classify(descs(2), TAXONOMY)
    assert [s.category for s in out] == ["PDFs", "Images"]
    assert all(s.source == "classifier:claude_cli" for s in out)


def test_structured_output_field():
    p, _ = make(FakeRunner(lambda c: (0, fx("envelope_structured_output.json"), "")))
    out = p.classify(descs(2), TAXONOMY)
    assert out[1].action is Action.KEEP and out[1].source == "classifier:claude_cli"


def test_create_provider_from_settings():
    class Cfg:
        claude_cli_path = None
        claude_model = "claude-sonnet-5-5"
        claude_effort = "high"
        claude_timeout_s = 30
        claude_batch_size = 7
        claude_max_turns = 1
        claude_max_budget_usd = 1.5
        claude_max_consecutive_failures = 2

    p = create_provider(Cfg())
    assert (p.model, p.effort, p.batch_size, p.max_consecutive_failures) == (
        "claude-sonnet-5-5", "high", 7, 2,
    )
    assert p.is_local is False
    assert get_provider("claude_cli", Cfg(), allow_remote=True).name == "claude_cli"
