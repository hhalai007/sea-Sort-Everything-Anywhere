"""Exact duplicate detection: group by size, then hash the candidates only."""

from __future__ import annotations

import os
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass

from filesorter.models import FileRecord


@dataclass(frozen=True)
class DuplicateSet:
    keeper: FileRecord
    duplicates: tuple[FileRecord, ...]
    sha256: str


def _keeper_key(f: FileRecord) -> tuple[int, int, str]:
    # Oldest first, then shortest path, then a stable tiebreak.
    return (f.mtime_ns, len(f.rel_path), os.path.normcase(f.rel_path))


def find_duplicate_sets(
    files: Iterable[FileRecord],
    hash_fn: Callable[[FileRecord], str | None],
) -> list[DuplicateSet]:
    """Find sets of byte-identical files among ``files``.

    Only files whose size is shared with another file are hashed. Empty files are ignored.
    ``hash_fn`` returns the SHA-256 hex digest, or None if the file cannot be read (skipped).
    """
    by_size: dict[int, list[FileRecord]] = defaultdict(list)
    for f in files:
        if f.size > 0:
            by_size[f.size].append(f)
    sets: list[DuplicateSet] = []
    for group in by_size.values():
        if len(group) < 2:
            continue
        by_hash: dict[str, list[FileRecord]] = defaultdict(list)
        for f in group:
            digest = hash_fn(f)
            if digest:
                by_hash[digest].append(f)
        for digest, same in by_hash.items():
            if len(same) < 2:
                continue
            ordered = sorted(same, key=_keeper_key)
            sets.append(DuplicateSet(ordered[0], tuple(ordered[1:]), digest))
    sets.sort(key=lambda s: s.keeper.id)
    return sets
