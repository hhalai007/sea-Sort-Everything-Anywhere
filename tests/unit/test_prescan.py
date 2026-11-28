from __future__ import annotations

import hashlib
import os
import threading
from pathlib import Path

import pytest
from tests.helpers.tree import build_tree
from tests.helpers.winfs import make_junction

from filesorter import agefilter
from filesorter.scanner.prescan import PROTECTED_LIST_CAP, prescan
from filesorter.scanner.scanner import WalkOptions


@pytest.fixture
def root(tmp_path) -> Path:
    r = tmp_path / "root"
    r.mkdir()
    return r


def snapshot(base: Path) -> dict[str, str]:
    snap: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(base):
        for d in dirnames:
            snap[str(Path(dirpath, d))] = "<dir>"
        for f in filenames:
            p = Path(dirpath, f)
            snap[str(p)] = hashlib.sha256(p.read_bytes()).hexdigest() + str(p.stat().st_mtime_ns)
    return snap


def as_dict(res):
    return {e: (c, b) for e, c, b in res.extensions}


def test_counts_sizes_and_case_merge(root):
    build_tree(
        root,
        {
            "a.JPG": "12", "b.jpg": "345", "sub/c.Jpg": "6",
            "d.pdf": "1234", "README": "xx", "sub/.hidden": "y",
        },
    )
    res = prescan(root)
    assert as_dict(res) == {".jpg": (3, 6), ".pdf": (1, 4), "": (2, 3)}
    assert res.total_files == 6
    assert not res.truncated and res.protected_skipped == 0
    counts = [c for _e, c, _b in res.extensions]
    assert counts == sorted(counts, reverse=True)
    assert res.extensions[0][0] == ".jpg"


def test_junction_target_not_counted(root, tmp_path):
    outside = tmp_path / "outside"
    build_tree(outside, {"secret.pdf": "x", "deep/more.pdf": "y"})
    build_tree(root, {"keep.txt": "k"})
    make_junction(root / "link", outside)
    res = prescan(root)
    assert as_dict(res) == {".txt": (1, 1)}
    assert res.protected_skipped == 1


def test_protected_subtrees_not_counted(root):
    build_tree(
        root,
        {
            "ok.pdf": "1",
            "proj/pyproject.toml": "x",
            "proj/src/inner.pdf": "2",
            "node_modules/pkg/index.js": "j",
            "repo/.git/config": "c",
        },
    )
    res = prescan(root)
    assert as_dict(res) == {".pdf": (1, 1)}
    assert res.total_files == 1
    assert res.protected_skipped == 3


def test_sorted_and_quarantine_excluded(root):
    build_tree(root, {"_Sorted/a.pdf": "1", "_FileSorter_Quarantine/1/b.pdf": "2", "c.pdf": "3"})
    assert prescan(root).total_files == 1


def test_options_passed_through(root):
    build_tree(root, {"a.pdf": "1", "sub/b.pdf": "2"})
    res = prescan(root, WalkOptions(max_depth=0))
    assert res.total_files == 1


def test_truncated_at_max_files(root):
    build_tree(root, {f"d{i % 5}/f{i}.txt": "x" for i in range(50)})
    res = prescan(root, max_files=10)
    assert res.truncated and res.total_files == 10
    assert as_dict(res)[".txt"][0] == 10


def test_exactly_max_files_not_truncated(root):
    build_tree(root, {f"f{i}.txt": "x" for i in range(10)})
    res = prescan(root, max_files=10)
    assert not res.truncated and res.total_files == 10


def test_cancel(root):
    build_tree(root, {f"d{i}/f.txt": "x" for i in range(30)})
    ev = threading.Event()
    ev.set()
    res = prescan(root, cancel_event=ev)
    assert res.cancelled and res.total_files == 0

    ev2 = threading.Event()
    seen = []

    def cb(n):
        seen.append(n)
        ev2.set()

    build_tree(root, {f"big/f{i}.txt": "x" for i in range(450)})
    res2 = prescan(root, progress_cb=cb, cancel_event=ev2)
    assert res2.cancelled
    assert seen and res2.total_files < 480


def test_progress_callback_final_call(root):
    build_tree(root, {"a.txt": "1", "b.txt": "2"})
    seen: list[int] = []
    prescan(root, progress_cb=seen.append)
    assert seen[-1] == 2


def test_read_only_and_no_db_created(root, tmp_path, monkeypatch):
    build_tree(root, {"a.pdf": "1", "X.html": "h", "X_files/a.css": "c", "proj/package.json": "{}"})
    cwd = tmp_path / "cwd"
    cwd.mkdir()
    monkeypatch.chdir(cwd)
    before = snapshot(root)
    prescan(root)
    assert snapshot(root) == before
    assert list(cwd.iterdir()) == []
    assert not list(tmp_path.rglob("*.db"))


# --------------------------------------------------------------------------- age buckets

_DAY = 86_400 * 10**9
_REF = 1_800_000_000 * 10**9


def _age(root, rel, days):
    ns = _REF - int(days * _DAY)
    os.utime(root / rel, ns=(ns, ns))


def test_age_buckets_per_ext_modified(root):
    build_tree(root, {"a.pdf": "1", "b.pdf": "2", "c.pdf": "3", "d.pdf": "4", "e.pdf": "5",
                      "f.pdf": "6", "g.pdf": "7", "x.jpg": "8"})
    _age(root, "a.pdf", 1)       # lt_30d
    _age(root, "b.pdf", 60)      # d30_90d
    _age(root, "c.pdf", 120)     # d90d_6m
    _age(root, "d.pdf", 300)     # m6_1y
    _age(root, "e.pdf", 500)     # y1_2y
    _age(root, "f.pdf", 1000)    # gt_2y
    _age(root, "g.pdf", -5)      # future -> unknown
    _age(root, "x.jpg", 30)      # exactly at the 30d edge -> younger bucket
    res = prescan(root, now_ns=_REF)
    assert res.age_reference_ns == _REF
    by = {e: (m, c) for e, m, c in res.age_by_ext}
    assert by[".pdf"][0] == (1, 1, 1, 1, 1, 1, 1)
    assert by[".jpg"][0] == (0, 1, 0, 0, 0, 0, 0)
    assert all(len(m) == 7 and len(c) == 7 for m, c in by.values())
    assert [e for e, _m, _c in res.age_by_ext] == [e for e, _c, _b in res.extensions]
    assert res.created_supported == agefilter.created_time_supported()


@pytest.mark.skipif(not agefilter.created_time_supported(), reason="no creation time")
def test_age_buckets_created_field(root):
    build_tree(root, {"a.pdf": "1"})
    _age(root, "a.pdf", 1000)  # old mtime, brand new file
    now = agefilter.created_ns(os.stat(root / "a.pdf")) + 5 * 10**9
    res = prescan(root, now_ns=now)
    ((_e, mod, cre),) = res.age_by_ext
    assert mod[6] == 1  # gt_2y by modified
    assert cre[1] == 1  # lt_30d by created


def test_age_buckets_created_unsupported(root, monkeypatch):
    monkeypatch.setattr(agefilter, "created_time_supported", lambda: False)
    build_tree(root, {"a.pdf": "1"})
    res = prescan(root, now_ns=_REF)
    ((_e, _m, cre),) = res.age_by_ext
    assert not res.created_supported and cre == (1, 0, 0, 0, 0, 0, 0)


def test_age_buckets_truncation_and_default_now(root):
    build_tree(root, {f"f{i}.txt": "x" for i in range(5)})
    res = prescan(root, max_files=3)
    assert res.truncated
    ((_e, mod, _c),) = res.age_by_ext
    assert sum(mod) == 3
    assert res.age_reference_ns > 0


# --------------------------------------------------------------------------- protected visibility

_DOC_EXTS = (".pdf", ".xlsx", ".jpeg", ".png", ".docx", ".zip")


def _downloads_like(root: Path) -> int:
    """Downloads-like tree; returns the number of files outside protected dirs."""
    spec: dict[str, str] = {}
    for i in range(300):
        spec[f"doc{i}{_DOC_EXTS[i % len(_DOC_EXTS)]}"] = "d"
    for i in range(40):
        spec[f"tool{i}_setup.exe"] = "e"
    spec["gcapi.dll"] = "l"
    for i in range(8):
        spec[f"plain{i}/note.txt"] = "n"
    for n in ("AcmeApp.exe", "a.dll", "b.dll", "c.dll", "d.dll", "e.dll", "f.dll",
              "AcmeApp.config", "AcmeApp.dat"):
        spec[f"AcmeApp/{n}"] = "p"
    for n in ("FlashTool.exe", "FlashTool.ini", "SS_DL.dll", "x.tar.md5"):
        spec[f"FlashKit/{n}"] = "c"
    spec["repo/.git/config"] = "g"
    build_tree(root, spec)
    return 300 + 40 + 1 + 8


def test_downloads_like_root_not_protected(root):
    expected = _downloads_like(root)
    res = prescan(root)
    assert res.root_protected_reason is None and not res.root_protected
    assert res.total_files == expected
    ext = as_dict(res)
    assert ext[".exe"][0] == 40 and ext[".dll"][0] == 1 and ext[".pdf"][0] == 50
    assert res.protected_total == 3 == res.protected_skipped
    assert res.protected_items == sorted(res.protected_items)
    assert [p for p, _r in res.protected_items] == ["AcmeApp", "FlashKit", "repo"]
    assert all(r for _p, r in res.protected_items)
    by = dict(res.protected_items)
    assert by["AcmeApp"].startswith("application folder (contains .exe and .dll")
    assert by["FlashKit"].startswith("application folder (contains .exe and .dll")
    assert all(not os.path.isabs(p) for p, _r in res.protected_items)


def test_app_folder_root_is_protected_with_reason(root):
    build_tree(root, {"App.exe": "e", "App.dll": "d", "readme.pdf": "r", "docs/a.pdf": "a"})
    res = prescan(root)
    assert res.root_protected and res.root_protected_reason
    assert res.root_protected_reason.startswith("application folder")
    assert res.total_files == 0 and res.extensions == []
    assert res.protected_items == [(".", res.root_protected_reason)]
    assert res.protected_total == res.protected_skipped == 1


def test_protected_items_cap_at_50(root):
    build_tree(root, {"ok.pdf": "1"})
    for i in range(60):
        build_tree(root, {f"proj{i:02d}/package.json": "{}"})
    res = prescan(root)
    assert res.protected_total == res.protected_skipped == 60
    assert len(res.protected_items) == PROTECTED_LIST_CAP == 50
    names = [p for p, _r in res.protected_items]
    assert names == sorted(names) and names[0] == "proj00" and names[-1] == "proj49"
    assert res.root_protected_reason is None


def test_protected_items_nested_paths_are_relative(root):
    build_tree(root, {"a/b/.git/config": "c", "a/b/x.pdf": "1", "a/y.pdf": "2"})
    res = prescan(root)
    assert res.total_files == 1 and res.protected_total == 1  # a/b protected via .git
    assert res.protected_items == [(os.path.join("a", "b"), res.protected_items[0][1])]
