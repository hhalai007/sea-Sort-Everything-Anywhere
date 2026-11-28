"""T28: end-to-end Claude CLI provider flow with a FAKE runner (the real binary is never run).

The real ``ClaudeCliProvider`` is registered through the registry with an injected fake runner
and ``help_text_provider``, then driven through the real HTTP API.
"""
from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from tests.helpers.tree import build_tree

from filesorter import config
from filesorter.api.app import create_app
from filesorter.classifier import registry
from filesorter.classifier.claude_cli_provider import ClaudeCliProvider
from filesorter.db.connection import connect

PORT = 8765
BASE = f"http://127.0.0.1:{PORT}"
TOKEN = "t28-claude-token"
OLD = 1_600_000_000
FIX = Path(__file__).resolve().parent.parent / "fixtures" / "claude_cli"
HELP = (FIX / "help.txt").read_text(encoding="utf-8")
EXE = r"C:\fake\claude.exe"
SECRET = "TOPSECRET-EXCERPT-MARKER"

SPEC = {
    "a.pdf": {"content": "pdf-1", "mtime": OLD},
    "b.pdf": {"content": "pdf-2", "mtime": OLD},
    "Taxes/c.pdf": {"content": "pdf-3", "mtime": OLD},
    "Taxes/d.pdf": {"content": "pdf-4", "mtime": OLD},
    "e.pdf": {"content": "pdf-5", "mtime": OLD},
    "page.html": {"content": f"<html>{SECRET}</html>", "mtime": OLD},
    "page_files/asset.png": {"content": "png", "mtime": OLD},
    "photo.jpg": {"content": "jpg", "mtime": OLD},
    "notes.docx": {"content": "docx", "mtime": OLD},
    "IMG_1.CR2": {"content": "raw", "mtime": OLD},
    "IMG_1.xmp": {"content": "xmp", "mtime": OLD},
}
SELECTED = {"a.pdf", "b.pdf", "c.pdf", "d.pdf", "e.pdf", "page.html"}
NOT_SELECTED_NAMES = ["photo.jpg", "notes.docx", "IMG_1.CR2", "IMG_1.xmp", "asset.png"]
ALLOW = {"mode": "allow", "extensions": [".pdf", ".html"]}


def snapshot(root: Path) -> dict[str, str]:
    out: dict[str, str] = {}
    for dp, dns, fns in os.walk(root):
        for d in dns:
            out[os.path.relpath(Path(dp) / d, root) + os.sep] = "<dir>"
        for f in fns:
            p = Path(dp) / f
            out[os.path.relpath(p, root)] = hashlib.sha256(p.read_bytes()).hexdigest()
    return out


def ok_envelope(ids: list[int]) -> str:
    items = [{"id": i, "category": "PDFs", "action": "move", "confidence": 0.9,
              "rationale": "fake"} for i in ids]
    return json.dumps({"is_error": False, "result": json.dumps({"items": items})})


def ids_of(call: dict) -> list[int]:
    return [f["id"] for f in json.loads(call["stdin"])["files"]]


class FakeRunner:
    """Records every invocation; never starts a process."""

    def __init__(self, responder=None):
        self.calls: list[dict] = []
        self.responder = responder or (lambda call: (0, ok_envelope(ids_of(call)), ""))

    def __call__(self, argv, stdin, timeout, cwd, env):
        call = {"argv": list(argv), "stdin": stdin, "timeout": timeout, "cwd": cwd}
        self.calls.append(call)
        r = self.responder(call)
        if isinstance(r, Exception):
            raise r
        return r


class Api:
    def __init__(self, c: TestClient) -> None:
        self.c = c
        self._h: dict[str, str] | None = None

    def hdr(self) -> dict[str, str]:
        if self._h is None:
            self._h = {"X-CSRF-Token": self.c.get("/api/csrf").json()["token"], "Origin": BASE}
        return self._h

    def get(self, url):
        return self.c.get(url)

    def post(self, url, json=None):
        return self.c.post(url, json=json, headers=self.hdr())

    def put(self, url, json=None):
        return self.c.put(url, json=json, headers=self.hdr())

    def wait(self, job_id: str, timeout: float = 30.0) -> dict:
        end = time.monotonic() + timeout
        while time.monotonic() < end:
            j = self.get(f"/api/jobs/{job_id}").json()
            if j["status"] in ("completed", "failed", "cancelled"):
                return j
            time.sleep(0.02)
        raise AssertionError("job timeout")

    def scan(self, root: Path) -> int:
        r = self.post("/api/scans", {"root": str(root), "ext_filter": ALLOW})
        assert r.status_code == 200, r.text
        assert self.wait(r.json()["job_id"])["status"] == "completed"
        return r.json()["scan_id"]

    def plan(self, sid: int, body: dict) -> dict:
        r = self.post(f"/api/scans/{sid}/plan", body)
        assert r.status_code == 200, r.text
        j = self.wait(r.json()["job_id"])
        assert j["status"] == "completed", j
        return j["result"]

    def proposals(self, sid: int) -> list[dict]:
        r = self.get(f"/api/proposals?scan_id={sid}&page_size=500")
        assert r.status_code == 200, r.text
        return r.json()["items"]


@pytest.fixture
def runner_box():
    """Holds the fake runner and the factory kwargs; the registered factory reads cfg per plan."""
    box = {"runner": FakeRunner(), "providers": []}

    def factory(cfg):
        p = ClaudeCliProvider(
            exe_path_resolver=lambda: EXE,
            runner=box["runner"],
            help_text_provider=lambda: HELP,
            model=cfg.claude_model,
            effort=cfg.claude_effort,
            timeout_s=cfg.claude_timeout_s,
            batch_size=cfg.claude_batch_size,
            max_turns=cfg.claude_max_turns,
            max_budget_usd=cfg.claude_max_budget_usd,
            max_consecutive_failures=cfg.claude_max_consecutive_failures,
        )
        box["providers"].append(p)
        return p

    registry.register_provider("claude_cli", factory)
    try:
        yield box
    finally:
        registry.unregister_provider("claude_cli")


@pytest.fixture
def world(tmp_path, runner_box):
    root = tmp_path / "root"
    root.mkdir()
    build_tree(root, SPEC)
    db = tmp_path / "db" / "t.db"
    app = create_app(config.Settings(), db, port=PORT, launch_token=TOKEN,
                     static_dir=tmp_path / "nostatic")
    with TestClient(app, base_url=BASE) as c:
        assert c.get(f"/?t={TOKEN}", follow_redirects=False).status_code in (303, 404)
        yield Api(c), root, db, runner_box, tmp_path


def enable_remote(api: Api, **extra) -> None:
    r = api.put("/api/settings", {"allow_remote_ai": True, **extra})
    assert r.status_code == 200, r.text


# ------------------------------------------------------------------------------ gating


def test_plan_is_409_until_remote_ai_is_enabled_and_runner_never_called(world):
    api, root, db, box, _ = world
    sid = api.scan(root)
    r = api.post(f"/api/scans/{sid}/plan", {"provider": "claude_cli"})
    assert r.status_code == 409
    assert r.json()["detail"]["code"] == "REMOTE_AI_NOT_ENABLED"
    assert box["runner"].calls == [] and box["providers"] == []  # gate trips before any provider
    assert api.proposals(sid) == []

    # it is the stored opt-in, not a per-request flag, that opens the gate
    r = api.post(f"/api/scans/{sid}/plan", {"provider": "claude_cli", "allow_remote_ai": True})
    assert r.status_code in (409, 422)
    assert box["runner"].calls == []

    enable_remote(api)
    res = api.plan(sid, {"provider": "claude_cli"})
    assert res["provider_used"] == "claude_cli"
    assert len(box["runner"].calls) == 1


# ------------------------------------------------------------------------------ argv and stdin


def test_model_effort_tools_flag_and_redacted_stdin(world):
    api, root, db, box, tmp_path = world
    initial = snapshot(root)
    enable_remote(api, send_excerpt=True)  # excerpts requested, but remote excerpts stay off
    sid = api.scan(root)
    res = api.plan(sid, {"provider": "claude_cli", "model": "claude-sonnet-5-5",
                         "effort": "high"})
    assert res["provider_used"] == "claude_cli" and res["fallback_count"] == 0

    calls = box["runner"].calls
    assert len(calls) == 1  # 6 selected files < batch size of 25
    argv = calls[0]["argv"]
    assert argv[0] == EXE and "-p" in argv
    assert "--model=claude-sonnet-5-5" in argv
    assert "--effort=high" in argv
    t = argv.index("--tools")
    assert argv[t + 1] == "" and argv[t + 2].startswith("--")
    assert "--no-session-persistence" in argv
    assert not any(n in a for a in argv for n in (*SELECTED, str(root), str(tmp_path)))

    # stdin: only selected files, only descriptor fields, no paths, no excerpts
    stdin = calls[0]["stdin"]
    payload = json.loads(stdin)
    assert set(payload) == {"taxonomy", "files"}
    names = [f["name"] for f in payload["files"]]
    assert sorted(names) == sorted(SELECTED)
    for f in payload["files"]:
        assert set(f) == {"id", "name", "ext", "size_bucket", "mime", "parent_folder"}
        assert "/" not in f["name"] and "\\" not in f["name"]
        assert "/" not in f["parent_folder"] and "\\" not in f["parent_folder"]
    assert {f["parent_folder"] for f in payload["files"]} <= {"", "Taxes"}
    assert {f["ext"] for f in payload["files"]} == {".pdf", ".html"}
    for banned in (*NOT_SELECTED_NAMES, "page_files", SECRET, str(root), str(tmp_path),
                   "excerpt", "C:\\", "Users"):
        assert banned not in stdin, banned
    # local ids are indexes, not database ids
    assert sorted(f["id"] for f in payload["files"]) == list(range(len(SELECTED)))

    # per-request overrides do not leak into the stored settings
    stored = api.get("/api/settings").json()
    assert stored["claude_model"] == "claude-haiku-5-5" and stored["claude_effort"] == "low"

    # proposals: only selected extensions, all still pending and guard-checked
    props = api.proposals(sid)
    assert {p["file_name"] for p in props} == SELECTED
    assert all(p["user_status"] == "pending" for p in props)
    assert all(p["guard_status"] in ("ok", "warn", "blocked") for p in props)
    assert all(p["source"] == "classifier:claude_cli" for p in props if p["action"] == "move")
    assert next(p for p in props if p["file_name"] == "page.html")["guard_status"] == "blocked"
    assert snapshot(root) == initial  # planning (even remote) is a dry run


def test_model_and_effort_validation_rejected_before_any_call(world):
    api, root, _, box, _ = world
    enable_remote(api)
    sid = api.scan(root)
    assert api.post(f"/api/scans/{sid}/plan",
                    {"provider": "claude_cli", "model": "--evil"}).status_code == 422
    assert api.post(f"/api/scans/{sid}/plan",
                    {"provider": "claude_cli", "effort": "ultra"}).status_code == 422
    assert box["runner"].calls == []


# ------------------------------------------------------------------------------ fallbacks


def test_timeout_falls_back_to_rules_and_flow_still_completes(world):
    api, root, db, box, _ = world
    initial = snapshot(root)
    box["runner"] = FakeRunner(lambda call: TimeoutError("fake timeout"))
    enable_remote(api)
    sid = api.scan(root)
    res = api.plan(sid, {"provider": "claude_cli", "model": "claude-sonnet-5-5",
                         "effort": "high"})
    assert res["fallback_count"] == len(SELECTED) > 0
    assert res["provider_used"] == "rules"
    assert any("timeout" in w for w in res["warnings"])

    props = api.proposals(sid)
    assert {p["file_name"] for p in props} == SELECTED
    assert all(p["is_fallback"] for p in props)
    assert all(p["user_status"] == "pending" for p in props)
    assert all("fallback:claude_cli:timeout" in p["source"] for p in props)
    assert next(p for p in props if p["file_name"] == "page.html")["guard_status"] == "blocked"
    pdfs = [p for p in props if p["file_name"].endswith(".pdf")]
    assert pdfs and all(p["action"] == "move" and p["guard_status"] != "blocked" for p in pdfs)

    # the rules fallback plan is executable and undoable end to end; non-selected untouched
    r = api.post("/api/proposals/bulk", {"filter": {"scan_id": sid}, "user_status": "approved"})
    assert r.json()["updated"] == len(pdfs)
    b = api.post("/api/batches", {"scan_id": sid})
    assert b.status_code == 202, b.text
    j = api.wait(b.json()["job_id"])["result"]
    assert j["executed"] == len(pdfs) and j["failed"] == 0
    after = snapshot(root)
    for rel in ("photo.jpg", "notes.docx", "IMG_1.CR2", "IMG_1.xmp", "page.html",
                os.path.join("page_files", "asset.png")):
        assert after[rel] == initial[rel]
    u = api.post(f"/api/batches/{j['batch_id']}/undo")
    assert api.wait(u.json()["job_id"])["result"]["errors"] == {}
    assert snapshot(root) == initial


def test_malformed_output_falls_back_for_that_batch_only(world):
    api, root, db, box, _ = world
    seq = iter(["not json at all", None, None, None, None, None])

    def responder(call):
        bad = next(seq)
        if bad is not None:
            return 0, bad, ""
        return 0, ok_envelope(ids_of(call)), ""

    box["runner"] = FakeRunner(responder)
    enable_remote(api, claude_batch_size=1)
    sid = api.scan(root)
    res = api.plan(sid, {"provider": "claude_cli"})
    assert len(box["runner"].calls) == len(SELECTED)  # one call per batch
    assert res["fallback_count"] == 1
    assert res["provider_used"] == "claude_cli"  # others succeeded
    props = api.proposals(sid)
    fb = [p for p in props if p["is_fallback"]]
    assert len(fb) == 1 and "fallback:claude_cli:bad_json" in fb[0]["source"]
    assert all(p["user_status"] == "pending" for p in props)
    assert any("bad_json" in w for w in res["warnings"])


def test_schema_violation_and_nonzero_exit_fall_back(world):
    api, root, db, box, _ = world
    box["runner"] = FakeRunner(lambda call: (1, "", "boom"))
    enable_remote(api)
    sid = api.scan(root)
    res = api.plan(sid, {"provider": "claude_cli"})
    assert res["fallback_count"] == len(SELECTED) and res["provider_used"] == "rules"
    assert all("exit_code" in p["source"] for p in api.proposals(sid))

    # envelope with extra fields violates the strict schema -> fallback, not a crash
    extra = (FIX / "envelope_extra_fields.json").read_text(encoding="utf-8")
    box["runner"] = FakeRunner(lambda call: (0, extra, ""))
    res = api.plan(sid, {"provider": "claude_cli"})
    assert res["fallback_count"] == len(SELECTED)
    assert all("schema" in p["source"] for p in api.proposals(sid))


def test_circuit_breaker_stops_calling_after_consecutive_failures(world):
    api, root, db, box, _ = world
    box["runner"] = FakeRunner(lambda call: TimeoutError("fake timeout"))
    enable_remote(api, claude_batch_size=1, claude_max_consecutive_failures=2)
    sid = api.scan(root)
    res = api.plan(sid, {"provider": "claude_cli"})
    assert len(box["runner"].calls) == 2  # the breaker opened; the rest never called
    assert res["fallback_count"] == len(SELECTED)
    assert res["provider_used"] == "rules"
    assert any("circuit" in w for w in res["warnings"])
    srcs = [p["source"] for p in api.proposals(sid)]
    assert sum("timeout" in s for s in srcs) == 2
    assert sum("circuit_open" in s for s in srcs) == len(SELECTED) - 2


def test_success_resets_breaker_between_failures(world):
    api, root, db, box, _ = world
    seq = iter([True, True, False, True, True, True])  # True = fail

    def responder(call):
        if next(seq):
            return 1, "", "x"
        return 0, ok_envelope(ids_of(call)), ""

    box["runner"] = FakeRunner(responder)
    enable_remote(api, claude_batch_size=1, claude_max_consecutive_failures=3)
    sid = api.scan(root)
    res = api.plan(sid, {"provider": "claude_cli"})
    assert len(box["runner"].calls) == len(SELECTED)  # breaker never opened
    assert res["fallback_count"] == 5


def test_replan_replaces_pending_proposals_and_db_stays_consistent(world):
    api, root, db, box, _ = world
    enable_remote(api)
    sid = api.scan(root)
    api.plan(sid, {"provider": "claude_cli"})
    first = {p["file_name"] for p in api.proposals(sid)}
    api.plan(sid, {"provider": "rules"})
    props = api.proposals(sid)
    assert {p["file_name"] for p in props} == first == SELECTED
    assert len(props) == len(SELECTED)
    conn = connect(db)
    n = conn.execute(
        "SELECT COUNT(*) c FROM proposals p JOIN files f ON f.id=p.file_id WHERE f.selected=0"
    ).fetchone()["c"]
    conn.close()
    assert n == 0
