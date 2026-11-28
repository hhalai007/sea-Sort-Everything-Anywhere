"""Read-only extension census (plan section 3.10, pre-scan).

Uses ``scanner.walk()`` as the only walker, so the reparse-point, protected-directory,
sorted/quarantine and hidden/exclude rules are identical to a real scan. Writes nothing to
disk or the database and never reads file contents.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field

from filesorter import agefilter
from filesorter.scanner.scanner import EntryKind, WalkOptions, walk

_PROGRESS_EVERY = 200
PROTECTED_LIST_CAP = 50


@dataclass(frozen=True)
class PrescanResult:
    extensions: list[tuple[str, int, int]] = field(default_factory=list)  # (ext, count, bytes)
    total_files: int = 0
    protected_skipped: int = 0
    truncated: bool = False
    cancelled: bool = False
    age_reference_ns: int = 0
    # (ext, 7 modified-bucket counts, 7 created-bucket counts); buckets = agefilter.BUCKETS
    age_by_ext: list[tuple[str, tuple[int, ...], tuple[int, ...]]] = field(default_factory=list)
    created_supported: bool = False
    # (rel_path, reason) of PROTECTED walk entries, sorted by rel_path, capped at
    # PROTECTED_LIST_CAP; protected_total is the uncapped count (== protected_skipped).
    protected_items: list[tuple[str, str]] = field(default_factory=list)
    protected_total: int = 0
    root_protected_reason: str | None = None  # set when the root itself ("." ) is protected

    @property
    def root_protected(self) -> bool:
        return self.root_protected_reason is not None


def prescan(
    root: str | os.PathLike[str],
    options: WalkOptions | None = None,
    max_files: int = 200_000,
    progress_cb: Callable[[int], None] | None = None,
    cancel_event: threading.Event | None = None,
    now_ns: int | None = None,
) -> PrescanResult:
    """Count files per normalised extension below ``root``.

    ``extensions`` is sorted by count descending (ties: bytes descending, then ext). Extensionless
    files are counted under ``""``. Stops once ``max_files`` files were counted and another file
    exists (``truncated=True``). ``progress_cb`` receives the number of files counted so far.

    ``age_by_ext`` buckets each extension's files by modified and created age relative to
    ``now_ns`` (default: the current time; this is a display-only estimate, a real scan stores
    its own fixed reference). Created counts are all "unknown" when unsupported.
    """
    counts: dict[str, int] = {}
    sizes: dict[str, int] = {}
    total = 0
    protected = 0
    truncated = False
    reference = time.time_ns() if now_ns is None else now_ns
    edges = agefilter.preset_edges(reference)
    supported = agefilter.created_time_supported()
    nb = len(agefilter.BUCKETS)
    mod_b: dict[str, list[int]] = {}
    cre_b: dict[str, list[int]] = {}
    prot_items: list[tuple[str, str]] = []
    root_reason: str | None = None

    for e in walk(root, options, cancel_event):
        if e.kind is EntryKind.FILE:
            if total >= max_files:
                truncated = True
                break
            counts[e.ext] = counts.get(e.ext, 0) + 1
            sizes[e.ext] = sizes.get(e.ext, 0) + e.size
            mb = mod_b.setdefault(e.ext, [0] * nb)
            cb = cre_b.setdefault(e.ext, [0] * nb)
            mb[agefilter.bucket_index(e.mtime_ns, reference, edges)] += 1
            cb[agefilter.bucket_index(e.btime_ns if supported else None, reference, edges)] += 1
            total += 1
            if progress_cb is not None and total % _PROGRESS_EVERY == 0:
                progress_cb(total)
        elif e.kind is EntryKind.PROTECTED:
            protected += 1
            reason = e.protect_reason or "protected"
            prot_items.append((e.rel_path, reason))
            if e.rel_path == ".":
                root_reason = reason

    prot_items.sort()
    cancelled = cancel_event is not None and cancel_event.is_set()
    if progress_cb is not None:
        progress_cb(total)
    exts = sorted(
        ((x, counts[x], sizes[x]) for x in counts), key=lambda t: (-t[1], -t[2], t[0])
    )
    return PrescanResult(
        extensions=exts, total_files=total, protected_skipped=protected,
        truncated=truncated, cancelled=cancelled, age_reference_ns=reference,
        age_by_ext=[(x, tuple(mod_b[x]), tuple(cre_b[x])) for x, _c, _b in exts],
        created_supported=supported,
        protected_items=prot_items[:PROTECTED_LIST_CAP], protected_total=protected,
        root_protected_reason=root_reason,
    )


__all__ = ["PROTECTED_LIST_CAP", "PrescanResult", "prescan"]
