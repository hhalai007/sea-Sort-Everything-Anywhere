"""Unit tests for the guard rules using a fake probe (no filesystem access), plus roots."""

from __future__ import annotations

import os
import time
from dataclasses import dataclass, field, replace
from pathlib import Path

import pytest

from filesorter.config import Settings
from filesorter.errors import RootRefused
from filesorter.guard import evaluate
from filesorter.guard import rules as R
from filesorter.guard.roots import check_scan_root, validate_scan_root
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

ROOT = Path("C:/fsroot")
NOW = time.time_ns()
OLD = NOW - 3 * 24 * 3600 * 10**9


@dataclass
class FakeStat:
    st_size: int
    st_mtime_ns: int


@dataclass
class FakeProbe:
    files: dict = field(default_factory=dict)  # Path -> (size, mtime_ns, attrs)
    dirs: dict = field(default_factory=dict)  # Path -> list[str]
    locked: set = field(default_factory=set)
    owner: set = field(default_factory=set)
    reparse: set = field(default_factory=set)
    outside: set = field(default_factory=set)
    free: int = 500 * 1024**3
    total: int = 1000 * 1024**3
    long_ok: bool = False
    boom: bool = False

    def _k(self, p):
        return Path(os.path.normcase(os.path.abspath(p)))

    def exists(self, path):
        k = self._k(path)
        return k in {self._k(f) for f in self.files} or k in {self._k(d) for d in self.dirs}

    def stat(self, path):
        for f, (size, mt, _a) in self.files.items():
            if self._k(f) == self._k(path):
                return FakeStat(size, mt)
        raise FileNotFoundError(str(path))

    def attributes(self, path):
        if self.boom:
            raise PermissionError("denied")
        for f, (_s, _m, a) in self.files.items():
            if self._k(f) == self._k(path):
                return a
        raise FileNotFoundError(str(path))

    def is_locked(self, path):
        return self._k(path) in {self._k(p) for p in self.locked}

    def office_owner_file_exists(self, path):
        return self._k(path) in {self._k(p) for p in self.owner}

    def free_bytes(self, path):
        return self.free

    def total_bytes(self, path):
        return self.total

    def volume_id(self, path):
        return 1

    def has_reparse_ancestor(self, path, root):
        k = self._k(path)
        return any(k == self._k(r) or self._k(r) in k.parents for r in self.reparse)

    def is_within(self, child, root):
        if self._k(child) in {self._k(o) for o in self.outside}:
            return False
        if ".." in Path(child).parts:
            return False
        c, r = self._k(child), self._k(root)
        return c == r or r in c.parents

    def long_paths_enabled(self):
        return self.long_ok

    def listdir(self, path):
        k = self._k(path)
        for d, names in self.dirs.items():
            if self._k(d) == k:
                return list(names)
        raise FileNotFoundError(str(path))


SRC = ROOT / "in" / "a.pdf"
DST = ROOT / "_Sorted" / "PDFs" / "a.pdf"
PDF_ONLY = ExtFilter(ExtFilterMode.ALLOW, frozenset({".pdf"}))


def make_probe(**kw) -> FakeProbe:
    p = FakeProbe(files={SRC: (100, OLD, 0x80)}, dirs={ROOT: ["in"], ROOT / "in": ["a.pdf"]})
    for k, v in kw.items():
        setattr(p, k, v)
    return p


def make_req(**kw) -> ActionRequest:
    base = dict(
        op=JournalOp.MOVE,
        src=SRC,
        dst=DST,
        root=ROOT,
        size=100,
        expected_mtime_ns=OLD,
        bundle_members=(),
        ext_filter=PDF_ONLY,
        age_filter=AGE_FILTER_OFF,
    )
    base.update(kw)
    return ActionRequest(**base)


@pytest.fixture
def settings():
    return Settings()


def codes(v, sev=None):
    return {f.code for f in v.findings if sev is None or f.severity == sev}


def test_clean_request_is_ok(settings):
    v = evaluate(make_req(), make_probe(), settings)
    assert v.status is GuardStatus.OK and v.allowed and v.findings == ()


def test_actionrequest_requires_ext_filter():
    with pytest.raises(TypeError):
        ActionRequest(  # type: ignore[call-arg]
            op=JournalOp.MOVE,
            src=SRC,
            dst=DST,
            root=ROOT,
            size=1,
            expected_mtime_ns=1,
            bundle_members=(),
            age_filter=AGE_FILTER_OFF,
        )


# ---- one positive and one negative case per code -----------------------------------------


def test_outside_root(settings):
    req = make_req(dst=Path("C:/elsewhere/a.pdf"))
    assert GuardCode.OUTSIDE_ROOT in codes(evaluate(req, make_probe(), settings), "block")
    req2 = make_req(dst=ROOT / "x" / ".." / ".." / "a.pdf")
    assert GuardCode.OUTSIDE_ROOT in codes(evaluate(req2, make_probe(), settings))
    assert R.outside_root(make_req(), make_probe(), settings) is None


def test_purge_confined_to_quarantine(settings):
    q = ROOT / settings.quarantine_dir / "1" / "a.pdf"
    ok = make_req(op=JournalOp.PURGE, src=q, dst=None)
    assert R.outside_root(ok, make_probe(), settings) is None
    bad = make_req(op=JournalOp.PURGE, src=SRC, dst=None)
    assert R.outside_root(bad, make_probe(), settings).code is GuardCode.OUTSIDE_ROOT


def test_reparse_point(settings):
    p = make_probe(reparse={ROOT / "in"})
    assert GuardCode.REPARSE_POINT in codes(evaluate(make_req(), p, settings), "block")
    assert R.reparse_point(make_req(), make_probe(), settings) is None


def test_locked_and_owner_file(settings):
    assert R.locked(make_req(), make_probe(locked={SRC}), settings).code is GuardCode.LOCKED
    assert R.locked(make_req(), make_probe(owner={SRC}), settings).code is GuardCode.LOCKED
    assert R.locked(make_req(), make_probe(), settings) is None


def test_system_file_hidden_and_block_hidden(settings):
    sysf = make_probe(files={SRC: (100, OLD, 0x4)})
    assert R.system_file(make_req(), sysf, settings).severity == "block"
    hid = make_probe(files={SRC: (100, OLD, 0x2)})
    f = R.system_file(make_req(), hid, settings)
    assert f.code is GuardCode.SYSTEM_FILE and f.severity == "warn"
    s2 = Settings(block_hidden=True)
    assert R.system_file(make_req(), hid, s2).severity == "block"
    assert R.system_file(make_req(), make_probe(), settings) is None
    assert R.system_file(make_req(), make_probe(boom=True), settings).severity == "block"


def test_protected_location_names_and_markers(settings):
    src = ROOT / "node_modules" / "a.pdf"
    p = make_probe(
        files={src: (100, OLD, 0x80)},
        dirs={ROOT: ["node_modules"], ROOT / "node_modules": ["a.pdf"]},
    )
    f = R.protected_location(make_req(src=src), p, settings)
    assert f.code is GuardCode.PROTECTED_LOCATION
    # project marker in an ancestor
    p2 = make_probe(dirs={ROOT: ["in"], ROOT / "in": ["a.pdf", "package.json"]})
    assert R.protected_location(make_req(), p2, settings).code is GuardCode.PROTECTED_LOCATION
    # extra names from settings
    s = Settings(extra_protected_names=["in"])
    assert R.protected_location(make_req(), make_probe(), s) is not None
    assert R.protected_location(make_req(), make_probe(), settings) is None


def test_protected_location_fails_closed_on_listing_error(settings):
    p = make_probe(dirs={ROOT: ["in"]})  # ROOT/in listing missing
    assert R.protected_location(make_req(), p, settings).severity == "block"


def test_cloud_placeholder(settings):
    for bit in (0x1000, 0x40000, 0x400000):
        p = make_probe(files={SRC: (100, OLD, bit)})
        assert R.cloud_placeholder(make_req(), p, settings).code is GuardCode.CLOUD_PLACEHOLDER
    assert R.cloud_placeholder(make_req(), make_probe(), settings) is None


def test_dest_exists(settings):
    p = make_probe()
    p.files[DST] = (1, OLD, 0x80)
    assert R.dest_exists(make_req(), p, settings).code is GuardCode.DEST_EXISTS
    assert R.dest_exists(make_req(), make_probe(), settings) is None


def test_disk_space(settings):
    p = make_probe(free=500 * 1024**2)
    assert R.disk_space(make_req(), p, settings).code is GuardCode.DISK_SPACE
    # 5% of volume dominates for big volumes: 1000 GiB total -> 50 GiB reserve
    p2 = make_probe(free=40 * 1024**3)
    assert R.disk_space(make_req(), p2, settings).code is GuardCode.DISK_SPACE
    assert R.disk_space(make_req(), make_probe(), settings) is None


def test_path_too_long(settings):
    long_dst = ROOT / ("d" * 100) / ("e" * 100) / ("f" * 60) / "a.pdf"
    assert (
        R.path_too_long(make_req(dst=long_dst), make_probe(), settings).code
        is GuardCode.PATH_TOO_LONG
    )
    assert R.path_too_long(make_req(), make_probe(), settings) is None
    # registry alone does not lift the limit; the setting must allow it too
    assert R.path_too_long(make_req(dst=long_dst), make_probe(long_ok=True), settings) is not None


def _dst_of_len(n: int) -> Path:
    base = ROOT / "x"
    fill = n - len(str(base)) - 1  # one separator before the file name
    return base / ("f" * fill)


@pytest.mark.parametrize("op", [JournalOp.UNDO_MOVE, JournalOp.RESTORE])
def test_path_too_long_return_ops_use_hard_limit(settings, op):
    dst = _dst_of_len(300)
    assert len(str(dst)) == 300
    assert R.path_too_long(make_req(op=op, dst=dst), make_probe(), settings) is None
    v = evaluate(make_req(op=op, dst=dst), make_probe(), settings)
    assert GuardCode.PATH_TOO_LONG not in codes(v)
    too_long = _dst_of_len(32_001)
    f = R.path_too_long(make_req(op=op, dst=too_long), make_probe(), settings)
    assert f is not None and f.code is GuardCode.PATH_TOO_LONG and f.severity == "block"
    assert R.path_too_long(make_req(op=op, dst=_dst_of_len(32_000)), make_probe(), settings) is None


@pytest.mark.parametrize("op", [JournalOp.MOVE, JournalOp.QUARANTINE])
def test_path_too_long_forward_ops_still_blocked(settings, op):
    f = R.path_too_long(make_req(op=op, dst=_dst_of_len(300)), make_probe(), settings)
    assert f is not None and f.code is GuardCode.PATH_TOO_LONG


def test_path_too_long_long_source_short_destination_not_blocked(settings):
    long_src = _dst_of_len(300)
    probe = make_probe(files={long_src: (100, OLD, 0x80)})
    assert R.path_too_long(make_req(src=long_src), probe, settings) is None


def test_path_too_long_return_ops_ignore_settings(settings):
    s = Settings(max_path=100, allow_long_paths=False)
    for op in (JournalOp.UNDO_MOVE, JournalOp.RESTORE):
        assert R.path_too_long(make_req(op=op, dst=_dst_of_len(300)), make_probe(), s) is None


def test_path_too_long_long_paths_enabled_allows_forward(settings):
    long_dst = ROOT / ("d" * 100) / ("e" * 100) / ("f" * 60) / "a.pdf"
    s = Settings(allow_long_paths=True)
    assert R.path_too_long(make_req(dst=long_dst), make_probe(long_ok=True), s) is None


@pytest.mark.parametrize(
    "name",
    ["CON", "con.txt", "NUL.pdf", "COM1.pdf", "a?.pdf", "a.pdf.", "a.pdf ", 'a"b.pdf'],
)
def test_illegal_name(settings, name):
    dst = ROOT / "_Sorted" / name
    f = R.illegal_name(make_req(dst=dst), make_probe(), settings)
    assert f is not None and f.code is GuardCode.ILLEGAL_NAME


def test_illegal_name_component_and_ok(settings):
    f = R.illegal_name(make_req(dst=ROOT / "AUX" / "a.pdf"), make_probe(), settings)
    assert f is not None
    assert R.illegal_name(make_req(), make_probe(), settings) is None


def test_bundle_break(settings):
    html = ROOT / "in" / "p.html"
    png = ROOT / "in" / "p_files" / "x.png"
    members = (html, png)
    files = {html: (100, OLD, 0x80), png: (5, OLD, 0x80)}
    p = make_probe(files=files)
    req = make_req(src=html, dst=ROOT / "_Sorted" / "p.html", bundle_members=members)
    assert R.bundle_break(req, p, settings) is None
    # src not among the members
    bad = make_req(bundle_members=members)
    assert R.bundle_break(bad, p, settings).code is GuardCode.BUNDLE_BREAK
    # missing member
    p2 = make_probe(files={html: (100, OLD, 0x80)})
    assert R.bundle_break(req, p2, settings).code is GuardCode.BUNDLE_BREAK
    # member destination clash
    p3 = make_probe(files={**files, ROOT / "_Sorted" / "p_files" / "x.png": (1, OLD, 0x80)})
    assert R.bundle_break(req, p3, settings).code is GuardCode.BUNDLE_BREAK
    # no bundle: nothing to check
    assert R.bundle_break(make_req(), make_probe(), settings) is None


def test_changed_since_scan(settings):
    assert R.changed_since_scan(make_req(), make_probe(), settings) is None
    assert (
        R.changed_since_scan(make_req(size=101), make_probe(), settings).code
        is GuardCode.CHANGED_SINCE_SCAN
    )
    assert (
        R.changed_since_scan(make_req(expected_mtime_ns=OLD + 1), make_probe(), settings)
        is not None
    )
    assert R.changed_since_scan(make_req(), make_probe(files={}), settings) is not None


def test_recently_modified_warn_then_block(settings):
    p = make_probe(files={SRC: (100, NOW - 60 * 10**9, 0x80)})
    req = make_req(expected_mtime_ns=NOW - 60 * 10**9)
    f = R.recently_modified(req, p, settings)
    assert f.code is GuardCode.RECENTLY_MODIFIED and f.severity == "warn"
    assert R.recently_modified(req, p, Settings(block_recent=True)).severity == "block"
    assert R.recently_modified(make_req(), make_probe(), settings) is None
    assert R.recently_modified(req, p, Settings(recent_minutes=0)) is None


def test_same_path(settings):
    f = R.same_path(make_req(dst=ROOT / "IN" / "A.PDF"), make_probe(), settings)
    assert f is not None and f.code is GuardCode.SAME_PATH
    assert R.same_path(make_req(), make_probe(), settings) is None


def test_dest_protected_quarantine_and_names(settings):
    q = ROOT / settings.quarantine_dir / "x" / "a.pdf"
    f = R.dest_protected(make_req(dst=q), make_probe(), settings)
    assert f.code is GuardCode.DEST_PROTECTED
    f2 = R.dest_protected(make_req(dst=ROOT / ".git" / "a.pdf"), make_probe(), settings)
    assert f2.code is GuardCode.DEST_PROTECTED
    assert R.dest_protected(make_req(), make_probe(), settings) is None  # missing dest dirs ok
    # a quarantine op may land in the quarantine folder
    assert (
        R.dest_protected(make_req(op=JournalOp.QUARANTINE, dst=q), make_probe(), settings) is None
    )


def test_read_only_warn(settings):
    p = make_probe(files={SRC: (100, OLD, 0x1)})
    f = R.read_only(make_req(), p, settings)
    assert f.code is GuardCode.READ_ONLY and f.severity == "warn"
    assert evaluate(make_req(), p, settings).status is GuardStatus.WARN
    assert R.read_only(make_req(), make_probe(), settings) is None


# ---- v2 rules ------------------------------------------------------------------------------


def test_extension_not_selected_and_op_scoping(settings):
    jpg = ROOT / "in" / "b.jpg"
    p = make_probe(files={jpg: (100, OLD, 0x80)}, dirs={ROOT: ["in"], ROOT / "in": ["b.jpg"]})
    req = make_req(src=jpg, dst=ROOT / "_Sorted" / "b.jpg")
    v = evaluate(req, p, settings)
    assert GuardCode.EXTENSION_NOT_SELECTED in codes(v, "block")
    for op in (JournalOp.UNDO_MOVE, JournalOp.RESTORE):
        v2 = evaluate(replace(req, op=op), p, settings)
        assert GuardCode.EXTENSION_NOT_SELECTED not in codes(v2)
        assert v2.allowed
    q = evaluate(replace(req, op=JournalOp.QUARANTINE), p, settings)
    assert GuardCode.EXTENSION_NOT_SELECTED in codes(q, "block")
    # uppercase and mode=all
    up = make_req(src=ROOT / "in" / "A.PDF", dst=ROOT / "_Sorted" / "A.pdf")
    assert R.extension_not_selected(up, make_probe(), settings) is None
    allf = replace(req, ext_filter=ExtFilter(ExtFilterMode.ALL))
    assert R.extension_not_selected(allf, p, settings) is None


def test_bundle_partial_selection(settings):
    html = ROOT / "in" / "p.html"
    png = ROOT / "in" / "p_files" / "x.png"
    files = {html: (100, OLD, 0x80), png: (5, OLD, 0x80)}
    p = make_probe(
        files=files,
        dirs={ROOT: ["in"], ROOT / "in": ["p.html", "p_files"], ROOT / "in" / "p_files": ["x.png"]},
    )
    only_html = ExtFilter(ExtFilterMode.ALLOW, frozenset({".html"}))
    both = ExtFilter(ExtFilterMode.ALLOW, frozenset({".html", ".png"}))
    base = make_req(src=html, dst=ROOT / "_Sorted" / "p.html", bundle_members=(html, png))
    v = evaluate(replace(base, ext_filter=only_html), p, settings)
    assert GuardCode.BUNDLE_PARTIAL_SELECTION in codes(v, "block")
    assert GuardCode.EXTENSION_NOT_SELECTED not in codes(v)
    v2 = evaluate(replace(base, ext_filter=both), p, settings)
    assert v2.status is GuardStatus.OK
    # not applied to undo
    v3 = evaluate(replace(base, ext_filter=only_html, op=JournalOp.UNDO_MOVE), p, settings)
    assert GuardCode.BUNDLE_PARTIAL_SELECTION not in codes(v3)


def test_extension_changed(settings):
    f = R.extension_changed(make_req(dst=ROOT / "_Sorted" / "a.exe"), make_probe(), settings)
    assert f.code is GuardCode.EXTENSION_CHANGED
    assert (
        R.extension_changed(make_req(dst=ROOT / "_Sorted" / "a.PDF"), make_probe(), settings)
        is None
    )
    v = evaluate(
        replace(make_req(dst=ROOT / "_Sorted" / "a.exe"), op=JournalOp.UNDO_MOVE),
        make_probe(),
        settings,
    )
    assert GuardCode.EXTENSION_CHANGED not in codes(v)
    # extensionless to extensionless and dotfile behaviour
    assert (
        R.extension_changed(
            make_req(src=ROOT / "in" / "README", dst=ROOT / "_Sorted" / "README"),
            make_probe(),
            settings,
        )
        is None
    )


# ---- age / date filter rules ------------------------------------------------------------------

DAY = 24 * 3600 * 10**9
REF = 1_800_000_000 * 10**9  # fixed scan reference (never the clock)
AGE_OLDER_30 = AgeFilter(AgeFilterMode.ON, TimeField.MODIFIED, None, REF - 30 * DAY, REF)
AGE_CREATED = AgeFilter(AgeFilterMode.ON, TimeField.CREATED, None, REF - 30 * DAY, REF)
# (positional: mode, time_field, lo_ns, hi_ns, reference_ns) -> "older than 30 days" = hi bound
AGE_OLD_TS = REF - 100 * DAY
AGE_NEW_TS = REF - 2 * DAY
AGE_CODES = {GuardCode.AGE_OUT_OF_RANGE, GuardCode.BUNDLE_PARTIAL_AGE}


@dataclass
class BirthStat:
    st_size: int
    st_mtime_ns: int
    st_birthtime_ns: int


class BirthProbe(FakeProbe):
    """FakeProbe whose stat results carry a birth time (``births``: normalised Path -> ns)."""

    births: dict = None  # type: ignore[assignment]

    def stat(self, path):
        st = super().stat(path)
        return BirthStat(st.st_size, st.st_mtime_ns, self.births[self._k(path)])


def age_req(age, ts=AGE_OLD_TS, **kw):
    return make_req(age_filter=age, expected_mtime_ns=ts, **kw), make_probe(
        files={SRC: (100, ts, 0x80)}
    )


def test_age_in_range_no_finding(settings):
    req, p = age_req(AGE_OLDER_30)
    assert R.age_out_of_range(req, p, settings) is None
    assert R.bundle_partial_age(req, p, settings) is None
    assert evaluate(req, p, settings).status is GuardStatus.OK


def test_age_out_of_range_blocks_move_and_quarantine(settings):
    req, p = age_req(AGE_OLDER_30, ts=AGE_NEW_TS)
    for op in (JournalOp.MOVE, JournalOp.QUARANTINE):
        v = evaluate(replace(req, op=op), p, settings)
        assert GuardCode.AGE_OUT_OF_RANGE in codes(v, "block") and not v.allowed
    f = R.age_out_of_range(req, p, settings)
    assert f.severity == "block" and "modified" in f.message and "reference" in f.message


@pytest.mark.parametrize("ts", [0, -5, REF + 1, REF, REF - 30 * DAY])
def test_age_edges_fail_closed(settings, ts):
    # "older than 30d": hi is exclusive, so exactly 30d old is out; zero/negative/future too
    req, p = age_req(AGE_OLDER_30, ts=ts)
    f = R.age_out_of_range(req, p, settings)
    assert f is not None and f.code is GuardCode.AGE_OUT_OF_RANGE


def test_age_hi_exclusive_edge_and_lo_inclusive(settings):
    req, p = age_req(AGE_OLDER_30, ts=REF - 30 * DAY - 1)
    assert R.age_out_of_range(req, p, settings) is None
    newer = AgeFilter(AgeFilterMode.ON, TimeField.MODIFIED, REF - 30 * DAY, None, REF)
    req, p = age_req(newer, ts=REF - 30 * DAY)
    assert R.age_out_of_range(req, p, settings) is None
    req, p = age_req(newer, ts=REF - 30 * DAY - 1)
    assert R.age_out_of_range(req, p, settings) is not None
    req, p = age_req(newer, ts=REF + 1)  # future vs the scan reference
    assert R.age_out_of_range(req, p, settings) is not None


def test_age_stat_error_blocks(settings):
    req = make_req(age_filter=AGE_OLDER_30)
    f = R.age_out_of_range(req, make_probe(files={}), settings)  # stat -> FileNotFoundError
    assert f is not None and f.code is GuardCode.AGE_OUT_OF_RANGE


def test_age_off_no_finding(settings):
    req, p = age_req(AGE_FILTER_OFF, ts=0)
    assert R.age_out_of_range(req, p, settings) is None
    assert R.bundle_partial_age(req, p, settings) is None
    assert not codes(evaluate(req, p, settings)) & AGE_CODES


@pytest.mark.parametrize("op", [JournalOp.UNDO_MOVE, JournalOp.RESTORE, JournalOp.PURGE])
def test_age_rules_never_apply_to_undo_restore_purge(settings, op):
    req, p = age_req(AGE_OLDER_30, ts=AGE_NEW_TS)
    req = replace(req, op=op)
    assert R.age_out_of_range(req, p, settings) is None
    assert R.bundle_partial_age(req, p, settings) is None
    assert not codes(evaluate(req, p, settings)) & AGE_CODES
    assert not any(c in AGE_CODES for c, ops, _ in R.RULES if op in ops)


def test_age_created_mode(settings):
    p = BirthProbe(
        files={SRC: (100, AGE_NEW_TS, 0x80)}, dirs={ROOT: ["in"], ROOT / "in": ["a.pdf"]}
    )
    req = make_req(age_filter=AGE_CREATED, expected_mtime_ns=AGE_NEW_TS)
    p.births = {p._k(SRC): AGE_OLD_TS}
    assert R.age_out_of_range(req, p, settings) is None  # old birth, new mtime -> allowed
    p.births = {p._k(SRC): AGE_NEW_TS}
    assert R.age_out_of_range(req, p, settings).code is GuardCode.AGE_OUT_OF_RANGE


def test_age_created_mode_without_birth_time_blocks(settings, monkeypatch):
    monkeypatch.setattr("filesorter.agefilter.sys.platform", "linux")
    req, p = age_req(AGE_CREATED)  # FakeStat has no birth time and no ctime
    f = R.age_out_of_range(req, p, settings)
    assert f is not None and f.code is GuardCode.AGE_OUT_OF_RANGE


def _bundle_setup(member_ts):
    html = ROOT / "in" / "p.html"
    png = ROOT / "in" / "p_files" / "x.png"
    files = {html: (100, AGE_OLD_TS, 0x80)}
    if member_ts is not None:
        files[png] = (5, member_ts, 0x80)
    p = make_probe(
        files=files,
        dirs={ROOT: ["in"], ROOT / "in": ["p.html", "p_files"], ROOT / "in" / "p_files": ["x.png"]},
    )
    req = make_req(
        src=html,
        dst=ROOT / "_Sorted" / "p.html",
        ext_filter=ExtFilter(ExtFilterMode.ALL),
        bundle_members=(html, png),
        age_filter=AGE_OLDER_30,
        expected_mtime_ns=AGE_OLD_TS,
    )
    return req, p


def test_bundle_partial_age(settings):
    req, p = _bundle_setup(AGE_OLD_TS)
    assert R.bundle_partial_age(req, p, settings) is None
    assert evaluate(req, p, settings).status is GuardStatus.OK
    req, p = _bundle_setup(AGE_NEW_TS)
    f = R.bundle_partial_age(req, p, settings)
    assert f.code is GuardCode.BUNDLE_PARTIAL_AGE and f.severity == "block"
    v = evaluate(req, p, settings)
    assert GuardCode.BUNDLE_PARTIAL_AGE in codes(v, "block")
    assert GuardCode.AGE_OUT_OF_RANGE not in codes(v)
    q = evaluate(replace(req, op=JournalOp.QUARANTINE), p, settings)
    assert GuardCode.BUNDLE_PARTIAL_AGE in codes(q, "block")
    u = evaluate(replace(req, op=JournalOp.UNDO_MOVE), p, settings)
    assert GuardCode.BUNDLE_PARTIAL_AGE not in codes(u)


def test_bundle_partial_age_unstatable_member(settings):
    req, p = _bundle_setup(None)  # member listed but cannot be stat'ed
    f = R.bundle_partial_age(req, p, settings)
    assert f is not None and f.code is GuardCode.BUNDLE_PARTIAL_AGE


def test_bundle_partial_age_src_itself_out_of_range_reports_age_only(settings):
    req, p = _bundle_setup(AGE_OLD_TS)
    req = replace(req, age_filter=replace(AGE_OLDER_30, lo_ns=AGE_OLD_TS + 1))  # src now < lo
    assert R.bundle_partial_age(req, p, settings) is None
    assert R.age_out_of_range(req, p, settings).code is GuardCode.AGE_OUT_OF_RANGE


def test_age_rules_ignore_the_clock(settings, monkeypatch):
    cases = [
        _bundle_setup(AGE_OLD_TS),
        _bundle_setup(AGE_NEW_TS),
        age_req(AGE_OLDER_30),
        age_req(AGE_OLDER_30, ts=AGE_NEW_TS),
    ]

    def snap():
        out = []
        for r, p in cases:
            for rule in (R.age_out_of_range, R.bundle_partial_age):
                f = rule(r, p, settings)
                out.append(None if f is None else (f.code, f.severity, f.message))
        return out

    before = snap()
    assert any(x is not None for x in before)
    far = 9_000_000_000 * 10**9
    monkeypatch.setattr(time, "time_ns", lambda: far)
    monkeypatch.setattr(time, "time", lambda: far / 1e9)
    assert snap() == before


# ---- evaluate -------------------------------------------------------------------------------


def test_blocks_ordered_before_warns(settings):
    p = make_probe(files={SRC: (100, OLD, 0x1 | 0x2)}, locked={SRC})
    v = evaluate(make_req(), p, settings)
    sev = [f.severity for f in v.findings]
    assert sev == sorted(sev, key=lambda s: 0 if s == "block" else 1)
    assert sev[0] == "block" and "warn" in sev
    assert v.status is GuardStatus.BLOCKED and not v.allowed


def test_rule_exception_fails_closed(settings, monkeypatch):
    def boom(req, probe, s):
        raise RuntimeError("kaboom")

    rules = tuple((c, o, boom if c is GuardCode.LOCKED else f) for c, o, f in R.RULES)
    monkeypatch.setattr("filesorter.guard.guard.RULES", rules)
    v = evaluate(make_req(), make_probe(), settings)
    assert not v.allowed and GuardCode.LOCKED in codes(v, "block")


def test_purge_only_confinement_and_lock(settings):
    q = ROOT / settings.quarantine_dir / "1" / "a.pdf"
    p = make_probe(files={q: (100, OLD, 0x80)}, locked={q})
    v = evaluate(make_req(op=JournalOp.PURGE, src=q, dst=None, ext_filter=PDF_ONLY), p, settings)
    assert codes(v, "block") == {GuardCode.LOCKED}


# ---- roots ----------------------------------------------------------------------------------


def test_tmp_dir_accepted(tmp_path):
    root = tmp_path / "scanme"
    root.mkdir()
    assert validate_scan_root(root) == Path(os.path.realpath(root))


@pytest.mark.parametrize(
    "path",
    ["C:\\", "C:\\Windows", "C:\\Windows\\System32", "C:\\Program Files", "C:\\ProgramData"],
)
def test_refused_system_roots(path):
    if not os.path.isdir(path):
        pytest.skip("not present on this machine")
    with pytest.raises(RootRefused) as ei:
        validate_scan_root(path)
    assert ei.value.reasons


def test_refuses_profile_root_and_appdata():
    home = Path(os.environ["USERPROFILE"])
    assert check_scan_root(home)
    assert check_scan_root(home / "AppData")
    assert check_scan_root(home / "AppData" / "Local")


def test_refuses_app_home(_isolated_home):
    with pytest.raises(RootRefused):
        validate_scan_root(_isolated_home)
    sub = _isolated_home / "sub"
    sub.mkdir()
    assert check_scan_root(sub)


def test_refuses_unc_missing_relative_file_and_empty(tmp_path):
    assert any("UNC" in r for r in check_scan_root("\\\\server\\share\\x"))
    assert any("UNC" in r for r in check_scan_root("\\\\?\\UNC\\server\\share"))
    assert any("exist" in r for r in check_scan_root(tmp_path / "nope"))
    assert any("absolute" in r for r in check_scan_root("relative\\dir"))
    f = tmp_path / "f.txt"
    f.write_text("x")
    assert any("folder" in r for r in check_scan_root(f))
    assert check_scan_root("")


def test_refuses_junction_root(tmp_path):
    from tests.helpers.winfs import make_junction

    target = tmp_path / "t"
    target.mkdir()
    link = tmp_path / "link"
    make_junction(link, target)
    assert any("reparse" in r for r in check_scan_root(link))


# ---- plan 06: application-folder predicate through the guard -------------------------------


def _downloads_names() -> list[str]:
    docs = [f"doc{i}.{e}" for i in range(60) for e in ("pdf", "xlsx", "jpeg", "docx")]
    exes = [f"tool{i}_setup.exe" for i in range(40)]
    return [*docs, *exes, "gcapi.dll", "desktop.ini", "a.pdf"]


_APP_LAYOUTS = {
    "electron": ["App.exe", "ffmpeg.dll", "resources.pak", "icudtl.dat", "locales", "resources"],
    "dotnet": ["Tool.exe", "Tool.dll", "Tool.deps.json", "Tool.runtimeconfig.json"],
    "inno": ["app.exe", "x.dll", "unins000.exe", "unins000.dat", "readme.txt"],
}


def _downloads_probe(app_names):
    app = ROOT / "App"
    sub = app / "sub"
    src = ROOT / "a.pdf"
    files = {src: (100, OLD, 0x80), sub / "a.pdf": (100, OLD, 0x80)}
    return make_probe(
        files=files,
        dirs={ROOT: [*_downloads_names(), "App"], app: [*app_names, "sub"], sub: ["a.pdf"]},
    )


def test_downloads_like_root_is_not_protected_for_source_or_destination(settings):
    p = _downloads_probe(_APP_LAYOUTS["dotnet"])
    req = make_req(src=ROOT / "a.pdf", dst=ROOT / "_Sorted" / "PDFs" / "a.pdf")
    assert R.protected_location(req, p, settings) is None
    assert R.dest_protected(req, p, settings) is None
    v = evaluate(req, p, settings)
    assert GuardCode.PROTECTED_LOCATION not in codes(v)
    assert GuardCode.DEST_PROTECTED not in codes(v)


@pytest.mark.parametrize("layout", sorted(_APP_LAYOUTS))
def test_real_app_folder_source_and_destination_still_blocked(settings, layout):
    p = _downloads_probe(_APP_LAYOUTS[layout])
    app = ROOT / "App"
    # source directly in the app folder
    p.files[app / "a.pdf"] = (100, OLD, 0x80)
    p.dirs[app] = [*p.dirs[app], "a.pdf"]
    direct = make_req(src=app / "a.pdf", dst=ROOT / "_Sorted" / "PDFs" / "a.pdf")
    f = R.protected_location(direct, p, settings)
    assert f is not None and f.code is GuardCode.PROTECTED_LOCATION
    assert "application folder" in f.message
    # source below the app folder: inherited
    below = make_req(src=app / "sub" / "a.pdf", dst=ROOT / "_Sorted" / "PDFs" / "a.pdf")
    f2 = R.protected_location(below, p, settings)
    assert f2 is not None and "inside application folder" in f2.message
    # destination into the app folder (and below it)
    for dst in (app / "a2.pdf", app / "sub" / "deeper" / "a2.pdf"):
        f3 = R.dest_protected(make_req(src=ROOT / "a.pdf", dst=dst), p, settings)
        assert f3 is not None and f3.code is GuardCode.DEST_PROTECTED
        assert GuardCode.DEST_PROTECTED in codes(
            evaluate(make_req(src=ROOT / "a.pdf", dst=dst), p, settings), "block"
        )


def test_downloads_root_with_loose_app_files_is_protected_again(settings):
    names = [*_downloads_names(), "unins000.exe", "unins000.dat"]
    p = make_probe(files={ROOT / "a.pdf": (100, OLD, 0x80)}, dirs={ROOT: names})
    req = make_req(src=ROOT / "a.pdf", dst=ROOT / "_Sorted" / "PDFs" / "a.pdf")
    assert R.protected_location(req, p, settings).code is GuardCode.PROTECTED_LOCATION
