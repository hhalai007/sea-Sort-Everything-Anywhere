"""Classifier contracts: minimal file descriptor and the provider protocol."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Protocol, runtime_checkable

from filesorter.models import Suggestion


@dataclass(frozen=True)
class FileDescriptor:
    """The only file information a classifier may see. No paths, no root."""

    id: int  # batch-local id, NOT the database id
    name: str
    ext: str
    size_bucket: str
    mime: str | None
    parent_folder: str
    excerpt: str | None = None


@runtime_checkable
class Classifier(Protocol):
    name: str
    is_local: bool

    def classify(
        self, descriptors: list[FileDescriptor], taxonomy: list[str]
    ) -> list[Suggestion]:
        """Return suggestions. ``Suggestion.file_id`` holds the descriptor's batch-local id."""
        ...


class SettingsLike(Protocol):
    """Subset of settings used by this package (no dependency on config.py)."""

    send_excerpt: bool
    excerpt_bytes: int
    allow_remote_excerpt: bool
