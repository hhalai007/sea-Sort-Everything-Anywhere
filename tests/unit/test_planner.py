"""Tests for planner/ (destinations, duplicates, proposals)."""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path

import pytest
from tests.helpers.tree import build_tree

from filesorter.classifier.base import FileDescriptor
from filesorter.classifier.rules_provider import RulesProvider
from filesorter.config import Settings
from filesorter.db import repo
from filesorter.db.connection import connect
from filesorter.fsutil.probe import RealFsProbe
from filesorter.models import (
    AGE_FILTER_OFF,
    Action,
    AgeFilter,
    AgeFilterMode,
    BundleKind,
    ExtFilter,
    ExtFilterMode,
    FileRecord,
    Suggestion,
    TimeField,
)
from filesorter.planner import proposals as proposals_mod
from filesorter.planner.destinations import DestinationAllocator, with_counter
from filesorter.planner.duplicates import find_duplicate_sets
from filesorter.planner.proposals import build_proposals
from filesorter.scanner.scanner import run_scan

ALL = ExtFilter(ExtFilterMode.ALL)


def allow(*exts: str) -> ExtFilter:
    return ExtFilter(ExtFilterMode.ALLOW, frozenset(exts))


class RoomyProbe(RealFsProbe):
    """Real probe with plenty of 'free space' so DISK_SPACE never depends on this machine."""

    def free_bytes(self, path: Path) -> int:
        return 10**15


class RecordingRules:
    """Wraps the rules provider and records every descriptor name it was given."""

    name = "rules"
    is_local = True

    def __init__(self) -> None:
        self.seen: list[str] = []
        self.last_run_report = {"provider_used": "rules", "warnings": ["w1"]}
        self._inner = RulesProvider()

    def classify(self, descriptors: list[FileDescriptor], taxonomy: list[str]):
        self.seen.extend(d.name for d in descriptors)
        return self._inner.classify(descriptors, taxonomy)


class Scripted:
    """Provider returning a fixed action for everything."""

    is_local = True

    def __init__(self, action: Action, conf: float = 0.95, source: str = "classifier:scripted"):
        self.name = "scripted"
        self._a, self._c, self._s = action, conf, source

    def classify(self, descriptors, taxonomy):
        return [Suggestion(d.id, "Documents", self._a, self._c, "scripted", self._s)
                for d in descriptors]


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


def plan(conn, root, spec, flt=ALL, classifier=None, settings=None):
    build_tree(root, spec)
    settings = settings or Settings()
    sid = run_scan(conn, root, settings, flt)
    clf = classifier or RulesProvider()
    res = build_proposals(conn, sid, settings, clf, RoomyProbe())
    props, _ = repo.list_proposals(conn, sid, page_size=1000)
    return sid, res, props


def by_name(props):
    return {p["file_name"]: p for p in props}


def test_basic_moves_and_fs_unchanged(conn, root):
    build_tree(root, {"a.pdf": "aaa", "pics/b.jpg": "bbbb", "n.txt": "cc"})
    before = snapshot(root)
    settings = Settings()
    sid = run_scan(conn, root, settings, ALL)
    res = build_proposals(conn, sid, settings, RulesProvider(), RoomyProbe())
    props, total = repo.list_proposals(conn, sid)
    p = by_name(props)
    assert total == 3 and res.proposals_created == 3
    assert p["a.pdf"]["action"] == "move"
    assert p["a.pdf"]["dest_rel_path"] == os.path.join("_Sorted", "PDFs", "a.pdf")
    assert p["b.jpg"]["dest_rel_path"] == os.path.join("_Sorted", "Images", "b.jpg")
    assert all(x["user_status"] == "pending" for x in props)
    assert snapshot(root) == before


def test_unique_destinations_across_plan_and_disk(conn, root):
    spec = {"a/x.pdf": "1", "b/x.pdf": "22", "c/x.pdf": "333", "_Sorted/PDFs/x.pdf": "zz"}
    _, _, props = plan(conn, root, spec)
    dests = [p["dest_rel_path"] for p in props if p["action"] == "move"]
    assert len(dests) == 3 and len({d.casefold() for d in dests}) == 3
    assert os.path.join("_Sorted", "PDFs", "x.pdf") not in dests  # exists on disk
    assert os.path.join("_Sorted", "PDFs", "x (1).pdf") in dests


def test_with_counter_keeps_last_suffix():
    assert with_counter("a.tar.gz", 1) == "a.tar (1).gz"
    assert with_counter(".bashrc", 2) == ".bashrc (2)"


def test_allocator_reserved_and_current(tmp_path):
    a = DestinationAllocator(tmp_path, RealFsProbe(), reserved=[os.path.join("D", "f.txt")])
    assert a.allocate_file(("D",), "f.txt") == ("D", "f (1).txt")
    assert a.allocate_file(("D",), "f.txt") == ("D", "f (2).txt")


def test_bundle_members_share_group_and_layout(conn, root):
    spec = {"X.html": "<h>", "X_files/a.css": "c", "X_files/img/b.png": "pp"}
    sid, _, props = plan(conn, root, spec)
    assert len(props) == 3
    assert len({p["group_key"] for p in props}) == 1
    assert all(p["action"] == "move" for p in props)
    p = by_name(props)
    base = os.path.join("_Sorted", "Code")
    assert p["X.html"]["dest_rel_path"] == os.path.join(base, "X.html")
    assert p["a.css"]["dest_rel_path"] == os.path.join(base, "X_files", "a.css")
    assert p["b.png"]["dest_rel_path"] == os.path.join(base, "X_files", "img", "b.png")


def test_bundle_collision_uses_shared_subfolder(conn, root):
    spec = {"X.html": "<h>", "X_files/a.css": "c", "_Sorted/Code/X.html": "old"}
    _, _, props = plan(conn, root, spec)
    dests = {p["file_name"]: Path(p["dest_rel_path"]) for p in props}
    assert dests["X.html"].parent.name == "X"
    assert dests["a.css"] == dests["X.html"].parent / "X_files" / "a.css"


def test_duplicates_one_keeper_rest_quarantine(conn, root):
    spec = {
        "a/one.pdf": "same-content",
        "b/two.pdf": "same-content",
        "c/three.pdf": "same-content",
        "d/other.pdf": "different!!!!",  # different size: never hashed
    }
    build_tree(root, spec)
    os.utime(root / "b" / "two.pdf", ns=(1_000_000_000, 1_000_000_000))  # oldest -> keeper
    sid = run_scan(conn, root, Settings(), ALL)
    res = build_proposals(conn, sid, Settings(), RulesProvider(), RoomyProbe())
    props, _ = repo.list_proposals(conn, sid)
    p = by_name(props)
    assert res.duplicate_sets == 1
    assert p["two.pdf"]["action"] == "move"
    assert p["one.pdf"]["action"] == "quarantine" and p["one.pdf"]["source"] == "duplicate"
    assert p["three.pdf"]["action"] == "quarantine"
    assert p["one.pdf"]["dest_rel_path"] is None
    files = {f.name: f for f in repo.list_files(conn, sid)}
    assert repo.get_file_sha256(conn, files["one.pdf"].id)
    assert repo.get_file_sha256(conn, files["other.pdf"].id) is None  # candidates only


def test_find_duplicate_sets_ignores_empty_files():
    def rec(i, size, mtime=0):
        return FileRecord(i, 1, f"f{i}", f"C:/f{i}", f"f{i}", "", size, mtime, 0, None, None,
                          False, None, True)

    sets = find_duplicate_sets([rec(1, 0), rec(2, 0)], lambda f: "h")
    assert sets == []


def test_protected_files_get_keep_only(conn, root):
    spec = {"proj/package.json": "{}", "proj/readme.txt": "hi", "free.pdf": "p"}
    sid, _, props = plan(conn, root, spec)
    files = {f.rel_path: f for f in repo.list_files(conn, sid)}
    prot = [f for f in files.values() if f.protected]
    assert prot, "scanner should record protected files for this tree"
    pnames = {f.name for f in prot}
    for p in props:
        if p["file_name"] in pnames:
            assert p["action"] == "keep" and "protected" in p["rationale"]
    assert by_name(props)["free.pdf"]["action"] == "move"


def test_filter_only_selected_files_classified_and_proposed(conn, root):
    spec = {"a.pdf": "1", "b.jpg": "22", "c.docx": "333", "d1.jpg": "same", "d2.jpg": "same"}
    clf = RecordingRules()
    sid, _, props = plan(conn, root, spec, flt=allow(".pdf"), classifier=clf)
    assert {p["file_name"] for p in props} == {"a.pdf"}
    assert clf.seen == ["a.pdf"]
    assert all(p["action"] != "quarantine" for p in props)  # no non-selected duplicates


def test_partial_bundle_selected_member_is_blocked(conn, root):
    spec = {"X.html": "<h>", "X_files/a.css": "c"}
    sid, _, props = plan(conn, root, spec, flt=allow(".html"))
    assert [p["file_name"] for p in props] == ["X.html"]
    p = props[0]
    assert p["guard_status"] == "blocked"
    assert "BUNDLE_PARTIAL_SELECTION" in {f["code"] for f in p["guard_findings"]}


def test_guard_receives_scan_filter_raw_dest_and_full_membership(conn, root, monkeypatch):
    seen = []
    real = proposals_mod.evaluate

    def spy(req, probe, settings):
        seen.append(req)
        return real(req, probe, settings)

    monkeypatch.setattr(proposals_mod, "evaluate", spy)
    flt = allow(".html")
    build_tree(root, {"X.html": "<h>", "X_files/a.css": "c"})
    sid = run_scan(conn, root, Settings(), flt)
    build_proposals(conn, sid, Settings(), RulesProvider(), RoomyProbe())
    assert len(seen) == 1
    req = seen[0]
    assert req.ext_filter == flt
    assert req.dst == root.joinpath("_Sorted", "Code", "X.html")
    assert {m.name for m in req.bundle_members} == {"X.html", "a.css"}


def test_ai_quarantine_and_keep_and_fallback_source(conn, root):
    _, _, props = plan(conn, root, {"a.txt": "x"}, classifier=Scripted(Action.QUARANTINE))
    assert props[0]["action"] == "quarantine" and props[0]["dest_rel_path"] is None
    assert props[0]["source"] == "classifier:scripted"


def test_fallback_count_and_report_collected(conn, root):
    clf = Scripted(Action.MOVE, source="classifier:rules(fallback:claude_cli:timeout)")
    clf.last_run_report = {"provider_used": "claude_cli", "fallback_count": 1, "warnings": ["w"]}
    _, res, props = plan(conn, root, {"a.txt": "x", "b.pdf": "yy"}, classifier=clf)
    assert res.fallback_count == 2
    assert res.provider_used == "claude_cli" and res.warnings == ["w"]
    assert res.classifier_report["fallback_count"] == 1
    assert res.to_dict()["fallback_count"] == 2


def test_already_in_right_place_is_keep(conn, root):
    build_tree(root, {"_Sorted/PDFs/a.pdf": "x", "z.txt": "q"})
    # Scan with a different sorted_dir so the _Sorted folder is walked, then plan with default.
    sid = run_scan(conn, root, Settings(sorted_dir="Elsewhere"), ALL)
    res = build_proposals(conn, sid, Settings(), RulesProvider(), RoomyProbe())
    props, _ = repo.list_proposals(conn, sid)
    pdf = by_name(props)["a.pdf"]
    assert pdf["action"] == "keep" and "right place" in pdf["rationale"]
    assert res.by_action["keep"] == 1


def test_replan_replaces_only_pending(conn, root):
    build_tree(root, {"a.pdf": "1", "b.pdf": "22", "c.txt": "333"})
    sid = run_scan(conn, root, Settings(), ALL)
    s = Settings()
    build_proposals(conn, sid, s, RulesProvider(), RoomyProbe())
    props, _ = repo.list_proposals(conn, sid)
    a = by_name(props)["a.pdf"]
    repo.update_proposal(conn, a["id"], user_status="approved")
    res = build_proposals(conn, sid, s, RulesProvider(), RoomyProbe())
    props2, total = repo.list_proposals(conn, sid)
    assert res.replaced_pending == 2 and res.proposals_created == 2
    assert total == 3
    assert [p["id"] for p in props2 if p["file_name"] == "a.pdf"] == [a["id"]]
    assert by_name(props2)["a.pdf"]["user_status"] == "approved"
    dests = [p["dest_rel_path"] for p in props2 if p["dest_rel_path"]]
    assert len({d.casefold() for d in dests}) == len(dests)


def test_guard_findings_json_stored(conn, root):
    _, _, props = plan(conn, root, {"a.pdf": "x"})
    p = props[0]
    assert p["guard_status"] in ("ok", "warn")
    json.dumps(p["guard_findings"])  # serialisable list of dicts
    assert all({"code", "severity", "message"} <= set(f) for f in p["guard_findings"])


def test_progress_callback(conn, root):
    build_tree(root, {"a.pdf": "1", "b.pdf": "22"})
    sid = run_scan(conn, root, Settings(), ALL)
    calls: list[tuple[int, int]] = []
    build_proposals(conn, sid, Settings(), RulesProvider(), RoomyProbe(),
                    progress_cb=lambda d, t: calls.append((d, t)))
    assert calls[-1] == (2, 2)


def test_unknown_scan_raises(conn):
    with pytest.raises(LookupError):
        build_proposals(conn, 999, Settings(), RulesProvider(), RoomyProbe())


# ---- performance / caching ---------------------------------------------------------------


def _flat_pdfs(root: Path, n: int) -> None:
    for i in range(n):
        (root / f"f{i:04d}.pdf").write_bytes(f"pdf {i}".encode())


class _Spy(RoomyProbe):
    def __init__(self) -> None:
        self.listdirs = 0
        self.root_listings = 0
        self.exists_calls = 0

    def listdir(self, path):
        self.listdirs += 1
        if os.path.basename(os.fspath(path)) == "root":
            self.root_listings += 1
        return super().listdir(path)

    def exists(self, path):
        self.exists_calls += 1
        return super().exists(path)


def test_flat_folder_listing_is_not_reread_per_file(conn, root):
    _flat_pdfs(root, 300)
    sid = run_scan(conn, root, Settings(), ALL)
    spy = _Spy()
    ticks: list[tuple[int, int]] = []
    res = build_proposals(conn, sid, Settings(), RulesProvider(), spy,
                          lambda d, t: ticks.append((d, t)))
    assert res.proposals_created == 300
    # the 300-entry scan root is listed once (not re-read for every file); only the
    # not-yet-existing destination folders are re-asked (FileNotFoundError is never cached)
    assert spy.root_listings == 1
    # progress is reported for every guarded proposal, ending at the total
    assert len(ticks) == 300 and ticks[-1] == (300, 300)
    assert [d for d, _ in ticks] == sorted(d for d, _ in ticks)


def _downloads_like(root: Path, n_docs: int, n_exe: int = 50) -> int:
    exts = ("pdf", "xlsx", "jpeg", "png", "docx", "zip", "txt", "csv")
    for i in range(n_docs):
        (root / f"doc{i:05d}.{exts[i % len(exts)]}").write_bytes(f"d{i}".encode())
    for i in range(n_exe):
        (root / f"prog{i:03d}_setup.exe").write_bytes(f"e{i}".encode())
    (root / "gcapi.dll").write_bytes(b"dll")
    return n_docs + n_exe + 1


class _ListingSpy(_Spy):
    def __init__(self) -> None:
        super().__init__()
        self.seen: list[tuple[str, ...]] = []

    def listdir(self, path):
        names = super().listdir(path)
        self.seen.append(tuple(names))
        return names


def _plan_downloads_like(conn, root, n_docs):
    from filesorter.scanner import appfolder

    total = _downloads_like(root, n_docs)
    sid = run_scan(conn, root, Settings(), ALL)
    assert len(repo.list_files(conn, sid)) == total  # the root is NOT flagged as an app folder
    spy = _ListingSpy()
    appfolder._evaluate.cache_clear()
    t0 = time.perf_counter()
    res = build_proposals(conn, sid, Settings(), RulesProvider(), spy)
    elapsed = time.perf_counter() - t0
    return total, res, spy, appfolder._evaluate.cache_info(), elapsed


def test_downloads_like_flat_root_plans_with_one_evaluation_per_listing(conn, root):
    total, res, spy, info, elapsed = _plan_downloads_like(conn, root, 2000)
    assert res.proposals_created == total
    assert spy.root_listings == 1
    distinct = len(set(spy.seen))
    # the app predicate worker runs at most once per distinct listing the guard sees
    # (+1: the reduced empty listing that CachingProbe hands back for unprotected dirs)
    assert info.misses <= distinct + 1, (info, distinct)
    assert info.hits + info.misses < total  # not evaluated per file
    assert elapsed < 15
    props, _ = repo.list_proposals(conn, 1, page_size=100000)
    assert not any(p["guard_status"] == "blocked" for p in props)


def test_downloads_like_4000_files_plans_fast(conn, root):
    total, res, spy, info, elapsed = _plan_downloads_like(conn, root, 4000)
    assert res.proposals_created == total
    assert spy.root_listings == 1
    assert info.misses <= len(set(spy.seen)) + 1
    assert elapsed < 15, elapsed


def test_destinations_stay_unique_and_existing_files_survive(conn, root):
    for d in ("a", "b", "c"):
        (root / d).mkdir()
        for i in range(30):
            (root / d / f"same{i}.pdf").write_bytes(f"{d}{i}".encode())
    dest = root / "_Sorted" / "Documents" / "pdf"
    dest.mkdir(parents=True)
    (dest / "same0.pdf").write_bytes(b"already there")
    before = snapshot(root)
    sid = run_scan(conn, root, Settings(), ALL)
    build_proposals(conn, sid, Settings(), Scripted(Action.MOVE), RoomyProbe())
    rows = [r for r in conn.execute("SELECT dest_rel_path, action, guard_status FROM proposals")
            if r["action"] == "move"]
    dests = [os.path.normcase(r["dest_rel_path"]) for r in rows]
    assert len(dests) == len(set(dests)) and len(dests) >= 90
    assert all(not (root / r["dest_rel_path"]).exists() for r in rows)  # nothing overwritten
    assert snapshot(root) == before  # planning is read-only


# ---- age / date filter (plan 05, B2) ---------------------------------------------------------

DAY_NS = 86_400 * 10**9
REF_NS = 1_800_000_000 * 10**9
AGE_ON = AgeFilter(AgeFilterMode.ON, TimeField.MODIFIED, None, REF_NS - 90 * DAY_NS, REF_NS)
OLD_NS = REF_NS - 400 * DAY_NS
NEW_NS = REF_NS - 2 * DAY_NS


def forge_scan(conn, root, files, age=AGE_ON, flt=ALL):
    """files: (rel, content, mtime_ns). Real files on disk; DB rows inserted directly."""
    sid = repo.create_scan(conn, str(root), flt, age_filter=age)
    rows = []
    for rel, content, mt in files:
        p = root / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text(content)
        os.utime(p, ns=(mt, mt))
        rows.append(repo.NewFile(rel, str(p), p.name, p.suffix.lower(), len(content.encode()),
                                 mt, 0, selected=True))
    repo.insert_files(conn, sid, rows)
    return sid


def run_plan(conn, sid, clf=None):
    res = build_proposals(conn, sid, Settings(), clf or RulesProvider(), RoomyProbe())
    props, _ = repo.list_proposals(conn, sid, page_size=1000)
    return res, props


def test_age_forged_selected_out_of_range_row_gets_no_proposal(conn, root):
    sid = forge_scan(conn, root, [("old.pdf", "o", OLD_NS), ("new.pdf", "nn", NEW_NS)])
    clf = RecordingRules()
    res, props = run_plan(conn, sid, clf)
    assert [p["file_name"] for p in props] == ["old.pdf"]
    assert clf.seen == ["old.pdf"]
    assert res.skipped_age == 1 and res.to_dict()["skipped_age"] == 1


def test_age_future_unknown_and_zero_mtime_rows_skipped(conn, root):
    sid = forge_scan(conn, root, [("f.pdf", "1", REF_NS + DAY_NS), ("z.pdf", "22", 0),
                                  ("ok.pdf", "333", OLD_NS)])
    res, props = run_plan(conn, sid)
    assert [p["file_name"] for p in props] == ["ok.pdf"] and res.skipped_age == 2


def test_age_off_skips_nothing(conn, root):
    sid = forge_scan(conn, root, [("old.pdf", "o", OLD_NS), ("new.pdf", "nn", NEW_NS)],
                     age=AGE_FILTER_OFF)
    res, props = run_plan(conn, sid)
    assert {p["file_name"] for p in props} == {"old.pdf", "new.pdf"} and res.skipped_age == 0


def test_age_duplicate_with_out_of_range_twin_gives_no_duplicate_proposal(conn, root):
    sid = forge_scan(conn, root, [("dupA.pdf", "same", OLD_NS), ("dupB.pdf", "same", NEW_NS)])
    res, props = run_plan(conn, sid)
    assert res.duplicate_sets == 0 and res.skipped_age == 1
    assert all(p["source"] != "duplicate" for p in props)
    assert {p["file_name"] for p in props} == {"dupA.pdf"}
    assert all(p["action"] != "quarantine" for p in props)


def test_age_three_eligible_copies_keeper_is_oldest(conn, root):
    sid = forge_scan(conn, root, [("a/one.pdf", "same", OLD_NS + 2 * DAY_NS),
                                  ("b/two.pdf", "same", OLD_NS),
                                  ("c/three.pdf", "same", OLD_NS + DAY_NS),
                                  ("d/new.pdf", "same", NEW_NS)])
    res, props = run_plan(conn, sid)
    p = by_name(props)
    assert res.duplicate_sets == 1 and "new.pdf" not in p
    assert p["two.pdf"]["action"] == "move"
    assert p["one.pdf"]["action"] == "quarantine" and p["one.pdf"]["source"] == "duplicate"
    assert p["three.pdf"]["action"] == "quarantine"


def test_age_preview_requests_carry_scan_age_filter(conn, root, monkeypatch):
    seen = []
    real = proposals_mod.evaluate

    def spy(req, probe, settings):
        seen.append(req)
        return real(req, probe, settings)

    monkeypatch.setattr(proposals_mod, "evaluate", spy)
    sid = forge_scan(conn, root, [("old.pdf", "o", OLD_NS)])
    run_plan(conn, sid)
    assert len(seen) == 1 and seen[0].age_filter == AGE_ON
    assert seen[0].age_filter == repo.get_scan_age_filter(conn, sid)


def test_age_partial_bundle_forged_out_of_range_member_not_classified(conn, root):
    sid = forge_scan(conn, root, [("X.html", "<h>", OLD_NS), ("X_files/a.css", "c", NEW_NS)])
    files = {f.name: f for f in repo.list_files(conn, sid)}
    bid = repo.insert_bundle(conn, sid, BundleKind.HTML_ASSETS, "X.html", True)
    repo.set_file_bundle(conn, files["X.html"].id, bid)
    repo.set_file_bundle(conn, files["a.css"].id, bid)
    clf = RecordingRules()
    res, props = run_plan(conn, sid, clf)
    assert {p["file_name"] for p in props} == {"X.html"} and res.skipped_age == 1
    assert clf.seen == ["X.html"]
