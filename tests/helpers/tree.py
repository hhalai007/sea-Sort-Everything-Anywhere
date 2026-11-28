"""Helper to build temporary file trees for tests."""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any


def build_tree(root: Path, spec: dict[str, Any]) -> dict[str, Path]:
    """Create files/dirs under ``root`` from ``spec``.

    Keys are relative paths (forward slashes ok). Values:
      - ``bytes`` / ``str``: file content
      - ``None`` or a dict without ``"content"``: directory (dict is a nested spec)
      - dict with key ``"content"``: file with optional ``mtime`` (epoch seconds) and
        ``attrs`` (Windows attribute bitmask)
    Returns mapping rel path -> absolute Path. Refuses to write outside ``root``.
    """
    root = Path(root).resolve()
    out: dict[str, Path] = {}
    _build(root, root, spec, "", out)
    return out


def _build(root: Path, base: Path, spec: dict[str, Any], prefix: str, out: dict[str, Path]) -> None:
    for rel, val in spec.items():
        p = (base / rel).resolve()
        if p != root and root not in p.parents:
            raise ValueError(f"path escapes root: {rel}")
        key = f"{prefix}{rel}".replace("\\", "/")
        if val is None or (isinstance(val, dict) and "content" not in val):
            p.mkdir(parents=True, exist_ok=True)
            out[key] = p
            if val:
                _build(root, p, val, key + "/", out)
            continue
        attrs = None
        mtime = None
        content: bytes | str = val
        if isinstance(val, dict):
            content = val["content"]
            attrs = val.get("attrs")
            mtime = val.get("mtime")
        p.parent.mkdir(parents=True, exist_ok=True)
        if isinstance(content, str):
            content = content.encode("utf-8")
        p.write_bytes(content)
        if mtime is not None:
            os.utime(p, (mtime, mtime))
        if attrs:
            from tests.helpers.winfs import set_attributes

            set_attributes(p, attrs)
        out[key] = p
