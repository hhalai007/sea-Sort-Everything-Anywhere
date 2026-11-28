"""Build minimal, redacted descriptors (section 3.7). Read-only."""

from __future__ import annotations

import re
from pathlib import PurePosixPath, PureWindowsPath

from filesorter.classifier.base import FileDescriptor, SettingsLike
from filesorter.errors import FileSorterError
from filesorter.models import FileRecord

TEXT_EXTS = frozenset(
    {".txt", ".md", ".csv", ".log", ".json", ".xml", ".html", ".htm", ".py", ".js", ".ts",
     ".css", ".ini", ".cfg", ".yaml", ".yml", ".toml", ".rtf", ".tex", ".sql", ".c", ".h",
     ".cpp", ".java", ".cs", ".go", ".rs"}
)
_CONTROL = re.compile(r"[\x00-\x08\x0b-\x1f\x7f-\x9f]")
_MAX_EXCERPT_BYTES = 4096

_BUCKETS = (
    (0, "empty"),
    (10 * 1024, "<10KB"),
    (1024 * 1024, "<1MB"),
    (100 * 1024 * 1024, "<100MB"),
    (1024**3, "<1GB"),
)


def size_bucket(size: int) -> str:
    if size <= 0:
        return "empty"
    for limit, label in _BUCKETS[1:]:
        if size < limit:
            return label
    return ">=1GB"


def parent_folder_name(rel_path: str) -> str:
    """Name of the immediate parent folder inside the root ('' for root-level files)."""
    parts = [p for p in re.split(r"[\\/]+", rel_path) if p]
    return parts[-2] if len(parts) >= 2 else ""


def is_text_like(ext: str, mime: str | None) -> bool:
    if mime and (mime.startswith("text/") or mime in ("application/json", "application/xml")):
        return True
    return ext.casefold() in TEXT_EXTS


def sanitize_text(text: str) -> str:
    return _CONTROL.sub("", text)


def _read_excerpt(abs_path: str, limit: int) -> str | None:
    try:
        with open(abs_path, "rb") as fh:
            raw = fh.read(limit)
    except OSError:
        return None
    text = sanitize_text(raw.decode("utf-8", errors="ignore"))
    # Re-encode to guarantee the cap in bytes after sanitising.
    text = text.encode("utf-8")[:limit].decode("utf-8", errors="ignore")
    return text or None


def build_descriptor(
    record: FileRecord, settings: SettingsLike, is_local: bool, local_id: int | None = None
) -> FileDescriptor:
    """Build the minimal descriptor for one file.

    Raises if the record is not ``selected``. Excerpts are off by default; for remote providers
    they are dropped unless ``allow_remote_excerpt`` is also set.
    """
    if not record.selected:
        raise FileSorterError("refusing to describe a non-selected file")
    excerpt = None
    want = bool(getattr(settings, "send_excerpt", False))
    if not is_local and not bool(getattr(settings, "allow_remote_excerpt", False)):
        want = False
    if want and is_text_like(record.ext, record.mime_guess):
        limit = max(0, min(int(getattr(settings, "excerpt_bytes", 512)), _MAX_EXCERPT_BYTES))
        if limit:
            excerpt = _read_excerpt(record.abs_path, limit)
    name = PureWindowsPath(record.name).name or PurePosixPath(record.name).name
    return FileDescriptor(
        id=record.id if local_id is None else local_id,
        name=sanitize_text(name),
        ext=record.ext,
        size_bucket=size_bucket(record.size),
        mime=record.mime_guess,
        parent_folder=sanitize_text(parent_folder_name(record.rel_path)),
        excerpt=excerpt,
    )
