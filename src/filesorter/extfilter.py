"""Extension normalisation and allow-list helpers (pure, no I/O)."""

from __future__ import annotations

import os
import unicodedata
from collections.abc import Iterable

MAX_EXT_LEN = 32
MAX_ALLOW_ENTRIES = 200
NONE_TOKEN = "(none)"


def _fold(s: str) -> str:
    return unicodedata.normalize("NFC", s).casefold()


def ext_of(name: str) -> str:
    """Last suffix of ``name``, NFC + casefolded, with leading dot. ``""`` if none.

    ``a.tar.gz`` -> ``.gz``; dotfiles and extensionless names -> ``""``.
    """
    ext = os.path.splitext(name)[1]
    if ext in ("", "."):
        return ""
    return _fold(ext)


def normalize_ext(s: str) -> str:
    """Normalise a user-supplied extension token. Raises ValueError if invalid."""
    if not isinstance(s, str):
        raise ValueError("extension must be a string")
    t = _fold(s.strip())
    if t in ("", NONE_TOKEN):
        return ""
    if len(t) > MAX_EXT_LEN:
        raise ValueError("extension too long")
    for ch in t:
        if ch in "*?/\\":
            raise ValueError(f"invalid character {ch!r} in extension")
        if ch.isspace() or unicodedata.category(ch).startswith("C"):
            raise ValueError("whitespace or control character in extension")
    body = t[1:] if t.startswith(".") else t
    if body == "" or "." in body:
        raise ValueError(f"invalid extension: {s!r}")
    out = "." + body
    if len(out) > MAX_EXT_LEN:
        raise ValueError("extension too long")
    return out


def parse_allow_list(items: Iterable[str]) -> frozenset[str]:
    """Normalise and de-duplicate an allow-list (max 200 entries after de-duplication)."""
    result = frozenset(normalize_ext(i) for i in items)
    if len(result) > MAX_ALLOW_ENTRIES:
        raise ValueError(f"too many extensions (max {MAX_ALLOW_ENTRIES})")
    return result
