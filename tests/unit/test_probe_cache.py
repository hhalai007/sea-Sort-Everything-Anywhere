"""CachingProbe: hits, per-run isolation, fail-closed, live checks stay live."""

from __future__ import annotations

import os
from pathlib import Path

import pytest

from filesorter.fsutil.probe import CachingProbe, RealFsProbe


class Counting(RealFsProbe):
    def __init__(self) -> None:
        self.calls: dict[str, int] = {}
        self.fail: set[str] = set()

    def _c(self, name: str) -> None:
        self.calls[name] = self.calls.get(name, 0) + 1
        if name in self.fail:
            raise PermissionError(name)

    def listdir(self, path):
        self._c("listdir")
        return super().listdir(path)

    def attributes(self, path):
        self._c("attributes")
        return super().attributes(path)

    def exists(self, path):
        self._c("exists")
        return super().exists(path)

    def is_locked(self, path):
        self._c("is_locked")
        return super().is_locked(path)

    def free_bytes(self, path):
        self._c("free_bytes")
        return super().free_bytes(path)

    def total_bytes(self, path):
        self._c("total_bytes")
        return super().total_bytes(path)

    def volume_id(self, path):
        self._c("volume_id")
        return super().volume_id(path)


@pytest.fixture
def tree(tmp_path) -> Path:
    r = tmp_path / "root"
    (r / "a").mkdir(parents=True)
    for i in range(5):
        (r / "a" / f"f{i}.txt").write_text("x")
    return r


def test_listdir_memoized_per_directory(tree):
    inner = Counting()
    c = CachingProbe(inner)
    for _ in range(10):
        c.listdir(tree / "a")
    assert inner.calls["listdir"] == 1
    c.listdir(tree)
    assert inner.calls["listdir"] == 2


def test_listdir_is_protection_equivalent(tree):
    from filesorter.scanner.protected import protected_reason

    (tree / "proj").mkdir()
    (tree / "proj" / "package.json").write_text("{}")
    (tree / "app").mkdir()
    (tree / "app" / "a.exe").write_text("x")
    (tree / "app" / "b.dll").write_text("x")
    c, real = CachingProbe(RealFsProbe()), RealFsProbe()
    for d in (tree, tree / "a", tree / "proj", tree / "app"):
        assert protected_reason(("x",), c.listdir(d)) == protected_reason(("x",), real.listdir(d))


def test_returned_listing_cannot_poison_cache(tree):
    (tree / "proj").mkdir()
    (tree / "proj" / "package.json").write_text("{}")
    c = CachingProbe(RealFsProbe())
    first = c.listdir(tree / "proj")
    first.clear()
    assert c.listdir(tree / "proj") == ["package.json"]


def test_attributes_total_volume_free_cached(tree):
    inner = Counting()
    c = CachingProbe(inner)
    for i in range(5):
        c.attributes(tree / "a" / "f0.txt")
        c.total_bytes(tree / "a" / f"new{i}.txt")
        c.volume_id(tree / "a" / f"new{i}.txt")
        c.free_bytes(tree / "a" / f"new{i}.txt")
    assert inner.calls == {"attributes": 1, "total_bytes": 1, "volume_id": 1, "free_bytes": 1}


def test_free_bytes_ttl_expires(tree):
    inner = Counting()
    now = [0.0]
    c = CachingProbe(inner, clock=lambda: now[0])
    c.free_bytes(tree / "a" / "n")
    now[0] = CachingProbe.FREE_BYTES_TTL + 0.1
    c.free_bytes(tree / "a" / "n")
    assert inner.calls["free_bytes"] == 2


def test_exists_and_locked_always_live(tree):
    inner = Counting()
    c = CachingProbe(inner)
    p = tree / "a" / "later.txt"
    assert c.exists(p) is False
    p.write_text("now here")
    assert c.exists(p) is True  # a destination created meanwhile is seen
    c.is_locked(p)
    c.is_locked(p)
    assert inner.calls["exists"] == 2
    assert inner.calls["is_locked"] == 2


def test_errors_are_not_cached_and_propagate(tree):
    inner = Counting()
    c = CachingProbe(inner)
    for name, call in (("listdir", c.listdir), ("attributes", c.attributes),
                       ("total_bytes", c.total_bytes), ("volume_id", c.volume_id),
                       ("free_bytes", c.free_bytes)):
        inner.fail.add(name)
        with pytest.raises(PermissionError):
            call(tree / "a")
        with pytest.raises(PermissionError):  # asked again: still raises, not a cached success
            call(tree / "a")
        inner.fail.discard(name)
        call(tree / "a")  # recovers once the real probe succeeds
    assert inner.calls["listdir"] == 3


def test_missing_directory_is_not_cached(tree):
    c = CachingProbe(RealFsProbe())
    with pytest.raises(FileNotFoundError):
        c.listdir(tree / "later")
    (tree / "later").mkdir()
    assert c.listdir(tree / "later") == []


def test_instances_are_isolated(tree):
    inner = Counting()
    c1, c2 = CachingProbe(inner), CachingProbe(inner)
    c1.listdir(tree / "a")
    c2.listdir(tree / "a")
    assert inner.calls["listdir"] == 2
    (tree / "a" / "pyvenv.cfg").write_text("")
    assert CachingProbe(inner).listdir(tree / "a")  # fresh run sees the new content
    assert c1.listdir(tree / "a") == []  # the old run keeps its snapshot


def test_reparse_and_within_match_real_probe(tree, tmp_path):
    real, c = RealFsProbe(), CachingProbe(RealFsProbe())
    outside = tmp_path / "out.txt"
    outside.write_text("x")
    cases = [
        (tree / "a" / "f0.txt", tree), (tree / "a" / "missing" / "x.txt", tree),
        (tree / "a", tree), (tree, tree), (outside, tree),
        (tree / ".." / "out.txt", tree), (Path(os.path.join(tree, "A", "F0.TXT")), tree),
    ]
    for child, root in cases:
        assert c.is_within(child, root) == real.is_within(child, root), child
        assert c.has_reparse_ancestor(child, root) == real.has_reparse_ancestor(child, root), child


# ---- plan 06: protection-equivalence for the narrowed application-folder predicate ---------

_DL_DOCS = [f"d{i}.{e}" for i in range(60) for e in ("pdf", "xlsx", "jpeg", "docx")]
_LAYOUTS = {
    "downloads": [*_DL_DOCS, *(f"t{i}_setup.exe" for i in range(40)), "gcapi.dll", "desktop.ini"],
    "electron": ["App.exe", "ffmpeg.dll", "resources.pak", "icudtl.dat", "locales", "resources"],
    "dotnet": ["Tool.exe", "Tool.dll", "Tool.deps.json", "Tool.runtimeconfig.json"],
    "inno": ["app.exe", "x.dll", "unins000.exe", "unins000.dat"],
    "qt": ["viewer.exe", "Qt5Core.dll", "Qt5Gui.dll", "qt.conf", "platforms"],
    "unity": ["Game.exe", "UnityPlayer.dll", "Game_Data"],
    "small": ["a.exe", "b.dll", "c.pdf"],
    "majority": [*(f"p{i}.exe" for i in range(3)), *(f"l{i}.dll" for i in range(9)),
                 "a.dat", "b.dat", *(f"n{i}.txt" for i in range(4))],
    "boundary_f12": ["a.exe", "b.exe", "c.exe", "x.dll", "y.dll", "z.dll",
                     *(f"o{i}.pdf" for i in range(6))],  # E=3,S=3,F=12 -> protected
    "boundary_f13": ["a.exe", "b.exe", "c.exe", "x.dll", "y.dll", "z.dll",
                     *(f"o{i}.pdf" for i in range(7))],  # F=13 -> not protected
}


@pytest.mark.parametrize("name", sorted(_LAYOUTS))
@pytest.mark.parametrize("order", ["as_is", "reversed", "sorted"])
def test_listdir_equivalence_for_app_layouts(tmp_path, name, order):
    from filesorter.scanner.protected import protected_reason

    d = tmp_path / name
    d.mkdir()
    names = list(_LAYOUTS[name])
    for n in names:
        if n in ("locales", "resources", "platforms", "Game_Data"):
            (d / n).mkdir()
        else:
            (d / n).write_text("x")

    class Ordered(RealFsProbe):
        def listdir(self, path):
            got = super().listdir(path)
            if order == "reversed":
                return got[::-1]
            return sorted(got) if order == "sorted" else got

    real, cached = Ordered(), CachingProbe(Ordered())
    for parts in ((), ("x",), ("x", "y")):
        assert protected_reason(parts, cached.listdir(d)) == protected_reason(
            parts, real.listdir(d)
        )
    want = protected_reason((), real.listdir(d))
    expect_protected = name not in ("downloads", "boundary_f13")
    assert bool(want) is expect_protected, (name, want)


def test_listdir_caches_new_predicate_once_per_directory(tmp_path):
    d = tmp_path / "dl"
    d.mkdir()
    for n in _LAYOUTS["downloads"]:
        (d / n).write_text("x")
    inner = Counting()
    c = CachingProbe(inner)
    for _ in range(25):
        assert c.listdir(d) == []  # not an app folder: reduced listing
    assert inner.calls["listdir"] == 1
