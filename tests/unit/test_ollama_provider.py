from __future__ import annotations

import json

import httpx
import pytest

from filesorter.classifier.base import FileDescriptor
from filesorter.classifier.ollama_provider import OllamaProvider, create_provider
from filesorter.classifier.registry import get_provider
from filesorter.config import Settings
from filesorter.errors import ConfigError
from filesorter.models import Action

TAX = ["Documents", "PDFs", "Other"]


def desc(i: int, name: str = "a.pdf", ext: str = ".pdf", excerpt: str | None = None):
    return FileDescriptor(i, name, ext, "small", "application/pdf", "Downloads", excerpt)


def make(handler, **kw) -> OllamaProvider:
    return OllamaProvider(transport=httpx.MockTransport(handler), **kw)


def reply(suggestions) -> httpx.Response:
    return httpx.Response(
        200, json={"message": {"content": json.dumps({"suggestions": suggestions})}}
    )


def test_happy_path_and_request_body_only_descriptor_fields():
    seen = []

    def handler(req: httpx.Request) -> httpx.Response:
        seen.append(req)
        return reply([{"id": 0, "category": "PDFs", "action": "move",
                       "confidence": 0.9, "rationale": "pdf"}])

    out = make(handler).classify([desc(0, excerpt="hello")], TAX)
    assert len(out) == 1 and out[0].category == "PDFs" and out[0].action is Action.MOVE
    assert out[0].source == "classifier:ollama"
    req = seen[0]
    assert req.url.path == "/api/chat"
    body = json.loads(req.content)
    assert body["format"] == "json" and body["stream"] is False
    user = json.loads(body["messages"][1]["content"])
    assert set(user) == {"allowed_categories", "files"}
    assert set(user["files"][0]) == {
        "id", "name", "ext", "size_bucket", "mime", "parent_folder", "excerpt"
    }


@pytest.mark.parametrize("url", ["http://example.com:11434", "http://192.168.1.5:11434",
                                 "ftp://127.0.0.1", "not a url"])
def test_non_loopback_url_raises(url):
    with pytest.raises(ConfigError):
        OllamaProvider(base_url=url)


@pytest.mark.parametrize("url", ["http://127.0.0.1:11434", "http://localhost:11434",
                                 "http://[::1]:11434"])
def test_loopback_urls_ok(url):
    assert OllamaProvider(base_url=url).is_local is True


def test_malformed_json_falls_back_to_rules():
    def handler(req):
        return httpx.Response(200, json={"message": {"content": "not json {"}})

    out = make(handler).classify([desc(0), desc(1, "n.txt", ".txt")], TAX)
    assert [s.source for s in out] == ["classifier:rules"] * 2
    assert out[0].category == "PDFs"


def test_non_json_http_body_and_http_error_fall_back():
    for resp in (httpx.Response(200, text="garbage"), httpx.Response(500)):
        out = make(lambda req, r=resp: r).classify([desc(0)], TAX)
        assert out[0].source == "classifier:rules"


def test_timeout_falls_back():
    def handler(req):
        raise httpx.ReadTimeout("slow", request=req)

    out = make(handler).classify([desc(0)], TAX)
    assert out[0].source == "classifier:rules"


def test_extra_fields_ignored_unknown_category_and_action_handled():
    def handler(req):
        return reply([
            {"id": 0, "category": "Weird", "action": "explode", "confidence": 7,
             "rationale": "x", "evil": "rm -rf", "path": "C:/x"},
        ])

    out = make(handler).classify([desc(0)], TAX)
    assert out[0].category == "Other" and out[0].action is Action.KEEP
    assert out[0].source == "classifier:ollama"
    assert not hasattr(out[0], "evil")


def test_unknown_duplicate_and_bad_ids_dropped_missing_filled_by_rules():
    def handler(req):
        return reply([
            {"id": 99, "category": "PDFs", "action": "move", "confidence": 1, "rationale": ""},
            {"id": "0", "category": "PDFs", "action": "move", "confidence": 1, "rationale": ""},
            {"id": 1, "category": "Documents", "action": "move", "confidence": 0.5,
             "rationale": ""},
            {"id": 1, "category": "PDFs", "action": "move", "confidence": 0.5, "rationale": ""},
            "junk",
        ])

    out = make(handler).classify([desc(0), desc(1, "n.txt", ".txt")], TAX)
    by_id = {s.file_id: s for s in out}
    assert by_id[0].source == "classifier:rules"
    assert by_id[1].source == "classifier:ollama" and by_id[1].category == "Documents"


def test_batching_and_per_batch_fallback():
    calls = []

    def handler(req):
        user = json.loads(json.loads(req.content)["messages"][1]["content"])
        ids = [f["id"] for f in user["files"]]
        calls.append(ids)
        if len(calls) == 2:
            return httpx.Response(500)
        return reply([{"id": i, "category": "PDFs", "action": "move", "confidence": 0.9,
                       "rationale": ""} for i in ids])

    out = make(handler, batch_size=2).classify([desc(i) for i in range(5)], TAX)
    assert calls == [[0, 1], [2, 3], [4]]
    assert [s.file_id for s in out] == [0, 1, 2, 3, 4]
    assert [s.source for s in out] == [
        "classifier:ollama", "classifier:ollama", "classifier:rules", "classifier:rules",
        "classifier:ollama",
    ]


def test_registry_factory_uses_settings():
    cfg = Settings()
    p = get_provider("ollama", cfg)
    assert isinstance(p, OllamaProvider) and p.is_local
    assert create_provider(cfg)._model == cfg.ollama_model
