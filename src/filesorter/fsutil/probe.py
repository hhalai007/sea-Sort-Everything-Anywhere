"""FsProbe protocol: every filesystem query the guard needs, so tests can inject a fake."""
from __future__ import annotations

import os
import time
from collections.abc import Callable
from pathlib import Path
from typing import Protocol, runtime_checkable

from filesorter.fsutil import winpaths as wp


@runtime_checkable
class FsProbe(Protocol):
    def exists(self, path: Path) -> bool: ...
    def stat(self, path: Path) -> os.stat_result: ...
    def attributes(self, path: Path) -> int: ...
    def is_locked(self, path: Path) -> bool: ...
    def office_owner_file_exists(self, path: Path) -> bool: ...
    def free_bytes(self, path: Path) -> int: ...
    def total_bytes(self, path: Path) -> int: ...
    def volume_id(self, path: Path) -> int: ...
    def has_reparse_ancestor(self, path: Path, root: Path) -> bool: ...
    def is_within(self, child: Path, root: Path) -> bool: ...
    def long_paths_enabled(self) -> bool: ...
    def listdir(self, path: Path) -> list[str]: ...


class RealFsProbe:
    """Probe backed by the real filesystem (read-only)."""

    def exists(self, path: Path) -> bool:
        return os.path.lexists(wp.to_long(path))

    def stat(self, path: Path) -> os.stat_result:
        return os.stat(wp.to_long(path))

    def attributes(self, path: Path) -> int:
        return wp.attributes(path)

    def is_locked(self, path: Path) -> bool:
        return wp.is_locked(path)

    def office_owner_file_exists(self, path: Path) -> bool:
        return wp.office_owner_file_exists(path)

    def free_bytes(self, path: Path) -> int:
        return wp.free_bytes(path)

    def total_bytes(self, path: Path) -> int:
        return wp.total_bytes(path)

    def volume_id(self, path: Path) -> int:
        return wp.volume_id(path)

    def has_reparse_ancestor(self, path: Path, root: Path) -> bool:
        return wp.has_reparse_ancestor(path, root)

    def is_within(self, child: Path, root: Path) -> bool:
        return wp.is_within(child, root)

    def long_paths_enabled(self) -> bool:
        return wp.long_paths_enabled()

    def listdir(self, path: Path) -> list[str]:
        return os.listdir(wp.to_long(path))


class CachingProbe:
    """Per-plan-run memoizing wrapper around another probe (guard PREVIEW only).

    Create one per ``build_proposals`` call and drop it afterwards; never share it between
    requests or use it at execution time (the mover must re-check with a real probe).

    * Only successful answers are cached. An exception from the wrapped probe propagates and
      is not remembered, so every rule keeps failing closed.
    * ``exists``, ``is_locked`` and ``office_owner_file_exists`` always go to the wrapped probe
      (the destination allocator relies on live existence checks; lock state is live).
    * ``listdir`` returns a *protection-equivalent* listing: the real listing when the
      directory is protected on its own (venv, project root, application folder as decided by
      ``scanner.appfolder.app_folder_reason``), otherwise an
      empty list. The only consumer is ``scanner.protected.protected_reason``, whose result
      for a directory that is not protected on its own does not depend on its entries, so the
      verdict is identical while the per-file cost no longer scales with directory size.
      ``tests/e2e/test_plan_equivalence.py`` pins that equivalence for every guard rule.
    """

    FREE_BYTES_TTL = 2.0  # seconds; free space is the only value that can drift during a run

    def __init__(self, inner: FsProbe, clock: Callable[[], float] = time.monotonic) -> None:
        self._inner = inner
        self._clock = clock
        self._listings: dict[str, list[str]] = {}
        self._attrs: dict[str, int] = {}
        self._stats: dict[str, os.stat_result] = {}
        self._volumes: dict[str, int] = {}
        self._totals: dict[str, int] = {}
        self._free: dict[str, tuple[float, int]] = {}
        self._reparse: dict[tuple[str, str], bool] = {}
        self._within: dict[tuple[str, str], bool] = {}
        self._norms: dict[str, str] = {}
        self._long: bool | None = None
        self.hits = 0
        self.misses = 0

    # -- helpers ---------------------------------------------------------------------------
    @staticmethod
    def _key(path: Path | str) -> str:
        return os.path.normcase(os.path.abspath(wp._strip_long(os.fspath(path))))

    @staticmethod
    def _dir_key(path: Path | str) -> str:
        return os.path.dirname(CachingProbe._key(path))

    # -- uncached (live) -------------------------------------------------------------------
    def exists(self, path: Path) -> bool:
        return self._inner.exists(path)

    def is_locked(self, path: Path) -> bool:
        return self._inner.is_locked(path)

    def office_owner_file_exists(self, path: Path) -> bool:
        return self._inner.office_owner_file_exists(path)

    # -- cached ----------------------------------------------------------------------------
    def stat(self, path: Path) -> os.stat_result:
        k = self._key(path)
        if k in self._stats:
            self.hits += 1
            return self._stats[k]
        self.misses += 1
        st = self._inner.stat(path)
        self._stats[k] = st
        return st

    def attributes(self, path: Path) -> int:
        k = self._key(path)
        if k in self._attrs:
            self.hits += 1
            return self._attrs[k]
        self.misses += 1
        a = self._inner.attributes(path)
        self._attrs[k] = a
        return a

    def free_bytes(self, path: Path) -> int:
        k = self._dir_key(path)
        now = self._clock()
        hit = self._free.get(k)
        if hit is not None and now - hit[0] < self.FREE_BYTES_TTL:
            self.hits += 1
            return hit[1]
        self.misses += 1
        v = self._inner.free_bytes(path)
        self._free[k] = (now, v)
        return v

    def total_bytes(self, path: Path) -> int:
        k = self._dir_key(path)
        if k in self._totals:
            self.hits += 1
            return self._totals[k]
        self.misses += 1
        v = self._inner.total_bytes(path)
        self._totals[k] = v
        return v

    def volume_id(self, path: Path) -> int:
        k = self._dir_key(path)
        if k in self._volumes:
            self.hits += 1
            return self._volumes[k]
        self.misses += 1
        v = self._inner.volume_id(path)
        self._volumes[k] = v
        return v

    def long_paths_enabled(self) -> bool:
        if self._long is None:
            self._long = self._inner.long_paths_enabled()
        return self._long

    def _norm_dir(self, key: str) -> str:
        """``wp.norm`` of an (already abspath-ed) directory key, memoized."""
        v = self._norms.get(key)
        if v is None:
            v = wp.norm(key)
            self._norms[key] = v
        return v

    def _fast_within(self, child: Path, root: Path) -> bool | None:
        """``wp.is_within`` using memoized realpaths of directories; None = ask the inner probe.

        ``realpath(child)`` equals ``realpath(parent) / name`` unless the final component is
        itself a link/junction, in which case (or on any doubt) the wrapped probe decides.
        """
        if type(self._inner).is_within is not RealFsProbe.is_within:
            return None
        if wp._has_dotdot(child) or wp._has_dotdot(root):
            return None
        ck = self._key(child)
        parent = os.path.dirname(ck)
        if not parent or parent == ck:
            return None
        try:
            if wp.is_reparse(self.attributes(child)):
                return None
        except FileNotFoundError:
            pass  # a destination that does not exist yet: realpath keeps the tail as is
        except OSError:
            return None
        c = os.path.normcase(os.path.join(self._norm_dir(parent), os.path.basename(ck)))
        r = self._norm_dir(self._key(root))
        try:
            return os.path.commonpath([c, r]) == r
        except ValueError:
            return False

    def is_within(self, child: Path, root: Path) -> bool:
        k = (self._key(child), self._key(root))
        if k in self._within:
            self.hits += 1
            return self._within[k]
        self.misses += 1
        v = self._fast_within(child, root)
        if v is None:
            v = self._inner.is_within(child, root)
        self._within[k] = v
        return v

    def has_reparse_ancestor(self, path: Path, root: Path) -> bool:
        """Same answer as the wrapped probe; the directory chain is evaluated once per dir."""
        p = self._key(path)
        r = self._key(root)
        parent = os.path.dirname(p)
        prefix = r.rstrip("\\/") + os.sep
        if not p.startswith(prefix) or not parent.startswith(r):
            return self._inner.has_reparse_ancestor(path, root)  # root itself / outside root
        if parent != r:
            pk = (parent, r)
            if pk not in self._reparse:
                self.misses += 1
                self._reparse[pk] = self._inner.has_reparse_ancestor(Path(parent), Path(r))
            else:
                self.hits += 1
            if self._reparse[pk]:
                return True
        # The chain above the final component is clean (or ends at a missing directory).
        try:
            return wp.is_reparse(self.attributes(path))
        except FileNotFoundError:
            return False
        except OSError:
            return True

    def listdir(self, path: Path) -> list[str]:
        k = self._key(path)
        if k in self._listings:
            self.hits += 1
            return list(self._listings[k])
        self.misses += 1
        names = self._inner.listdir(path)  # may raise: never cached
        from filesorter.scanner.protected import protected_reason

        reduced = list(names) if protected_reason((), names) else []
        self._listings[k] = reduced
        return list(reduced)
