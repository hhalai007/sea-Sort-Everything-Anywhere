"""Opt-in live smoke test. Skipped unless FILESORTER_LIVE_CLAUDE=1. Makes a real model call.

Only synthetic descriptors are sent (no real files). Run only with the user's permission.
"""

import os

import pytest

from filesorter.classifier.base import FileDescriptor
from filesorter.classifier.claude_cli_provider import create_provider

pytestmark = [
    pytest.mark.claude_live,
    pytest.mark.skipif(
        os.environ.get("FILESORTER_LIVE_CLAUDE") != "1",
        reason="set FILESORTER_LIVE_CLAUDE=1 to run the live Claude CLI test",
    ),
]


def test_live_two_synthetic_descriptors():
    provider = create_provider(None)
    descs = [
        FileDescriptor(0, "report.pdf", ".pdf", "100KB-1MB", "application/pdf", "Docs"),
        FileDescriptor(1, "holiday.jpg", ".jpg", "1MB-10MB", "image/jpeg", "Photos"),
    ]
    out = provider.classify(descs, ["Documents", "PDFs", "Images", "Other"])
    assert {s.file_id for s in out} == {0, 1}
    assert all("fallback" not in s.source for s in out), provider.last_run_report
