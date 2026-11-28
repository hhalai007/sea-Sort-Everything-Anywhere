import dataclasses
from pathlib import Path

import pytest

from filesorter import errors
from filesorter.models import (
    AGE_FILTER_OFF,
    Action,
    ActionRequest,
    AgeFilter,
    AgeFilterMode,
    BundleKind,
    Effort,
    ExtFilter,
    ExtFilterMode,
    FileRecord,
    GuardCode,
    GuardFinding,
    GuardStatus,
    JournalOp,
    JournalState,
    MoveResult,
    Suggestion,
    TimeField,
    UserStatus,
    Verdict,
)

ALLOW_PDF = ExtFilter(ExtFilterMode.ALLOW, frozenset({".pdf"}))


def _req(**kw):
    base = dict(
        op=JournalOp.MOVE,
        src=Path("a.pdf"),
        dst=Path("b.pdf"),
        root=Path("."),
        size=1,
        expected_mtime_ns=1,
        bundle_members=(),
        ext_filter=ALLOW_PDF,
        age_filter=AGE_FILTER_OFF,
    )
    base.update(kw)
    return ActionRequest(**base)


def test_enum_values():
    assert {a.value for a in Action} == {"move", "quarantine", "keep"}
    assert {a.value for a in GuardStatus} == {"ok", "warn", "blocked"}
    assert {a.value for a in UserStatus} == {
        "pending",
        "approved",
        "rejected",
        "executed",
        "failed",
        "stale",
    }
    assert {a.value for a in JournalOp} == {
        "move",
        "quarantine",
        "restore",
        "undo_move",
        "purge",
        "mkdir",
        "rmdir",
    }
    assert {a.value for a in JournalState} == {
        "planned",
        "copying",
        "copied",
        "verified",
        "committed",
        "failed",
        "rolled_back",
        "undone",
    }
    assert {a.value for a in BundleKind} == {
        "html_assets",
        "sidecar",
        "split_archive",
        "app_folder",
        "cue_bin",
        "shapefile",
        "project",
    }
    assert {a.value for a in ExtFilterMode} == {"allow", "all"}
    assert [e.value for e in Effort] == ["low", "medium", "high", "xhigh", "max"]


def test_guard_codes_complete():
    expected = {
        "OUTSIDE_ROOT",
        "REPARSE_POINT",
        "LOCKED",
        "SYSTEM_FILE",
        "PROTECTED_LOCATION",
        "CLOUD_PLACEHOLDER",
        "DEST_EXISTS",
        "DISK_SPACE",
        "PATH_TOO_LONG",
        "ILLEGAL_NAME",
        "BUNDLE_BREAK",
        "CHANGED_SINCE_SCAN",
        "RECENTLY_MODIFIED",
        "SAME_PATH",
        "DEST_PROTECTED",
        "READ_ONLY",
        "EXTENSION_NOT_SELECTED",
        "BUNDLE_PARTIAL_SELECTION",
        "EXTENSION_CHANGED",
        "AGE_OUT_OF_RANGE",
        "BUNDLE_PARTIAL_AGE",
    }
    assert {c.value for c in GuardCode} == expected
    assert all(c.name == c.value for c in GuardCode)


def test_action_request_requires_ext_filter():
    with pytest.raises(TypeError):
        ActionRequest(
            op=JournalOp.MOVE,
            src=Path("a"),
            dst=None,
            root=Path("."),
            size=0,
            expected_mtime_ns=0,
            bundle_members=(),
        )
    assert _req().ext_filter is ALLOW_PDF


def test_action_request_requires_age_filter():
    with pytest.raises(TypeError):
        ActionRequest(
            op=JournalOp.MOVE,
            src=Path("a"),
            dst=None,
            root=Path("."),
            size=0,
            expected_mtime_ns=0,
            bundle_members=(),
            ext_filter=ALLOW_PDF,
        )
    assert _req().age_filter is AGE_FILTER_OFF


def test_file_record_btime_default_none():
    fr = FileRecord(1, 1, "a", "/a", "a", "", 0, 0, 0, None, None, False, None, True)
    assert fr.btime_ns is None


def test_age_filter_enums():
    assert {a.value for a in AgeFilterMode} == {"off", "on"}
    assert {a.value for a in TimeField} == {"modified", "created"}


REF = 1_800_000_000 * 10**9


def _on(**kw):
    base = dict(mode=AgeFilterMode.ON, lo_ns=None, hi_ns=REF - 100, reference_ns=REF)
    base.update(kw)
    return AgeFilter(**base)


def test_age_filter_off_always_matches():
    assert AGE_FILTER_OFF.matches(None, None)
    assert AGE_FILTER_OFF.matches(0, -5)
    assert AGE_FILTER_OFF.matches(10**30, None)


@pytest.mark.parametrize(
    "kw",
    [
        dict(mode="on"),
        dict(mode=AgeFilterMode.OFF, lo_ns=1),
        dict(mode=AgeFilterMode.OFF, hi_ns=1),
        dict(mode=AgeFilterMode.OFF, reference_ns=1),
        dict(mode=AgeFilterMode.OFF, time_field="modified"),
        dict(reference_ns=None),
        dict(reference_ns=0),
        dict(reference_ns=-1),
        dict(reference_ns=True),
        dict(reference_ns=1.5),
        dict(lo_ns=None, hi_ns=None),
        dict(lo_ns=True),
        dict(hi_ns=True, lo_ns=None),
        dict(lo_ns=1.5),
        dict(lo_ns=REF - 100, hi_ns=REF - 100),
        dict(lo_ns=REF, hi_ns=REF - 100),
        dict(time_field="created"),
    ],
)
def test_age_filter_rejects_inconsistent(kw):
    with pytest.raises(ValueError):
        _on(**kw)


def test_age_filter_matches_edges():
    lo, hi = REF - 1000, REF - 100
    f = _on(lo_ns=lo, hi_ns=hi)
    assert f.matches(lo, None)  # lo inclusive
    assert not f.matches(lo - 1, None)
    assert f.matches(hi - 1, None)
    assert not f.matches(hi, None)  # hi exclusive
    for bad in (None, 0, -1, True):
        assert not f.matches(bad, None)
    only_lo = _on(lo_ns=lo, hi_ns=None)
    assert only_lo.matches(REF, None)  # exactly the reference is fine
    assert not only_lo.matches(REF + 1, None)  # future


def test_age_filter_created_uses_btime():
    f = _on(time_field=TimeField.CREATED, lo_ns=None, hi_ns=REF - 100)
    assert f.timestamp_of(5, 7) == 7
    assert f.matches(REF, 10)
    assert not f.matches(10, None)
    assert not f.matches(10, 0)
    assert _on().timestamp_of(5, 7) == 5


def test_age_filter_frozen():
    with pytest.raises(dataclasses.FrozenInstanceError):
        AGE_FILTER_OFF.mode = AgeFilterMode.ON  # type: ignore[misc]
    with pytest.raises(dataclasses.FrozenInstanceError):
        _on().hi_ns = 1  # type: ignore[misc]


def test_ext_filter_empty_allow_raises():
    with pytest.raises(ValueError):
        ExtFilter(mode=ExtFilterMode.ALLOW, extensions=frozenset())
    with pytest.raises(ValueError):
        ExtFilter(mode=ExtFilterMode.ALLOW)


def test_ext_filter_all_allows_everything():
    f = ExtFilter(ExtFilterMode.ALL)
    assert f.allows("x.exe") and f.allows(".bashrc") and f.allows("noext")


def test_ext_filter_allows():
    assert ALLOW_PDF.allows("A.PDF")
    assert not ALLOW_PDF.allows("a.pdf.exe")
    assert not ALLOW_PDF.allows("a.jpg")
    assert not ALLOW_PDF.allows(".pdf")  # a dotfile named ".pdf" has no extension
    assert ALLOW_PDF.allows_ext(".pdf")
    none_ok = ExtFilter(ExtFilterMode.ALLOW, frozenset({""}))
    assert none_ok.allows("README") and none_ok.allows(".bashrc")
    assert not none_ok.allows("a.txt")


def test_dataclasses_frozen():
    fr = FileRecord(1, 1, "a", "/a", "a", "", 0, 0, 0, None, None, False, None, True)
    objs = [
        (fr, "size"),
        (Suggestion(1, "Other", Action.KEEP, 0.5, "r", "s"), "category"),
        (_req(), "size"),
        (GuardFinding(GuardCode.LOCKED, "block", "m"), "message"),
        (Verdict(GuardStatus.OK, ()), "status"),
        (MoveResult(1, True, None), "ok"),
        (ALLOW_PDF, "mode"),
        (AGE_FILTER_OFF, "mode"),
    ]
    for obj, attr in objs:
        with pytest.raises(dataclasses.FrozenInstanceError):
            setattr(obj, attr, None)
    assert fr.selected is True


def test_verdict_allowed():
    block = GuardFinding(GuardCode.LOCKED, "block", "x")
    warn = GuardFinding(GuardCode.READ_ONLY, "warn", "x")
    assert Verdict(GuardStatus.OK, ()).allowed
    assert Verdict(GuardStatus.WARN, (warn,)).allowed
    assert not Verdict(GuardStatus.BLOCKED, (warn, block)).allowed
    assert not Verdict(GuardStatus.BLOCKED, (block,)).allowed


def test_errors_hierarchy():
    v = Verdict(GuardStatus.BLOCKED, (GuardFinding(GuardCode.LOCKED, "block", "x"),))
    exc = errors.GuardBlocked(v)
    assert exc.verdict is v and "LOCKED" in str(exc)
    for cls in (
        errors.GuardBlocked,
        errors.VerificationError,
        errors.DestinationExists,
        errors.JournalError,
        errors.ConfigError,
        errors.RootRefused,
        errors.ProviderUnavailable,
    ):
        assert issubclass(cls, errors.FileSorterError)
