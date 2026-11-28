from __future__ import annotations

import dataclasses
from types import SimpleNamespace

import pytest

from filesorter.classifier.base import FileDescriptor
from filesorter.classifier.redaction import build_descriptor, size_bucket
from filesorter.classifier.registry import (
    classify_records,
    get_provider,
    register_provider,
    unregister_provider,
    validate_suggestions,
)
from filesorter.classifier.rules_provider import RulesProvider
from filesorter.errors import ConfigError, FileSorterError, ProviderUnavailable
from filesorter.models import Action, FileRecord, Suggestion

TAX = ["Documents", "PDFs", "Images", "Other"]


def rec(tmp_path, name="a.txt", content=b"hello world " * 200, selected=True, id=1, rel=None):
    p = tmp_path / "root" / "Sub" / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(content)
    return FileRecord(
        id=id, scan_id=1, rel_path=rel or f"Sub\\{name}", abs_path=str(p), name=name,
        ext=("." + name.rsplit(".", 1)[1]) if "." in name else "", size=len(content),
        mtime_ns=0, attributes=0, mime_guess="text/plain", bundle_id=None, protected=False,
        protect_reason=None, selected=selected,
    )


def cfg(**kw):
    base = dict(send_excerpt=False, excerpt_bytes=512, allow_remote_excerpt=False)
    base.update(kw)
    return SimpleNamespace(**base)


def test_descriptor_has_no_paths(tmp_path):
    r = rec(tmp_path)
    d = build_descriptor(r, cfg(), True)
    blob = repr(dataclasses.asdict(d))
    assert str(tmp_path) not in blob and "root" not in blob.lower()
    assert r.abs_path not in blob
    assert d.parent_folder == "Sub"
    assert d.excerpt is None


def test_excerpt_capped_and_sanitized(tmp_path):
    r = rec(tmp_path, content=b"ab\x00\x01cd" + b"x" * 5000)
    d = build_descriptor(r, cfg(send_excerpt=True, excerpt_bytes=100), True)
    assert d.excerpt is not None
    assert len(d.excerpt.encode()) <= 100
    assert "\x00" not in d.excerpt and "\x01" not in d.excerpt


def test_excerpt_not_for_binary(tmp_path):
    r = rec(tmp_path, name="a.jpg")
    r = dataclasses.replace(r, mime_guess="image/jpeg")
    assert build_descriptor(r, cfg(send_excerpt=True), True).excerpt is None


def test_remote_excerpt_gated(tmp_path):
    r = rec(tmp_path)
    assert build_descriptor(r, cfg(send_excerpt=True), False).excerpt is None
    d = build_descriptor(r, cfg(send_excerpt=True, allow_remote_excerpt=True), False)
    assert d.excerpt
    # remote opt-in alone does not enable excerpts when send_excerpt is off
    assert build_descriptor(r, cfg(allow_remote_excerpt=True), False).excerpt is None


def test_non_selected_raises(tmp_path):
    with pytest.raises(FileSorterError):
        build_descriptor(rec(tmp_path, selected=False), cfg(), True)


def test_size_bucket():
    assert size_bucket(0) == "empty"
    assert size_bucket(5) == "<10KB"
    assert size_bucket(2 * 1024**3) == ">=1GB"


def test_rules_provider_never_quarantines():
    ds = [FileDescriptor(0, "a.pdf", ".pdf", "<1MB", None, ""),
          FileDescriptor(1, "b.xyz", ".xyz", "<1MB", None, ""),
          FileDescriptor(2, "c.PNG", ".png", "<1MB", None, "")]
    out = RulesProvider().classify(ds, TAX)
    assert [s.category for s in out] == ["PDFs", "Other", "Images"]
    assert all(s.action is not Action.QUARANTINE for s in out)


def test_validation_rules():
    raw = [
        Suggestion(0, "Weird", Action.MOVE, 0.5, "r", "x"),
        Suggestion(1, "PDFs", Action.QUARANTINE, 0.5, "r", "x"),
        Suggestion(2, "PDFs", Action.QUARANTINE, 0.95, "r", "x"),
        Suggestion(3, "PDFs", Action.MOVE, 7.0, "r", "x"),
        Suggestion(4, "PDFs", Action.MOVE, -3.0, "r", "x"),
        Suggestion(5, "PDFs", "bogus", 0.5, "r", "x"),  # type: ignore[arg-type]
        Suggestion(99, "PDFs", Action.MOVE, 0.5, "r", "x"),
        Suggestion(0, "PDFs", Action.MOVE, 0.5, "r", "x"),  # duplicate id
    ]
    out = {s.file_id: s for s in validate_suggestions(raw, TAX, 0.9, {0, 1, 2, 3, 4, 5})}
    assert out[0].category == "Other"
    assert out[1].action is Action.KEEP
    assert out[2].action is Action.QUARANTINE
    assert out[3].confidence == 1.0
    assert out[4].confidence == 0.0
    assert out[5].action is Action.KEEP
    assert 99 not in out and len(out) == 6


class FakeRemote:
    name = "fake_remote"
    is_local = False

    def __init__(self):
        self.seen = []

    def classify(self, descriptors, taxonomy):
        self.seen = descriptors
        return [
            Suggestion(d.id, "PDFs", Action.MOVE, 0.9, "r", "classifier:fake")
            for d in descriptors
        ]


def test_remote_gate():
    register_provider("fake_remote", lambda c: FakeRemote())
    try:
        with pytest.raises(ConfigError, match="REMOTE_AI_NOT_ENABLED"):
            get_provider("fake_remote", None, allow_remote=False)
        assert get_provider("fake_remote", None, allow_remote=True).name == "fake_remote"
    finally:
        unregister_provider("fake_remote")


def test_claude_cli_gated_before_import():
    with pytest.raises(ConfigError, match="REMOTE_AI_NOT_ENABLED"):
        get_provider("claude_cli", None, allow_remote=False)


def test_unknown_and_missing_module():
    with pytest.raises(ProviderUnavailable):
        get_provider("nope")
    # ollama module may not exist yet (T11); either way it must not crash on import
    try:
        get_provider("ollama", cfg())
    except ProviderUnavailable:
        pass


def test_rules_default():
    assert get_provider("rules").is_local


def test_classify_records_maps_ids_and_no_excerpt_remote(tmp_path):
    recs = [rec(tmp_path, "a.txt", id=101), rec(tmp_path, "b.txt", id=202)]
    fake = FakeRemote()
    out = classify_records(fake, recs, cfg(send_excerpt=True), TAX)
    assert {s.file_id for s in out} == {101, 202}
    assert all(d.excerpt is None for d in fake.seen)
    with pytest.raises(FileSorterError):
        classify_records(RulesProvider(), [rec(tmp_path, selected=False)], cfg(), TAX)
