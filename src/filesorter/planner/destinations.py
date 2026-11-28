"""Category -> relative destination, and unique-name resolution (read-only)."""

from __future__ import annotations

import os
from collections.abc import Iterable
from pathlib import Path
from typing import Any

from filesorter.fsutil.probe import FsProbe

_MAX_TRIES = 10_000


def rel_key(parts: Iterable[str]) -> str:
    """Case-insensitive comparison key of a relative path given as components."""
    return os.path.normcase(os.sep.join(parts))


def rel_str(parts: Iterable[str]) -> str:
    """Relative path string (native separators). Components are NOT normalised."""
    return os.sep.join(parts)


def category_dir_parts(settings: Any, category: str, ext: str) -> tuple[str, ...]:
    """``(sorted_dir, *pattern components)`` for a category and extension."""
    token = ext.lstrip(".") or "no_extension"
    pattern = settings.dest_pattern.format(category=category, ext=token)
    return (settings.sorted_dir, *[p for p in pattern.split("/") if p])


def with_counter(name: str, n: int) -> str:
    """``name (n).ext``; the extension (last suffix) is preserved."""
    stem, ext = os.path.splitext(name)
    return f"{stem} ({n}){ext}"


class DestinationAllocator:
    """Hands out destinations unique against the disk and everything already allocated."""

    def __init__(self, root: Path, probe: FsProbe, reserved: Iterable[str] = ()) -> None:
        self.root = root
        self.probe = probe
        self._taken: set[str] = {os.path.normcase(r) for r in reserved}

    def _free(self, parts: tuple[str, ...]) -> bool:
        if rel_key(parts) in self._taken:
            return False
        try:
            return not self.probe.exists(self.root.joinpath(*parts))
        except OSError:
            return False  # cannot tell: treat as taken

    def _claim(self, parts: tuple[str, ...]) -> None:
        self._taken.add(rel_key(parts))

    def allocate_file(
        self, dir_parts: tuple[str, ...], name: str, current_rel: str | None = None
    ) -> tuple[str, ...]:
        """A free ``dir_parts + (name,)``, adding `` (n)`` before the extension on collision.

        ``current_rel`` is the file's present location; it never counts as taken by itself.
        """
        for n in range(_MAX_TRIES):
            cand = (*dir_parts, name if n == 0 else with_counter(name, n))
            if current_rel is not None and rel_key(cand) == os.path.normcase(current_rel):
                self._claim(cand)
                return cand
            if self._free(cand):
                self._claim(cand)
                return cand
        raise RuntimeError("could not find a unique destination name")

    def allocate_group(
        self,
        dir_parts: tuple[str, ...],
        layouts: list[tuple[str, ...]],
        base_name: str,
    ) -> list[tuple[str, ...]]:
        """Destinations for a bundle's members, keeping their relative layout.

        Tries the flat category folder first, then a per-bundle subfolder
        (``base_name``, ``base_name (1)``, ...) so the members never get renamed apart.
        """
        for n in range(_MAX_TRIES):
            prefix = dir_parts if n == 0 else (*dir_parts, base_name if n == 1 else
                                                f"{base_name} ({n - 1})")
            cands = [(*prefix, *lay) for lay in layouts]
            keys = [rel_key(c) for c in cands]
            if len(set(keys)) != len(keys):
                continue
            if all(self._free(c) for c in cands):
                for c in cands:
                    self._claim(c)
                return cands
        raise RuntimeError("could not find a unique bundle destination")
