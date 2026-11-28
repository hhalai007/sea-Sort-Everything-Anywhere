"""Tests for scanner/scanner.py: walk() and run_scan()."""

from __future__ import annotations

import hashlib
import os
import threading
from pathlib import Path

import pytest
from tests.helpers.tree import build_tree
from tests.helpers.winfs import make_junction, set_attributes

from filesorter import agefilter
from filesorter.config import Settings
from filesorter.db import repo
from filesorter.db.connection import connect
from filesorter.errors import RootRefused
from filesorter.models import (
    AGE_FILTER_OFF,
    AgeFilter,
    AgeFilterMode,
    BundleKind,
    ExtFilter,
    ExtFilterMode,
    TimeField,
)
from filesorter.scanner.scanner import (
    EntryKind,
    WalkOptions,
    run_scan,
    walk,
)

ALL = ExtFilter(ExtFilterMode.ALL)


def allow(*exts: str) -> ExtFilter:
    return ExtFilter(ExtFilterMode.ALLOW, frozenset(exts))


@pytest.fixture
def conn(tmp_path):
    (tmp_path / "db").mkdir()
    c = connect(tmp_path / "db" / "t.db")
    yield c
    c.close()


@pytest.fixture
def root(tmp_path) -> Path:
    r = tmp_path / "root"
    r.mkdir()
    return r


def snapshot(root: Path) -> dict[str, str]:
    snap: dict[str, str] = {}
    for dirpath, dirnames, filenames in os.walk(root):
        for d in dirnames:
            snap[str(Path(dirpath, d))] = "<dir>"
        for f in filenames:
            p = Path(dirpath, f)
            snap[str(p)] = hashlib.sha256(p.read_bytes()).hexdigest() + str(p.stat().st_mtime_ns)
    return snap


def rows(conn, scan_id):
    return {f.rel_path: f for f in repo.list_files(conn, scan_id)}


def test_basic_scan_records_metadata(conn, root):
    build_tree(root, {"a.pdf": "hello", "sub/b.txt": "world!!"})
    sid = run_scan(conn, root, Settings(), ALL)
    files = rows(conn, sid)
    assert set(files) == {"a.pdf", os.path.join("sub", "b.txt")}
    a = files["a.pdf"]
    assert a.size == 5 and a.ext == ".pdf" and a.selected and not a.protected
    assert a.abs_path == str(root / "a.pdf")
    assert a.mime_guess == "application/pdf"
    scan = repo.get_scan(conn, sid)
    assert scan["status"] == "completed"
    assert scan["file_count"] == 2
    assert scan["root_volume_id"]


def test_junction_target_never_listed(conn, root, tmp_path):
    outside = tmp_path / "outside"
    build_tree(outside, {"secret.pdf": "x", "deep/more.pdf": "y"})
    build_tree(root, {"keep.pdf": "k"})
    make_junction(root / "link", outside)
    sid = run_scan(conn, root, Settings(), ALL)
    files = rows(conn, sid)
    assert "keep.pdf" in files
    assert not any("secret" in p or "more" in p for p in files)
    link = files["link"]
    assert link.protected and not link.selected
    assert "reparse" in (link.protect_reason or "")
    assert repo.get_scan(conn, sid)["skipped_count"] == 1
    assert (outside / "secret.pdf").exists()


def test_protected_dirs(conn, root):
    build_tree(
        root,
        {
            "ok.pdf": "1",
            "proj/pyproject.toml": "x",
            "proj/src/inner.pdf": "2",
            "repo/.git/config": "c",
            "repo/doc.pdf": "3",
            "node_modules/pkg/index.js": "j",
            "venv1/pyvenv.cfg": "v",
            "venv1/lib/x.pdf": "4",
        },
    )
    sid = run_scan(conn, root, Settings(), ALL)
    files = rows(conn, sid)
    selected = {p for p, f in files.items() if f.selected}
    assert selected == {"ok.pdf"}
    prot = {p for p, f in files.items() if f.protected}
    assert prot == {"proj", "repo", "node_modules", "venv1"}
    assert all(not files[p].selected for p in prot)
    assert not any("inner.pdf" in p for p in files)


def test_root_itself_protected(conn, root):
    build_tree(root, {"package.json": "{}", "a.pdf": "1"})
    sid = run_scan(conn, root, Settings(), ALL)
    files = rows(conn, sid)
    assert list(files) == ["."]
    assert files["."].protected


def test_sorted_and_quarantine_dirs_skipped(conn, root):
    build_tree(
        root,
        {
            "_Sorted/PDFs/a.pdf": "1",
            "_FileSorter_Quarantine/1/b.pdf": "2",
            "c.pdf": "3",
            "sub/_Sorted/d.pdf": "4",
        },
    )
    sid = run_scan(conn, root, Settings(), ALL)
    assert set(rows(conn, sid)) == {"c.pdf", os.path.join("sub", "_Sorted", "d.pdf")}


def test_bundles_are_linked(conn, root):
    build_tree(
        root,
        {
            "page.html": "<html>",
            "page_files/a.css": "c",
            "page_files/img/b.png": "p",
            "movie.mp4": "m",
            "movie.srt": "s",
            "lonely.txt": "l",
        },
    )
    sid = run_scan(conn, root, Settings(), ALL)
    files = rows(conn, sid)
    bundles = repo.list_bundles(conn, sid)
    kinds = {b["kind"] for b in bundles}
    assert kinds == {BundleKind.HTML_ASSETS.value, BundleKind.SIDECAR.value}
    html_b = next(b for b in bundles if b["kind"] == "html_assets")
    members = {f.rel_path for f in files.values() if f.bundle_id == html_b["id"]}
    assert members == {
        "page.html",
        os.path.join("page_files", "a.css"),
        os.path.join("page_files", "img", "b.png"),
    }
    assert files["lonely.txt"].bundle_id is None
    assert files["movie.mp4"].bundle_id == files["movie.srt"].bundle_id is not None
    assert all(not b["partial_selection"] for b in bundles)


def test_filter_pdf_only(conn, root):
    build_tree(root, {"a.pdf": "1", "b.PDF": "2", "c.jpg": "3", "d.docx": "4", "noext": "5"})
    sid = run_scan(conn, root, Settings(), allow(".pdf"))
    files = rows(conn, sid)
    assert set(files) == {"a.pdf", "b.PDF"}
    assert all(f.selected for f in files.values())
    scan = repo.get_scan(conn, sid)
    assert scan["filtered_count"] == 3
    assert scan["ext_filter_mode"] == "allow"


def test_filter_partial_bundle(conn, root):
    build_tree(root, {"X.html": "h", "X_files/a.css": "c", "X_files/b.js": "j", "other.txt": "o"})
    sid = run_scan(conn, root, Settings(), allow(".html"))
    files = rows(conn, sid)
    assert set(files) == {"X.html", os.path.join("X_files", "a.css"),
                          os.path.join("X_files", "b.js")}
    assert files["X.html"].selected
    assert not files[os.path.join("X_files", "a.css")].selected
    assert not files[os.path.join("X_files", "b.js")].selected
    (bundle,) = repo.list_bundles(conn, sid)
    assert bundle["partial_selection"] == 1
    assert repo.get_scan(conn, sid)["filtered_count"] == 1  # other.txt
    members = repo.bundle_member_paths(conn, bundle["id"])
    assert len(members) == 3


def test_bundle_without_selected_member_stores_nothing(conn, root):
    build_tree(root, {"X.html": "h", "X_files/a.css": "c", "keep.pdf": "p"})
    sid = run_scan(conn, root, Settings(), allow(".pdf"))
    assert set(rows(conn, sid)) == {"keep.pdf"}
    assert repo.list_bundles(conn, sid) == []
    assert repo.get_scan(conn, sid)["filtered_count"] == 2


def test_mode_all_stores_everything(conn, root):
    build_tree(root, {"a.pdf": "1", "b.jpg": "2", "c": "3"})
    sid = run_scan(conn, root, Settings(), ALL)
    assert len(rows(conn, sid)) == 3
    assert repo.get_scan(conn, sid)["filtered_count"] == 0


def test_hidden_and_exclude_options(conn, root):
    build_tree(
        root,
        {
            "vis.pdf": "1",
            "hid.pdf": {"content": "2", "attrs": 0x2},
            "skipme/x.pdf": "3",
            "tmp.bak": "4",
        },
    )
    opts = WalkOptions(include_hidden=False, exclude_globs=("skipme", "*.bak"))
    sid = run_scan(conn, root, Settings(), ALL, options=opts)
    assert set(rows(conn, sid)) == {"vis.pdf"}


def test_max_depth(conn, root):
    build_tree(root, {"a.pdf": "1", "d1/b.pdf": "2", "d1/d2/c.pdf": "3"})
    sid = run_scan(conn, root, Settings(), ALL, options=WalkOptions(max_depth=1))
    assert set(rows(conn, sid)) == {"a.pdf", os.path.join("d1", "b.pdf")}


def test_cancel_sets_status(conn, root):
    build_tree(root, {f"f{i}.pdf": "x" for i in range(50)})
    ev = threading.Event()
    seen: list[int] = []

    def cb(p):
        seen.append(p.entries_seen)
        ev.set()

    # progress fires every 200 entries; set the event from the first walk step instead
    ev.set()
    sid = run_scan(conn, root, Settings(), ALL, progress_cb=cb, cancel_event=ev)
    scan = repo.get_scan(conn, sid)
    assert scan["status"] == "cancelled"
    assert len(rows(conn, sid)) < 50


def test_cancel_midway_skips_bundles(conn, root):
    build_tree(root, {"X.html": "h", "X_files/a.css": "c"})
    ev = threading.Event()
    gen = walk(root, None, ev)
    first = next(gen)
    assert first.kind is EntryKind.FILE
    ev.set()
    assert list(gen) == []


def test_permission_error_is_recorded_and_scan_continues(conn, root, monkeypatch):
    build_tree(root, {"good.pdf": "1", "locked/x.pdf": "2", "z.pdf": "3"})
    real_scandir = os.scandir

    def fake(path, *a, **k):
        if str(path).endswith("locked"):
            raise PermissionError("denied")
        return real_scandir(path, *a, **k)

    monkeypatch.setattr("filesorter.scanner.scanner.os.scandir", fake)
    sid = run_scan(conn, root, Settings(), ALL)
    files = rows(conn, sid)
    assert "good.pdf" in files and "z.pdf" in files
    err = files["locked"]
    assert err.selected is False
    scan = repo.get_scan(conn, sid)
    assert scan["error_count"] == 1 and scan["status"] == "completed"


def test_scan_is_read_only(conn, root):
    build_tree(
        root,
        {
            "a.pdf": "1",
            "X.html": "h",
            "X_files/a.css": "c",
            "proj/package.json": "{}",
            "ro.pdf": {"content": "r", "attrs": 0x1},
        },
    )
    before = snapshot(root)
    attrs_before = os.stat(root / "ro.pdf").st_file_attributes
    run_scan(conn, root, Settings(), ALL)
    run_scan(conn, root, Settings(), allow(".pdf"))
    assert snapshot(root) == before
    assert os.stat(root / "ro.pdf").st_file_attributes == attrs_before
    set_attributes(root / "ro.pdf", 0x80)  # let tmp cleanup delete it


def test_batch_insert_over_1000_files(conn, root):
    d = root / "many"
    d.mkdir()
    for i in range(1105):
        (d / f"f{i}.txt").write_text("x")
    sid = run_scan(conn, root, Settings(), ALL)
    assert repo.get_scan(conn, sid)["file_count"] == 1105
    assert len(rows(conn, sid)) == 1105


def test_nonexistent_root(conn, tmp_path):
    with pytest.raises(NotADirectoryError):
        run_scan(conn, tmp_path / "nope", Settings(), ALL)


def test_junction_root_refused(conn, tmp_path):
    target = tmp_path / "t"
    target.mkdir()
    link = tmp_path / "lnk"
    make_junction(link, target)
    with pytest.raises(RootRefused):
        run_scan(conn, link, Settings(), ALL)


def test_progress_callback(conn, root):
    build_tree(root, {f"f{i}.txt": "x" for i in range(5)})
    calls = []
    run_scan(conn, root, Settings(), ALL, progress_cb=lambda p: calls.append(p.entries_seen))
    assert calls and calls[-1] == 5


def test_walk_yields_sorted_deterministic(root):
    build_tree(root, {"b.txt": "1", "a.txt": "2", "d/z.txt": "3", "c/y.txt": "4"})
    names = [e.rel_path for e in walk(root)]
    assert names == ["a.txt", "b.txt", os.path.join("c", "y.txt"), os.path.join("d", "z.txt")]


# ------------------------------------------------------------------ incomplete bundles (H3)


def _scan_and_plan(conn, root, opts=None):
    from filesorter.classifier.rules_provider import RulesProvider
    from filesorter.fsutil.probe import RealFsProbe
    from filesorter.planner.proposals import build_proposals

    class Roomy(RealFsProbe):
        def free_bytes(self, path):
            return 10**15

    sid = run_scan(conn, root, Settings(), ALL, options=opts)
    build_proposals(conn, sid, Settings(), RulesProvider(), Roomy())
    props, _ = repo.list_proposals(conn, sid, page_size=1000)
    return sid, {p["file_name"]: p for p in props}


def _assert_incomplete(conn, sid, props, stored_name, cause):
    f = rows(conn, sid)[stored_name]
    assert f.protected is True
    assert f.protect_reason.startswith("bundle incomplete in scan:")
    assert cause in f.protect_reason
    assert props[stored_name]["action"] == "keep"


def test_exclude_glob_on_bundle_dir_protects_html(conn, root):
    build_tree(root, {"X.html": "h", "X_files/a.png": "p", "X_files/b.css": "c"})
    opts = WalkOptions(exclude_globs=("*_files",))
    sid, props = _scan_and_plan(conn, root, opts)
    assert set(rows(conn, sid)) == {"X.html"}
    _assert_incomplete(conn, sid, props, "X.html", "excluded")


def test_max_depth_cutting_bundle_dir_protects_html(conn, root):
    build_tree(root, {"X.html": "h", "X_files/a.png": "p"})
    sid, props = _scan_and_plan(conn, root, WalkOptions(max_depth=0))
    _assert_incomplete(conn, sid, props, "X.html", "beyond max depth")


def test_hidden_sidecar_protects_main_file(conn, root):
    build_tree(
        root,
        {"IMG_1.jpg": "j", "IMG_1.xmp": {"content": "x", "attrs": 0x2}},
    )
    sid, props = _scan_and_plan(conn, root, WalkOptions(include_hidden=False))
    assert set(rows(conn, sid)) == {"IMG_1.jpg"}
    _assert_incomplete(conn, sid, props, "IMG_1.jpg", "hidden")


def test_stat_failure_on_member_protects_bundle(conn, root, monkeypatch):
    build_tree(root, {"X.html": "h", "X_files/a.png": "p", "X_files/b.css": "c"})
    real_scandir = os.scandir

    class FakeEntry:
        def __init__(self, e):
            self._e = e
            self.name = e.name

        def stat(self, follow_symlinks=True):
            if self.name == "a.png":
                raise PermissionError("denied")
            return self._e.stat(follow_symlinks=follow_symlinks)

        def is_dir(self, follow_symlinks=True):
            return self._e.is_dir(follow_symlinks=follow_symlinks)

    class FakeScan:
        def __init__(self, path):
            self._it = real_scandir(path)

        def __enter__(self):
            return [FakeEntry(e) for e in self._it.__enter__()]

        def __exit__(self, *a):
            return self._it.__exit__(*a)

    monkeypatch.setattr("filesorter.scanner.scanner.os.scandir", lambda p, *a, **k: FakeScan(p))
    sid, props = _scan_and_plan(conn, root)
    files = rows(conn, sid)
    assert files[os.path.join("X_files", "a.png")].selected is False
    for name in ("X.html", "b.css"):
        assert props[name]["action"] == "keep"
    assert files["X.html"].protected is True
    assert "cannot stat" in files["X.html"].protect_reason


def test_complete_bundle_not_protected(conn, root):
    build_tree(root, {"X.html": "h", "X_files/a.png": "p", "other.txt": "o"})
    sid, props = _scan_and_plan(conn, root)
    files = rows(conn, sid)
    assert not any(f.protected for f in files.values())
    assert props["X.html"]["action"] == "move"


# --------------------------------------------------------------------------- age filter

_DAY = 86_400 * 10**9
_REF = 1_800_000_000 * 10**9  # fixed reference; the real clock is never used


def _set_age(root: Path, rel: str, days: float) -> None:
    ns = _REF - int(days * _DAY)
    os.utime(root / rel, ns=(ns, ns))


def _older(days: int, fld=TimeField.MODIFIED) -> AgeFilter:
    return AgeFilter(AgeFilterMode.ON, fld, hi_ns=_REF - days * _DAY, reference_ns=_REF)


def test_walk_btime_matches_os_stat(root):
    build_tree(root, {"a.txt": "1"})
    (e,) = [x for x in walk(root) if x.kind is EntryKind.FILE]
    assert e.btime_ns == agefilter.created_ns(os.stat(root / "a.txt"))
    if agefilter.created_time_supported():
        assert e.btime_ns is not None and e.btime_ns > 0


def test_age_older_than_30_days(conn, root):
    build_tree(root, {"old.pdf": "1", "new.pdf": "2", "old.jpg": "3", "edge.pdf": "4",
                      "future.pdf": "5"})
    _set_age(root, "old.pdf", 100)
    _set_age(root, "new.pdf", 5)
    _set_age(root, "old.jpg", 100)
    _set_age(root, "edge.pdf", 30)  # exactly at the cutoff: not older
    _set_age(root, "future.pdf", -3)  # after the reference
    sid = run_scan(conn, root, Settings(), allow(".pdf"), age_filter=_older(30),
                   age_spec_json='{"x": 1}')
    files = rows(conn, sid)
    assert set(files) == {"old.pdf"}
    assert files["old.pdf"].selected
    assert files["old.pdf"].btime_ns == agefilter.created_ns(os.stat(root / "old.pdf"))
    scan = repo.get_scan(conn, sid)
    assert scan["age_filtered_count"] == 3  # new, edge, future
    assert scan["filtered_count"] == 1  # old.jpg: extension, not age
    assert scan["file_count"] == 1
    assert repo.get_scan_age_filter(conn, sid) == _older(30)
    assert scan["age_spec_json"] == '{"x": 1}'


def test_age_zero_mtime_not_eligible(conn, root):
    build_tree(root, {"z.pdf": "1"})
    os.utime(root / "z.pdf", ns=(0, 0))
    sid = run_scan(conn, root, Settings(), ALL, age_filter=_older(30))
    assert rows(conn, sid) == {}
    assert repo.get_scan(conn, sid)["age_filtered_count"] == 1


def test_age_date_range_whole_day_inclusive(conn, root):
    from datetime import date, datetime

    off = 3600 * 10**9  # fixed UTC+1 local zone
    spec = agefilter.AgeSpec("modified", None, None, date(2026, 5, 10), date(2026, 5, 10))
    lo, hi = agefilter.resolve_bounds(
        spec, _REF,
        to_local=lambda d: int((d - datetime(1970, 1, 1)).total_seconds()) * 10**9 - off,
        from_local=lambda ns: datetime(1970, 1, 1),
    )
    assert hi - lo == _DAY
    flt = AgeFilter(AgeFilterMode.ON, TimeField.MODIFIED, lo, hi, _REF)
    build_tree(root, {"before.txt": "1", "start.txt": "2", "end.txt": "3", "next.txt": "4"})
    for name, ns in (("before.txt", lo - 1), ("start.txt", lo),
                     ("end.txt", hi - 1), ("next.txt", hi)):
        os.utime(root / name, ns=(ns, ns))
    sid = run_scan(conn, root, Settings(), ALL, age_filter=flt)
    assert set(rows(conn, sid)) == {"start.txt", "end.txt"}
    assert repo.get_scan(conn, sid)["age_filtered_count"] == 2


def _bundle_tree(root, html_days, png_days):
    build_tree(root, {"X.html": "h", "X_files/a.png": "p"})
    _set_age(root, "X.html", html_days)
    _set_age(root, os.path.join("X_files", "a.png"), png_days)


def test_age_partial_bundle(conn, root):
    _bundle_tree(root, 100, 2)
    sid = run_scan(conn, root, Settings(), ALL, age_filter=_older(30))
    files = rows(conn, sid)
    assert set(files) == {"X.html", os.path.join("X_files", "a.png")}
    assert files["X.html"].selected
    assert not files[os.path.join("X_files", "a.png")].selected
    (b,) = repo.list_bundles(conn, sid)
    assert b["partial_selection"] == 1
    assert repo.get_scan(conn, sid)["age_filtered_count"] == 0


def test_age_bundle_all_new_not_stored(conn, root):
    _bundle_tree(root, 2, 3)
    sid = run_scan(conn, root, Settings(), ALL, age_filter=_older(30))
    assert rows(conn, sid) == {} and repo.list_bundles(conn, sid) == []
    scan = repo.get_scan(conn, sid)
    assert scan["age_filtered_count"] == 2 and scan["filtered_count"] == 0


def test_age_bundle_all_old_normal(conn, root):
    _bundle_tree(root, 100, 90)
    sid = run_scan(conn, root, Settings(), ALL, age_filter=_older(30))
    files = rows(conn, sid)
    assert len(files) == 2 and all(f.selected for f in files.values())
    (b,) = repo.list_bundles(conn, sid)
    assert b["partial_selection"] == 0


def test_age_bundle_causes_counted_separately(conn, root):
    build_tree(root, {"X.html": "h", "X_files/a.png": "p", "Y.html": "h", "Y_files/b.css": "c"})
    _set_age(root, "X.html", 2)
    _set_age(root, "Y.html", 2)
    _set_age(root, os.path.join("X_files", "a.png"), 100)
    _set_age(root, os.path.join("Y_files", "b.css"), 2)
    sid = run_scan(conn, root, Settings(), allow(".html", ".css"), age_filter=_older(30))
    assert rows(conn, sid) == {}
    scan = repo.get_scan(conn, sid)
    assert scan["filtered_count"] == 1 and scan["age_filtered_count"] == 3


def test_age_incomplete_bundle_protection_still_works(conn, root):
    _bundle_tree(root, 100, 90)
    (root / "X_files" / "hidden.txt").write_text("x")
    _set_age(root, os.path.join("X_files", "hidden.txt"), 100)
    opts = WalkOptions(exclude_globs=("hidden.txt",))
    sid = run_scan(conn, root, Settings(), ALL, options=opts, age_filter=_older(30))
    files = rows(conn, sid)
    assert files["X.html"].protected
    assert "incomplete" in (files["X.html"].protect_reason or "")


@pytest.mark.skipif(not agefilter.created_time_supported(), reason="no creation time")
def test_age_created_mode(conn, root):
    build_tree(root, {"fresh.pdf": "1"})
    ref = agefilter.created_ns(os.stat(root / "fresh.pdf")) + 10 * _DAY
    old = ref - 730 * _DAY
    os.utime(root / "fresh.pdf", ns=(old, old))
    mod = AgeFilter(AgeFilterMode.ON, TimeField.MODIFIED, hi_ns=ref - 30 * _DAY, reference_ns=ref)
    cre = AgeFilter(AgeFilterMode.ON, TimeField.CREATED, hi_ns=ref - 30 * _DAY, reference_ns=ref)
    assert set(rows(conn, run_scan(conn, root, Settings(), ALL, age_filter=mod))) == {"fresh.pdf"}
    sid = run_scan(conn, root, Settings(), ALL, age_filter=cre)
    assert rows(conn, sid) == {}
    assert repo.get_scan(conn, sid)["age_filtered_count"] == 1


def test_age_off_is_unchanged(conn, root):
    build_tree(root, {"a.pdf": "1", "b.pdf": "2"})
    os.utime(root / "a.pdf", ns=(0, 0))
    sid = run_scan(conn, root, Settings(), ALL, age_filter=AGE_FILTER_OFF)
    assert set(rows(conn, sid)) == {"a.pdf", "b.pdf"}
    assert repo.get_scan(conn, sid)["age_filtered_count"] == 0


def test_age_scan_never_reads_clock(conn, root, monkeypatch):
    import time

    build_tree(root, {"old.pdf": "1"})
    _set_age(root, "old.pdf", 100)
    monkeypatch.setattr(time, "time_ns", lambda: 10**20)
    sid = run_scan(conn, root, Settings(), ALL, age_filter=_older(30))
    assert set(rows(conn, sid)) == {"old.pdf"}
    assert repo.get_scan_age_filter(conn, sid).reference_ns == _REF


def test_downloads_like_scan_stores_files_and_protected_rows(conn, root):
    spec: dict[str, str] = {}
    for i in range(300):
        spec[f"doc{i}{('.pdf', '.xlsx', '.png')[i % 3]}"] = "d"
    for i in range(40):
        spec[f"tool{i}_setup.exe"] = "e"
    spec["gcapi.dll"] = "l"
    for n in ("AcmeApp.exe", "a.dll", "b.dll", "c.dll", "d.dll", "e.dll", "f.dll",
              "AcmeApp.config", "AcmeApp.dat"):
        spec[f"AcmeApp/{n}"] = "p"
    for n in ("FlashTool.exe", "FlashTool.ini", "SS_DL.dll", "x.tar.md5"):
        spec[f"FlashKit/{n}"] = "c"
    spec["repo/.git/config"] = "g"
    build_tree(root, spec)
    sid = run_scan(conn, root, Settings(), ALL)
    files = rows(conn, sid)
    selected = {p for p, f in files.items() if f.selected}
    assert len(selected) == 341
    assert "gcapi.dll" in selected and "tool0_setup.exe" in selected
    prot = {p: f for p, f in files.items() if f.protected}
    assert set(prot) == {"FlashKit", "AcmeApp", "repo"}
    assert all(f.protect_reason and not f.selected for f in prot.values())
    assert prot["AcmeApp"].protect_reason.startswith("application folder")
    assert "." not in files
    assert repo.get_scan(conn, sid)["skipped_count"] == 3
