"""Streaming SHA-256."""

from __future__ import annotations

import hashlib
import os
import threading
from pathlib import Path

CHUNK = 1024 * 1024


class Cancelled(Exception):
    """Raised when a hash computation is cancelled."""


def long_path(path: str | os.PathLike[str]) -> str:
    """Return an absolute path with the Windows long-path prefix (no-op elsewhere)."""
    p = os.path.abspath(os.fspath(path))
    if os.name == "nt" and not p.startswith("\\\\?\\"):
        if p.startswith("\\\\"):
            return "\\\\?\\UNC\\" + p[2:]
        return "\\\\?\\" + p
    return p


def sha256_file(
    path: str | os.PathLike[str],
    chunk: int = CHUNK,
    cancel: threading.Event | None = None,
) -> str:
    """Return the hex SHA-256 of a file, reading in chunks. Honours a cancel event."""
    h = hashlib.sha256()
    with open(long_path(Path(path)), "rb") as f:
        while True:
            if cancel is not None and cancel.is_set():
                raise Cancelled("hash cancelled")
            data = f.read(chunk)
            if not data:
                break
            h.update(data)
    return h.hexdigest()
