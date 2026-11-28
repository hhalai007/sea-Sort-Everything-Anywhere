"""The caching preview probe must never change a guard verdict (messy-tree equivalence)."""

from __future__ import annotations

import contextlib
import os
import time
from pathlib import Path

import pytest
from tests.e2e.test_full_flow import _rmtree_long, build_messy_tree
from tests.helpers.winfs import hold_exclusive_lock

from filesorter.classifier.rules_provider import RulesProvider
from filesorter.config import Settings
from filesorter.db import repo
from filesorter.db.connection import connect
from filesorter.fsutil.probe import CachingProbe, RealFsProbe
from filesorter.guard.guard import evaluate
from filesorter.models import (
    AGE_FILTER_OFF,
    ActionRequest,
    AgeFilter,
    AgeFilterMode,
    ExtFilter,
    ExtFilterMode,
    JournalOp,
    TimeField,
)
from filesorter.planner.proposals import PREVIEW_QUARANTINE_BATCH, build_proposals
from filesorter.scanner.scanner import run_scan

pytestmark = pytest.mark.windows


class RoomyProbe(RealFsProbe):
    def free_bytes(self, path: Path) -> int:
        return 10**15


@pytest.fixture
def messy_tree(tmp_path):
    m = build_messy_tree(tmp_path)
    yield m
    with contextlib.suppress(OSError):
        os.rmdir(m.root / "link_out")
    with contextlib.suppress(Exception):
        _rmtree_long(m.root)


def _verdict_key(v) -> tuple:
    return (v.status.value, tuple((f.code.value, f.severity) for f in v.findings))


def test_caching_probe_gives_identical_verdicts_on_messy_tree(messy_tree, tmp_path):
    m = messy_tree
    (tmp_path / "db").mkdir()
    conn = connect(tmp_path / "db" / "t.db")
    settings = Settings()
    flt = ExtFilter(ExtFilterMode.ALL)
    real = RoomyProbe()
    with hold_exclusive_lock(m.locked):
        sid = run_scan(conn, m.root, settings, flt)
        age = repo.get_scan_age_filter(conn, sid)
        build_proposals(conn, sid, settings, RulesProvider(), real)

        reqs: list[ActionRequest] = []
        items, _total = repo.list_proposals(conn, sid, page_size=100000)
        for p in items:
            if p["action"] == "keep":
                continue
            f = repo.get_file(conn, p["file_id"])
            if p["action"] == "move":
                op, dst = JournalOp.MOVE, m.root / p["dest_rel_path"]
            else:
                op = JournalOp.QUARANTINE
                dst = m.root / settings.quarantine_dir / PREVIEW_QUARANTINE_BATCH / f.rel_path
            members = repo.bundle_member_paths(conn, f.bundle_id) if f.bundle_id else ()
            reqs.append(ActionRequest(op=op, src=Path(f.abs_path), dst=dst, root=m.root,
                                      size=f.size, expected_mtime_ns=f.mtime_ns,
                                      bundle_members=members, ext_filter=flt,
                                      age_filter=age))
        # Every scanned file (incl. protected / project / junction content) as a synthetic move
        # and quarantine too, so every guard rule sees both clean and protected folders.
        for f in repo.list_files(conn, sid):
            for op, dst in (
                (JournalOp.MOVE, m.root / "_Sorted" / "Other" / f.name),
                (JournalOp.QUARANTINE, m.root / settings.quarantine_dir / "_x" / f.rel_path),
            ):
                reqs.append(ActionRequest(op=op, src=Path(f.abs_path), dst=dst, root=m.root,
                                          size=f.size, expected_mtime_ns=f.mtime_ns,
                                          bundle_members=(), ext_filter=flt,
                                          age_filter=age))
        assert len(reqs) > 300

        # Age-filter-ON scenario: a window that splits the tree (files at/below the median mtime
        # are eligible, later ones are not) in both timestamp fields, plus bundle members, so
        # AGE_OUT_OF_RANGE and BUNDLE_PARTIAL_AGE see real live stats through both probes.
        files = repo.list_files(conn, sid)
        mtimes = sorted(f.mtime_ns for f in files)
        assert mtimes[0] < mtimes[-1]  # the tree must have distinct mtimes to split
        hi = mtimes[len(mtimes) // 2]
        ref = max(time.time_ns(), mtimes[-1] + 1)
        age_filters = [
            AgeFilter(AgeFilterMode.ON, TimeField.MODIFIED, None, hi, ref),
            AgeFilter(AgeFilterMode.ON, TimeField.CREATED, None, hi, ref),
        ]
        n_before = len(reqs)
        for af in age_filters:
            for f in files:
                members = (
                    repo.bundle_member_paths(conn, f.bundle_id) if f.bundle_id else ()
                )
                for op, dst in (
                    (JournalOp.MOVE, m.root / "_Sorted" / "Other" / f.name),
                    (JournalOp.QUARANTINE, m.root / settings.quarantine_dir / "_x" / f.rel_path),
                    (JournalOp.UNDO_MOVE, m.root / "_Sorted" / "Other" / f.name),
                ):
                    reqs.append(ActionRequest(op=op, src=Path(f.abs_path), dst=dst, root=m.root,
                                              size=f.size, expected_mtime_ns=f.mtime_ns,
                                              bundle_members=members, ext_filter=flt,
                                              age_filter=af))
        assert len(reqs) > n_before

        cache = CachingProbe(real)
        blocked = 0
        age_codes_seen: set[str] = set()
        age_ok_moves = 0
        for r in reqs:
            want = evaluate(r, real, settings)
            got = evaluate(r, cache, settings)
            assert _verdict_key(got) == _verdict_key(want), (r.op, r.src)
            blocked += want.status.value == "blocked"
            codes = {f.code.value for f in want.findings}
            if r.age_filter.mode is AgeFilterMode.ON:
                age_codes_seen |= codes & {"AGE_OUT_OF_RANGE", "BUNDLE_PARTIAL_AGE"}
                if r.op is JournalOp.UNDO_MOVE:
                    assert not codes & {"AGE_OUT_OF_RANGE", "BUNDLE_PARTIAL_AGE"}
                elif not codes & {"AGE_OUT_OF_RANGE", "BUNDLE_PARTIAL_AGE"}:
                    age_ok_moves += 1
        # the comparison is only meaningful if the tree really produces a mix of verdicts
        assert 0 < blocked < len(reqs)
        assert "AGE_OUT_OF_RANGE" in age_codes_seen
        assert age_ok_moves > 0
        assert cache.hits > cache.misses
    conn.close()


def _build_downloads_tree(root: Path) -> None:
    root.mkdir()
    for i in range(40):
        for e in ("pdf", "xlsx", "jpeg", "docx"):
            (root / f"doc{i}.{e}").write_text(f"{i}{e}")
    for i in range(30):
        (root / f"tool{i}_setup.exe").write_text("x")
    (root / "gcapi.dll").write_text("x")
    (root / "desktop.ini").write_text("x")
    (root / "plain" / "inner").mkdir(parents=True)
    (root / "plain" / "a.pdf").write_text("x")
    (root / "plain" / "inner" / "b.pdf").write_text("x")
    app = root / "AcmeApp"
    (app / "sub" / "deeper").mkdir(parents=True)
    for n in ("AcmeApp.exe", "a.dll", "b.dll", "AcmeApp.ini", "data.dat", "note.pdf"):
        (app / n).write_text("x")
    (app / "sub" / "c.pdf").write_text("x")
    (app / "sub" / "deeper" / "d.pdf").write_text("x")
    (root / "Electron" / "locales").mkdir(parents=True)
    for n in ("App.exe", "ffmpeg.dll", "resources.pak", "icudtl.dat", "r.pdf"):
        (root / "Electron" / n).write_text("x")
    (root / "Installers" / "x.pdf").parent.mkdir()
    for i in range(12):  # installers-only folder with a stray dll: not an app folder
        (root / "Installers" / f"s{i}_setup.exe").write_text("x")
    (root / "Installers" / "x.pdf").write_text("x")
    (root / "Installers" / "stray.dll").write_text("x")


def test_caching_probe_matches_real_probe_on_downloads_like_tree(tmp_path):
    root = tmp_path / "dl"
    _build_downloads_tree(root)
    settings = Settings()
    flt = ExtFilter(ExtFilterMode.ALL)
    real = RoomyProbe()
    reqs: list[ActionRequest] = []
    for dirpath, _dirs, files in os.walk(root):
        for name in files:
            p = Path(dirpath) / name
            st = p.stat()
            rel = p.relative_to(root)
            for op, dst in (
                (JournalOp.MOVE, root / "_Sorted" / "Other" / name),
                (JournalOp.MOVE, root / "_Sorted" / "PDFs" / "new" / name),
                (JournalOp.MOVE, root / "AcmeApp" / "sub" / "moved" / name),
                (JournalOp.MOVE, root / "Electron" / name),
                (JournalOp.MOVE, root / "Installers" / ("moved_" + name)),
                (JournalOp.QUARANTINE, root / settings.quarantine_dir / "_x" / rel),
                (JournalOp.UNDO_MOVE, root / "_Sorted" / "Other" / name),
            ):
                reqs.append(ActionRequest(op=op, src=p, dst=dst, root=root, size=st.st_size,
                                          expected_mtime_ns=st.st_mtime_ns, bundle_members=(),
                                          ext_filter=flt, age_filter=AGE_FILTER_OFF))
    assert len(reqs) > 1000
    cache = CachingProbe(real)
    protected_src = clear_src = dest_blocked = dest_clear = 0
    for r in reqs:
        want = evaluate(r, real, settings)
        got = evaluate(r, cache, settings)
        assert _verdict_key(got) == _verdict_key(want), (r.op, r.src, r.dst)
        codes = {f.code.value for f in want.findings if f.severity == "block"}
        if r.op is JournalOp.MOVE:
            in_app = any(x in r.src.parts for x in ("AcmeApp", "Electron"))
            assert ("PROTECTED_LOCATION" in codes) == in_app, r.src
            protected_src += in_app
            clear_src += not in_app
            dst_app = any(x in r.dst.parts for x in ("AcmeApp", "Electron"))
            assert ("DEST_PROTECTED" in codes) == dst_app, r.dst
            dest_blocked += dst_app
            dest_clear += not dst_app
    assert protected_src and clear_src and dest_blocked and dest_clear
    assert cache.hits > cache.misses
