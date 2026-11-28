"""Guard integration tests against the real filesystem (tmp dirs only) via RealFsProbe."""

from __future__ import annotations

import os
import time
from dataclasses import replace
from pathlib import Path

import pytest
from tests.helpers.winfs import (
    FILE_ATTRIBUTE_HIDDEN,
    FILE_ATTRIBUTE_SYSTEM,
    hold_exclusive_lock,
    make_junction,
)

from filesorter.config import Settings
from filesorter.fsutil.probe import RealFsProbe
from filesorter.guard import evaluate
from filesorter.models import (
    AGE_FILTER_OFF,
    ActionRequest,
    AgeFilter,
    AgeFilterMode,
    ExtFilter,
    ExtFilterMode,
    GuardCode,
    GuardStatus,
    JournalOp,
    TimeField,
)

OLD = time.time() - 3 * 24 * 3600
ALL = ExtFilter(ExtFilterMode.ALL)
PDF = ExtFilter(ExtFilterMode.ALLOW, frozenset({".pdf"}))


@pytest.fixture
def probe():
    return RealFsProbe()


@pytest.fixture
def settings():
    return Settings()


def req_for(
    src: Path,
    dst: Path | None,
    root: Path,
    *,
    op=JournalOp.MOVE,
    ext=ALL,
    members=(),
    size=None,
    mtime=None,
) -> ActionRequest:
    st = src.stat()
    return ActionRequest(
        op=op,
        src=src,
        dst=dst,
        root=root,
        size=st.st_size if size is None else size,
        expected_mtime_ns=st.st_mtime_ns if mtime is None else mtime,
        bundle_members=tuple(members),
        ext_filter=ext,
        age_filter=AGE_FILTER_OFF,
    )


def blocked_codes(v):
    return {f.code for f in v.findings if f.severity == "block"}


def test_happy_path_is_ok(tree, probe, settings):
    root, f = tree({"in/a.pdf": {"content": "hello", "mtime": OLD}})
    req = req_for(f["in/a.pdf"], root / "_Sorted" / "PDFs" / "a.pdf", root, ext=PDF)
    v = evaluate(req, probe, settings)
    assert v.status is GuardStatus.OK, v.findings


AGE_DAY_NS = 24 * 3600 * 10**9


def _older_than_30d() -> AgeFilter:
    ref = time.time_ns()
    return AgeFilter(AgeFilterMode.ON, TimeField.MODIFIED, None, ref - 30 * AGE_DAY_NS, ref)


def test_age_filter_old_file_allowed_then_touched_blocked(tree, probe, settings):
    age = _older_than_30d()
    old = time.time() - 100 * 24 * 3600
    root, f = tree({"a.pdf": {"content": "x", "mtime": old}})
    src, dst = f["a.pdf"], root / "_Sorted" / "a.pdf"
    req = replace(req_for(src, dst, root), age_filter=age)
    v = evaluate(req, probe, settings)
    assert v.status is GuardStatus.OK, v.findings
    qv = evaluate(replace(req, op=JournalOp.QUARANTINE, dst=root / "_Q" / "a.pdf"), probe, settings)
    assert GuardCode.AGE_OUT_OF_RANGE not in blocked_codes(qv)
    # Touch it to "now": the live mtime is outside the stored window AND changed since scan.
    now = time.time()
    os.utime(src, (now, now))
    v2 = evaluate(req, probe, settings)
    assert {GuardCode.AGE_OUT_OF_RANGE, GuardCode.CHANGED_SINCE_SCAN} <= blocked_codes(v2)
    assert not v2.allowed
    # undo/restore are never restricted by the age filter
    for op in (JournalOp.UNDO_MOVE, JournalOp.RESTORE):
        v3 = evaluate(replace(req, op=op), probe, settings)
        assert GuardCode.AGE_OUT_OF_RANGE not in blocked_codes(v3)


def test_age_filter_forged_expected_mtime_still_blocked(tree, probe, settings):
    # Record forged to look old (expected_mtime matches nothing live); the live new file is
    # refused by AGE_OUT_OF_RANGE on its own, independent of CHANGED_SINCE_SCAN.
    age = _older_than_30d()
    root, f = tree({"new.pdf": {"content": "x", "mtime": time.time() - 3600}})
    old_ns = time.time_ns() - 100 * AGE_DAY_NS
    req = replace(
        req_for(f["new.pdf"], root / "_Sorted" / "new.pdf", root, mtime=old_ns), age_filter=age
    )
    v = evaluate(req, probe, settings)
    assert {GuardCode.AGE_OUT_OF_RANGE, GuardCode.CHANGED_SINCE_SCAN} <= blocked_codes(v)


def test_age_filter_bundle_partial_real_fs(tree, probe, settings):
    age = _older_than_30d()
    old = time.time() - 100 * 24 * 3600
    root, f = tree(
        {
            "p.html": {"content": "h", "mtime": old},
            "p_files/x.png": {"content": "i", "mtime": time.time() - 60},
        }
    )
    req = replace(
        req_for(
            f["p.html"], root / "_Sorted" / "p.html", root,
            members=(f["p.html"], f["p_files/x.png"]),
        ),
        age_filter=age,
    )
    v = evaluate(req, probe, settings)
    assert GuardCode.BUNDLE_PARTIAL_AGE in blocked_codes(v)
    assert GuardCode.AGE_OUT_OF_RANGE not in blocked_codes(v)
    os.utime(f["p_files/x.png"], (old, old))
    assert GuardCode.BUNDLE_PARTIAL_AGE not in blocked_codes(evaluate(req, probe, settings))


def test_junction_escape(tree, probe, settings, tmp_path):
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.pdf").write_text("s")
    root, _ = tree({"in": None})
    link = root / "link"
    make_junction(link, outside)
    src = link / "secret.pdf"
    req = ActionRequest(
        JournalOp.MOVE,
        src,
        root / "_Sorted" / "secret.pdf",
        root,
        1,
        src.stat().st_mtime_ns,
        (),
        ALL,
        AGE_FILTER_OFF,
    )
    v = evaluate(req, probe, settings)
    assert {GuardCode.OUTSIDE_ROOT, GuardCode.REPARSE_POINT} <= blocked_codes(v)
    # junction as a destination ancestor
    root2, f2 = tree({"b.pdf": "x"}, root=tmp_path / "root2")
    link2 = root2 / "dl"
    make_junction(link2, outside)
    v2 = evaluate(req_for(f2["b.pdf"], link2 / "b.pdf", root2), probe, settings)
    assert GuardCode.REPARSE_POINT in blocked_codes(v2)


def test_locked_file(tree, probe, settings):
    root, f = tree({"a.pdf": {"content": "x", "mtime": OLD}})
    req = req_for(f["a.pdf"], root / "_Sorted" / "a.pdf", root)
    with hold_exclusive_lock(f["a.pdf"]):
        assert GuardCode.LOCKED in blocked_codes(evaluate(req, probe, settings))
    assert GuardCode.LOCKED not in blocked_codes(evaluate(req, probe, settings))


def test_office_owner_file(tree, probe, settings):
    root, f = tree({"report.docx": {"content": "x", "mtime": OLD}, "~$report.docx": "own"})
    req = req_for(f["report.docx"], root / "_Sorted" / "report.docx", root)
    assert GuardCode.LOCKED in blocked_codes(evaluate(req, probe, settings))


def test_system_and_hidden_attributes(tree, probe, settings):
    root, f = tree(
        {
            "sys.pdf": {"content": "x", "mtime": OLD, "attrs": FILE_ATTRIBUTE_SYSTEM},
            "hid.pdf": {"content": "x", "mtime": OLD, "attrs": FILE_ATTRIBUTE_HIDDEN},
        }
    )
    v = evaluate(req_for(f["sys.pdf"], root / "_Sorted" / "sys.pdf", root), probe, settings)
    assert GuardCode.SYSTEM_FILE in blocked_codes(v)
    v = evaluate(req_for(f["hid.pdf"], root / "_Sorted" / "hid.pdf", root), probe, settings)
    assert v.status is GuardStatus.WARN and v.allowed
    v = evaluate(
        req_for(f["hid.pdf"], root / "_Sorted" / "hid.pdf", root),
        probe,
        Settings(block_hidden=True),
    )
    assert GuardCode.SYSTEM_FILE in blocked_codes(v)


def test_git_subtree_protected(tree, probe, settings, tmp_path):
    root, f = tree({"proj/.git/HEAD": "ref", "proj/src/deep/a.pdf": {"content": "x", "mtime": OLD}})
    v = evaluate(
        req_for(f["proj/src/deep/a.pdf"], root / "_Sorted" / "a.pdf", root), probe, settings
    )
    assert GuardCode.PROTECTED_LOCATION in blocked_codes(v)
    # destination into a protected tree
    root2, f2 = tree(
        {"a.pdf": {"content": "x", "mtime": OLD}, "p/package.json": "{}"}, root=tmp_path / "root2"
    )
    v2 = evaluate(req_for(f2["a.pdf"], root2 / "p" / "sub" / "a.pdf", root2), probe, settings)
    assert GuardCode.DEST_PROTECTED in blocked_codes(v2)


def test_destination_in_quarantine_blocked_for_move(tree, probe, settings):
    root, f = tree({"a.pdf": {"content": "x", "mtime": OLD}})
    dst = root / settings.quarantine_dir / "b1" / "a.pdf"
    v = evaluate(req_for(f["a.pdf"], dst, root), probe, settings)
    assert GuardCode.DEST_PROTECTED in blocked_codes(v)
    q = evaluate(req_for(f["a.pdf"], dst, root, op=JournalOp.QUARANTINE), probe, settings)
    assert q.status is GuardStatus.OK, q.findings


def test_existing_destination(tree, probe, settings):
    root, f = tree({"a.pdf": {"content": "x", "mtime": OLD}, "_Sorted/a.pdf": "already"})
    v = evaluate(req_for(f["a.pdf"], root / "_Sorted" / "a.pdf", root), probe, settings)
    assert GuardCode.DEST_EXISTS in blocked_codes(v)


@pytest.mark.parametrize("name", ["CON", "nul.pdf", "COM3.txt", "bad?.pdf", "trail.", "sp "])
def test_reserved_and_illegal_names(tree, probe, settings, name):
    root, f = tree({"a.pdf": {"content": "x", "mtime": OLD}})
    v = evaluate(req_for(f["a.pdf"], root / "_Sorted" / name, root), probe, settings)
    assert GuardCode.ILLEGAL_NAME in blocked_codes(v)


def test_too_long_destination(tree, probe, settings):
    root, f = tree({"a.pdf": {"content": "x", "mtime": OLD}})
    dst = root / ("d" * 120) / ("e" * 120) / "a.pdf"
    assert len(str(dst)) > 259
    v = evaluate(req_for(f["a.pdf"], dst, root), probe, settings)
    assert GuardCode.PATH_TOO_LONG in blocked_codes(v)


def _lp(p: Path | str) -> str:
    s = os.path.abspath(os.fspath(p))
    return s if s.startswith("\\\\?\\") else "\\\\?\\" + s


def test_overlong_original_path_forward_and_undo_both_allowed(tmp_path, probe, settings):
    """A file from a >260 char path: forward move and the undo back to it have no blocks."""
    import shutil

    root = tmp_path / "root"
    root.mkdir()
    long_dir = root.joinpath(*(["d" * 40] * 7))
    long_file = long_dir / "deep_file.pdf"
    assert len(str(long_file)) > 260
    sorted_file = root / "_Sorted" / "PDFs" / "deep_file.pdf"
    try:
        os.makedirs(_lp(long_dir))
        with open(_lp(long_file), "wb") as fh:
            fh.write(b"deep file")
        os.utime(_lp(long_file), (OLD, OLD))
        st = os.stat(_lp(long_file))

        def make(op, src, dst):
            return ActionRequest(
                op=op, src=src, dst=dst, root=root, size=st.st_size,
                expected_mtime_ns=st.st_mtime_ns, bundle_members=(), ext_filter=ALL,
                age_filter=AGE_FILTER_OFF,
            )

        fwd = evaluate(make(JournalOp.MOVE, long_file, sorted_file), probe, settings)
        assert fwd.allowed and not blocked_codes(fwd), fwd.findings

        # mimic the moved state: the file now lives in _Sorted, the original is gone
        os.makedirs(_lp(sorted_file.parent))
        with open(_lp(sorted_file), "wb") as fh:
            fh.write(b"deep file")
        os.utime(_lp(sorted_file), (OLD, OLD))
        os.remove(_lp(long_file))

        back = evaluate(make(JournalOp.UNDO_MOVE, sorted_file, long_file), probe, settings)
        assert back.allowed and not blocked_codes(back), back.findings
        restore = evaluate(make(JournalOp.RESTORE, sorted_file, long_file), probe, settings)
        assert restore.allowed and not blocked_codes(restore), restore.findings

        # a forward move into the same over-long path stays blocked
        again = evaluate(make(JournalOp.MOVE, sorted_file, long_file), probe, settings)
        assert GuardCode.PATH_TOO_LONG in blocked_codes(again)
    finally:
        shutil.rmtree(_lp(root), ignore_errors=True)


def test_bundle_break_and_partial_selection(tree, probe, settings):
    root, f = tree(
        {
            "in/p.html": {"content": "<html>", "mtime": OLD},
            "in/p_files/x.png": {"content": "png", "mtime": OLD},
        }
    )
    html, png = f["in/p.html"], f["in/p_files/x.png"]
    dst = root / "_Sorted" / "p.html"
    only_html = ExtFilter(ExtFilterMode.ALLOW, frozenset({".html"}))
    both = ExtFilter(ExtFilterMode.ALLOW, frozenset({".html", ".png"}))
    v = evaluate(req_for(html, dst, root, ext=only_html, members=(html, png)), probe, settings)
    assert GuardCode.BUNDLE_PARTIAL_SELECTION in blocked_codes(v)
    v = evaluate(req_for(html, dst, root, ext=both, members=(html, png)), probe, settings)
    assert v.status is GuardStatus.OK, v.findings
    # a member vanished: the bundle is broken
    png.unlink()
    v = evaluate(req_for(html, dst, root, ext=both, members=(html, png)), probe, settings)
    assert GuardCode.BUNDLE_BREAK in blocked_codes(v)


def test_changed_since_scan(tree, probe, settings):
    root, f = tree({"a.pdf": {"content": "abc", "mtime": OLD}})
    src = f["a.pdf"]
    req = req_for(src, root / "_Sorted" / "a.pdf", root)
    assert GuardCode.CHANGED_SINCE_SCAN not in blocked_codes(evaluate(req, probe, settings))
    src.write_text("abcdef")  # size and mtime change
    assert GuardCode.CHANGED_SINCE_SCAN in blocked_codes(evaluate(req, probe, settings))
    src.unlink()
    assert GuardCode.CHANGED_SINCE_SCAN in blocked_codes(evaluate(req, probe, settings))


def test_mtime_only_change_blocks(tree, probe, settings):
    root, f = tree({"a.pdf": {"content": "abc", "mtime": OLD}})
    src = f["a.pdf"]
    req = req_for(src, root / "_Sorted" / "a.pdf", root)
    os.utime(src, (OLD + 100, OLD + 100))
    assert GuardCode.CHANGED_SINCE_SCAN in blocked_codes(evaluate(req, probe, settings))


def test_recent_warn_then_block(tree, probe, settings):
    root, f = tree({"a.pdf": "fresh"})
    req = req_for(f["a.pdf"], root / "_Sorted" / "a.pdf", root)
    v = evaluate(req, probe, settings)
    assert v.status is GuardStatus.WARN and v.allowed
    v2 = evaluate(req, probe, Settings(block_recent=True))
    assert GuardCode.RECENTLY_MODIFIED in blocked_codes(v2)


def test_v2_extension_rules_real_fs(tree, probe, settings):
    root, f = tree(
        {
            "a.pdf": {"content": "x", "mtime": OLD},
            "b.jpg": {"content": "x", "mtime": OLD},
            "C.PDF": {"content": "x", "mtime": OLD},
        }
    )
    jpg = req_for(f["b.jpg"], root / "_Sorted" / "b.jpg", root, ext=PDF)
    assert GuardCode.EXTENSION_NOT_SELECTED in blocked_codes(evaluate(jpg, probe, settings))
    for op in (JournalOp.UNDO_MOVE, JournalOp.RESTORE):
        v = evaluate(replace(jpg, op=op), probe, settings)
        assert GuardCode.EXTENSION_NOT_SELECTED not in blocked_codes(v)
    # uppercase source matches lowercase filter, and dst case differences do not block
    up = req_for(f["C.PDF"], root / "_Sorted" / "c.pdf", root, ext=PDF)
    assert evaluate(up, probe, settings).status is GuardStatus.OK
    # a.pdf -> a.exe
    exe = req_for(f["a.pdf"], root / "_Sorted" / "a.exe", root, ext=PDF)
    assert GuardCode.EXTENSION_CHANGED in blocked_codes(evaluate(exe, probe, settings))


def test_filesystem_untouched_by_guard(tree, probe, settings):
    root, f = tree({"a.pdf": {"content": "x", "mtime": OLD}})
    before = sorted(p.name for p in root.rglob("*"))
    evaluate(req_for(f["a.pdf"], root / "_Sorted" / "PDFs" / "a.pdf", root), probe, settings)
    assert sorted(p.name for p in root.rglob("*")) == before
    assert not (root / "_Sorted").exists()


# ---- plan 06: application-folder predicate on the real filesystem --------------------------


def _downloads_spec(prefix: str = "") -> dict:
    spec: dict = {}
    for i in range(30):
        for e in ("pdf", "xlsx", "jpeg", "docx"):
            spec[f"{prefix}d{i}.{e}"] = "x"
    for i in range(40):
        spec[f"{prefix}tool{i}_setup.exe"] = "x"
    spec[f"{prefix}gcapi.dll"] = "x"
    return spec


def test_downloads_like_root_not_protected_but_real_app_folder_is(tree, probe, settings):
    spec = _downloads_spec()
    spec["in/a.pdf"] = {"content": "x", "mtime": OLD}
    spec.update({
        "AcmeApp/AcmeApp.exe": "x", "AcmeApp/AcmeApp.ini": "x",
        "AcmeApp/a.dll": "x", "AcmeApp/b.dll": "x", "AcmeApp/data.dat": "x",
        "AcmeApp/note.pdf": {"content": "x", "mtime": OLD},
        "AcmeApp/sub/deep.pdf": {"content": "x", "mtime": OLD},
        "Empty/": None,
    })
    root, f = tree(spec)
    sorted_pdfs = root / "_Sorted" / "PDFs"
    # source and destination in the Downloads-like root: not protected
    v = evaluate(req_for(f["in/a.pdf"], sorted_pdfs / "a.pdf", root, ext=PDF), probe, settings)
    assert not blocked_codes(v) & {GuardCode.PROTECTED_LOCATION, GuardCode.DEST_PROTECTED}
    v = evaluate(req_for(f["d0.pdf"], sorted_pdfs / "d0.pdf", root, ext=PDF), probe, settings)
    assert not blocked_codes(v) & {GuardCode.PROTECTED_LOCATION, GuardCode.DEST_PROTECTED}
    # source directly in and below the real app folder: blocked
    for rel in ("AcmeApp/note.pdf", "AcmeApp/sub/deep.pdf"):
        v = evaluate(req_for(f[rel], sorted_pdfs / "x.pdf", root, ext=PDF), probe, settings)
        assert GuardCode.PROTECTED_LOCATION in blocked_codes(v), rel
    msgs = [x.message for x in evaluate(
        req_for(f["AcmeApp/sub/deep.pdf"], sorted_pdfs / "x.pdf", root, ext=PDF),
        probe, settings).findings]
    assert any("inside application folder" in m for m in msgs)
    # destination into the real app folder (existing and not-yet-existing subfolder)
    for dst in (root / "AcmeApp" / "a.pdf", root / "AcmeApp" / "new" / "a.pdf"):
        v = evaluate(req_for(f["in/a.pdf"], dst, root, ext=PDF), probe, settings)
        assert GuardCode.DEST_PROTECTED in blocked_codes(v), dst


def test_loose_app_evidence_in_downloads_root_protects_it_again(tree, probe, settings):
    spec = _downloads_spec()
    spec.update({"unins000.exe": "x", "unins000.dat": "x",
                 "a.pdf": {"content": "x", "mtime": OLD}})
    root, f = tree(spec)
    v = evaluate(req_for(f["a.pdf"], root / "_Sorted" / "PDFs" / "a.pdf", root), probe, settings)
    assert GuardCode.PROTECTED_LOCATION in blocked_codes(v)
