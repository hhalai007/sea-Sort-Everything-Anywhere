import json
import os
import sys
import time
from datetime import date, datetime, timedelta
from types import SimpleNamespace

import pytest

from filesorter import agefilter as af
from filesorter.agefilter import AgeAmount, AgeSpec
from filesorter.models import AgeFilter, AgeFilterMode, TimeField

S = 10**9
DAY = 86_400 * S
EPOCH = datetime(1970, 1, 1)


def _delta_ns(d: timedelta) -> int:
    return (d.days * 86_400 + d.seconds) * S + d.microseconds * 1000


# Fixed UTC+1 zone (naive local <-> epoch ns, exact integer arithmetic).
def to_local_fixed(dt: datetime) -> int:
    return _delta_ns(dt - EPOCH) - 3600 * S


def from_local_fixed(ns: int) -> datetime:
    secs, rem = divmod(ns + 3600 * S, S)
    return EPOCH + timedelta(seconds=secs, microseconds=rem // 1000)


# Zone that is UTC+1 until SWITCH (a UTC instant), then UTC+2 (a spring-forward fake).
SWITCH = _delta_ns(datetime(2025, 3, 30, 1, 0) - EPOCH)


def from_local_dst(ns: int) -> datetime:
    off = 3600 if ns < SWITCH else 7200
    secs, rem = divmod(ns + off * S, S)
    return EPOCH + timedelta(seconds=secs, microseconds=rem // 1000)


def to_local_dst(dt: datetime) -> int:
    wall = _delta_ns(dt - EPOCH)
    utc = wall - 3600 * S
    if utc >= SWITCH:
        utc = wall - 7200 * S
    return utc


FIXED = {"to_local": to_local_fixed, "from_local": from_local_fixed}
DST = {"to_local": to_local_dst, "from_local": from_local_dst}

# Reference: 2025-11-14 12:00:00 local (UTC+1).
REF = to_local_fixed(datetime(2025, 11, 14, 12, 0, 0))


def _spec(**kw):
    return AgeSpec(**kw)


def _flt(lo, hi, ref=REF, field=TimeField.MODIFIED):
    return AgeFilter(AgeFilterMode.ON, field, lo, hi, ref)


# ------------------------------------------------------------ AgeAmount / AgeSpec validation


@pytest.mark.parametrize(
    "value,unit",
    [
        (0, "days"),
        (-1, "days"),
        (True, "days"),
        (1.5, "days"),
        ("30", "days"),
        (18251, "days"),
        (2601, "weeks"),
        (601, "months"),
        (51, "years"),
        (1, "hours"),
        (1, ""),
    ],
)
def test_amount_rejects(value, unit):
    with pytest.raises(ValueError):
        AgeAmount(value, unit)


def test_amount_max_accepted():
    for unit, mx in af.MAX_AMOUNT.items():
        assert AgeAmount(mx, unit).value == mx
        assert AgeAmount(1, unit).value == 1


def test_spec_validation():
    with pytest.raises(ValueError):
        AgeSpec(time_field="accessed")
    with pytest.raises(ValueError):
        AgeSpec(date_from=date(1979, 12, 31))
    with pytest.raises(ValueError):
        AgeSpec(date_to=date(2100, 1, 1))
    with pytest.raises(ValueError):
        AgeSpec(date_from=date(2025, 5, 2), date_to=date(2025, 5, 1))
    with pytest.raises(ValueError):
        AgeSpec(date_from=datetime(2025, 5, 2))  # a datetime is not a date
    with pytest.raises(ValueError):
        AgeSpec(older_than=(30, "days"))
    ok = AgeSpec(date_from=date(1980, 1, 1), date_to=date(2099, 12, 31))
    assert ok.has_condition
    assert not AgeSpec().has_condition


def test_constants():
    assert list(af.PRESETS) == ["30d", "90d", "6m", "1y", "2y"]
    assert af.BUCKETS == ("unknown", "lt_30d", "d30_90d", "d90d_6m", "m6_1y", "y1_2y", "gt_2y")
    assert af.MIN_DATE == date(1980, 1, 1) and af.MAX_DATE == date(2099, 12, 31)


# ------------------------------------------------------------ cutoff_ns


def test_days_weeks_exact_and_dst_independent():
    for zone in (FIXED, DST):
        assert af.cutoff_ns(AgeAmount(30, "days"), REF, **zone) == REF - 30 * DAY
        assert af.cutoff_ns(AgeAmount(2, "weeks"), REF, **zone) == REF - 14 * DAY
    ref = SWITCH + 3 * DAY  # straddles the DST switch: still exact elapsed time
    assert af.cutoff_ns(AgeAmount(10, "days"), ref, **DST) == ref - 10 * DAY


def test_month_clamp():
    ref = to_local_fixed(datetime(2025, 3, 31, 9, 30, 15))
    got = af.cutoff_ns(AgeAmount(1, "months"), ref, **FIXED)
    assert from_local_fixed(got) == datetime(2025, 2, 28, 9, 30, 15)
    ref = to_local_fixed(datetime(2024, 3, 31, 9, 30, 15))
    got = af.cutoff_ns(AgeAmount(1, "months"), ref, **FIXED)
    assert from_local_fixed(got) == datetime(2024, 2, 29, 9, 30, 15)


def test_month_year_wrap_and_year_clamp():
    ref = to_local_fixed(datetime(2025, 2, 10, 0, 0, 1))
    got = af.cutoff_ns(AgeAmount(3, "months"), ref, **FIXED)
    assert from_local_fixed(got) == datetime(2024, 11, 10, 0, 0, 1)
    ref = to_local_fixed(datetime(2024, 2, 29, 8, 0, 0))
    got = af.cutoff_ns(AgeAmount(1, "years"), ref, **FIXED)
    assert from_local_fixed(got) == datetime(2023, 2, 28, 8, 0, 0)
    got = af.cutoff_ns(AgeAmount(4, "years"), ref, **FIXED)
    assert from_local_fixed(got) == datetime(2020, 2, 29, 8, 0, 0)
    got = af.cutoff_ns(AgeAmount(12, "months"), to_local_fixed(datetime(2025, 1, 1)), **FIXED)
    assert from_local_fixed(got) == datetime(2024, 1, 1)


def test_month_cutoff_keeps_subsecond_remainder():
    ref = to_local_fixed(datetime(2025, 6, 15, 12, 0, 0)) + 123_456_789
    got = af.cutoff_ns(AgeAmount(1, "months"), ref, **FIXED)
    assert got % S == 123_456_789


def test_month_cutoff_uses_local_zone_rules_across_dst():
    # 2025-04-10 12:00 local (UTC+2 after the switch) minus 1 month is 2025-03-10 12:00 local,
    # which is UTC+1: the elapsed time is 31 days - 1 hour, not 31 days.
    ref = to_local_dst(datetime(2025, 4, 10, 12, 0, 0))
    got = af.cutoff_ns(AgeAmount(1, "months"), ref, **DST)
    assert from_local_dst(got) == datetime(2025, 3, 10, 12, 0, 0)
    assert ref - got == 31 * DAY - 3600 * S


def test_cutoff_bad_args():
    with pytest.raises(ValueError):
        af.cutoff_ns(AgeAmount(1, "days"), 0, **FIXED)
    with pytest.raises(ValueError):
        af.cutoff_ns(AgeAmount(1, "days"), True, **FIXED)
    with pytest.raises(ValueError):
        af.cutoff_ns((1, "days"), REF, **FIXED)


# ------------------------------------------------------------ resolve_bounds


def test_older_than_exact_edge():
    lo, hi = af.resolve_bounds(_spec(older_than=AgeAmount(30, "days")), REF, **FIXED)
    assert lo is None and hi == REF - 30 * DAY
    f = _flt(lo, hi)
    assert not f.matches(hi, None)  # exactly N old is NOT older
    assert f.matches(hi - 1, None)


def test_newer_than_exact_edge_and_complement():
    amt = AgeAmount(30, "days")
    lo, hi = af.resolve_bounds(_spec(newer_than=amt), REF, **FIXED)
    assert hi is None and lo == REF - 30 * DAY
    newer = _flt(lo, hi)
    olo, ohi = af.resolve_bounds(_spec(older_than=amt), REF, **FIXED)
    older = _flt(olo, ohi)
    assert newer.matches(lo, None)  # exactly N old counts as newer
    for ts in (lo - 1, lo, lo + 1, REF - 1, REF, 5 * S):
        assert newer.matches(ts, None) != older.matches(ts, None)


def test_date_to_inclusive_whole_day():
    lo, hi = af.resolve_bounds(_spec(date_to=date(2025, 5, 10)), REF, **FIXED)
    midnight_next = to_local_fixed(datetime(2025, 5, 11))
    assert lo is None and hi == midnight_next
    f = _flt(lo, hi)
    last = to_local_fixed(datetime(2025, 5, 10, 23, 59, 59)) + 999_999_900
    assert f.matches(last, None)
    assert not f.matches(midnight_next, None)
    assert f.matches(midnight_next - 1, None)


def test_date_from_inclusive_midnight():
    lo, hi = af.resolve_bounds(_spec(date_from=date(2025, 5, 10)), REF, **FIXED)
    mid = to_local_fixed(datetime(2025, 5, 10))
    assert lo == mid and hi is None
    f = _flt(lo, hi)
    assert f.matches(mid, None)
    assert not f.matches(mid - 1, None)


def test_date_range_dst_day_length():
    # 2025-03-30 is the 23-hour day in the DST fake (UTC+1 -> UTC+2 at 01:00 UTC).
    ref = to_local_dst(datetime(2025, 6, 1))
    lo, hi = af.resolve_bounds(
        _spec(date_from=date(2025, 3, 30), date_to=date(2025, 3, 30)), ref, **DST
    )
    assert hi - lo == 23 * 3600 * S


def test_intersection_of_all_four():
    spec = _spec(
        older_than=AgeAmount(30, "days"),
        newer_than=AgeAmount(1, "years"),
        date_from=date(2025, 1, 1),
        date_to=date(2025, 10, 1),
    )
    lo, hi = af.resolve_bounds(spec, REF, **FIXED)
    assert lo == to_local_fixed(datetime(2025, 1, 1))  # later than the 1-year cutoff
    assert hi == to_local_fixed(datetime(2025, 10, 2))  # earlier than the 30-day cutoff
    spec = _spec(
        older_than=AgeAmount(60, "days"),
        newer_than=AgeAmount(90, "days"),
        date_from=date(2020, 1, 1),
        date_to=date(2099, 12, 31),
    )
    assert af.resolve_bounds(spec, REF, **FIXED) == (REF - 90 * DAY, REF - 60 * DAY)


def test_resolve_bounds_impossible():
    bad = [
        _spec(),  # no condition
        _spec(date_from=date(2030, 1, 1)),  # future from
        _spec(older_than=AgeAmount(2, "years"), newer_than=AgeAmount(1, "years")),  # empty band
        _spec(older_than=AgeAmount(30, "days"), newer_than=AgeAmount(30, "days")),  # lo == hi
        _spec(older_than=AgeAmount(1, "years"), date_from=date(2025, 1, 1)),
        _spec(newer_than=AgeAmount(30, "days"), date_to=date(2025, 1, 1)),
    ]
    for spec in bad:
        with pytest.raises(ValueError):
            af.resolve_bounds(spec, REF, **FIXED)
    with pytest.raises(ValueError):
        af.resolve_bounds(_spec(older_than=AgeAmount(1, "days")), 0, **FIXED)


def test_date_from_today_ok_next_day_not():
    lo, _ = af.resolve_bounds(_spec(date_from=date(2025, 11, 14)), REF, **FIXED)
    assert lo <= REF
    with pytest.raises(ValueError):
        af.resolve_bounds(_spec(date_from=date(2025, 11, 15)), REF, **FIXED)


def test_system_conversions_roundtrip():
    dt = datetime(2024, 7, 1, 13, 14, 15, 250_000)
    ns = af.system_local_to_ns(dt)
    assert type(ns) is int and ns % S == 250_000_000
    assert af.system_ns_to_local(ns) == dt
    with pytest.raises(ValueError):
        af.system_local_to_ns(datetime(2024, 1, 1).astimezone())


def test_resolve_bounds_with_system_zone():
    ref = time.time_ns()
    lo, hi = af.resolve_bounds(_spec(older_than=AgeAmount(1, "years")), ref)
    assert lo is None and 364 * DAY < ref - hi < 367 * DAY


# ------------------------------------------------------------ timestamp_matches


def test_timestamp_matches_unknowns_and_future():
    for bad in (None, 0, -1, -(10**18), True, False, 1.5, "5"):
        assert not af.timestamp_matches(bad, None, REF, REF)
        assert not af.timestamp_matches(bad, None, None, REF)
    assert not af.timestamp_matches(REF + 1, None, None, REF)
    assert af.timestamp_matches(REF, None, None, REF)
    dos = to_local_fixed(datetime(1980, 1, 1))  # DOS default date: valid, very old
    assert af.timestamp_matches(dos, None, REF - DAY, REF)


# ------------------------------------------------------------ created_ns


def test_created_ns_prefers_birthtime_ns():
    st = SimpleNamespace(st_birthtime_ns=123, st_birthtime=9.0, st_ctime_ns=7)
    assert af.created_ns(st) == 123


def test_created_ns_birthtime_float():
    st = SimpleNamespace(st_birthtime=1_700_000_000.5, st_ctime_ns=7)
    assert af.created_ns(st) == 1_700_000_000_500_000_000


def test_created_ns_windows_ctime_fallback(monkeypatch):
    st = SimpleNamespace(st_ctime_ns=42)
    monkeypatch.setattr(sys, "platform", "win32")
    assert af.created_ns(st) == 42
    monkeypatch.setattr(sys, "platform", "linux")
    assert af.created_ns(st) is None
    monkeypatch.setattr(sys, "platform", "darwin")
    assert af.created_ns(st) is None


def test_created_ns_unusable_values(monkeypatch):
    monkeypatch.setattr(sys, "platform", "linux")
    assert af.created_ns(SimpleNamespace()) is None
    assert af.created_ns(SimpleNamespace(st_birthtime_ns="x")) is None
    assert af.created_ns(SimpleNamespace(st_birthtime="x")) is None
    monkeypatch.setattr(sys, "platform", "win32")
    assert af.created_ns(SimpleNamespace(st_ctime_ns=True)) is None


def test_created_time_supported_matches_platform(monkeypatch):
    monkeypatch.setattr(sys, "platform", "win32")
    assert af.created_time_supported() is True
    monkeypatch.setattr(sys, "platform", "linux")
    expected = hasattr(os.stat_result, "st_birthtime_ns") or hasattr(os.stat_result, "st_birthtime")
    assert af.created_time_supported() is expected


@pytest.mark.skipif(sys.platform != "win32", reason="Windows creation time")
def test_created_ns_real_windows_file(tmp_path):
    p = tmp_path / "f.txt"
    p.write_text("x")
    c = af.created_ns(os.stat(p))
    assert c is not None
    assert abs(c - time.time_ns()) < 10 * S


# ------------------------------------------------------------ histogram helpers


def test_preset_edges_decreasing_and_exact():
    e = af.preset_edges(REF, **FIXED)
    assert e[0] == REF - 30 * DAY and e[1] == REF - 90 * DAY
    assert from_local_fixed(e[2]) == datetime(2025, 5, 14, 12, 0, 0)
    assert from_local_fixed(e[3]) == datetime(2024, 11, 14, 12, 0, 0)
    assert from_local_fixed(e[4]) == datetime(2023, 11, 14, 12, 0, 0)
    assert list(e) == sorted(e, reverse=True) and len(set(e)) == 5


def test_bucket_index_boundaries():
    e = af.preset_edges(REF, **FIXED)

    def bi(ts):
        return af.bucket_index(ts, REF, e)

    assert bi(REF) == 1 and bi(e[0]) == 1 and bi(e[0] - 1) == 2
    assert bi(e[1]) == 2 and bi(e[1] - 1) == 3
    assert bi(e[2]) == 3 and bi(e[2] - 1) == 4
    assert bi(e[3]) == 4 and bi(e[3] - 1) == 5
    assert bi(e[4]) == 5 and bi(e[4] - 1) == 6
    assert bi(1) == 6
    for unknown in (None, 0, -5, True, REF + 1, 1.0):
        assert bi(unknown) == 0


def test_bucket_matches_filter_semantics():
    # "older than 30 days" is exactly buckets 2..6.
    e = af.preset_edges(REF, **FIXED)
    lo, hi = af.resolve_bounds(_spec(older_than=AgeAmount(30, "days")), REF, **FIXED)
    f = _flt(lo, hi)
    for ts in (REF, e[0] + 1, e[0], e[0] - 1, e[4], e[4] - 1, 12345):
        assert f.matches(ts, None) == (af.bucket_index(ts, REF, e) >= 2)


# ------------------------------------------------------------ display


def test_spec_to_json():
    spec = _spec(
        time_field="created", older_than=AgeAmount(6, "months"), date_from=date(2024, 1, 2)
    )
    doc = json.loads(af.spec_to_json(spec, REF, tz_name="CET", utc_offset_min=60))
    assert doc == {
        "time_field": "created",
        "older_than": {"value": 6, "unit": "months"},
        "newer_than": None,
        "date_from": "2024-01-02",
        "date_to": None,
        "tz_name": "CET",
        "utc_offset_min": 60,
    }
    sys_doc = json.loads(af.spec_to_json(spec, REF))
    assert isinstance(sys_doc["tz_name"], str) and isinstance(sys_doc["utc_offset_min"], int)


def test_describe_off():
    off = "No age or date restriction."
    assert af.describe("off", "modified", None, None, "{}") == off
    assert af.describe(AgeFilterMode.OFF, TimeField.MODIFIED, None, None) == off


def test_describe_older_newer_range_created():
    kw = {"from_local": from_local_fixed}
    midnight = to_local_fixed(datetime(2025, 11, 14))
    tail = "will be sorted or quarantined. All other files are left untouched."
    assert af.describe("on", "modified", None, midnight, "{}", **kw) == (
        f"Only files last modified before 14 Nov 2025 {tail}"
    )
    assert af.describe(AgeFilterMode.ON, TimeField.MODIFIED, midnight, None, "{}", **kw) == (
        f"Only files last modified on or after 14 Nov 2025 {tail}"
    )
    other = to_local_fixed(datetime(2026, 1, 2, 15, 45))
    assert af.describe("on", "modified", midnight, other, "{}", **kw) == (
        f"Only files last modified on or after 14 Nov 2025 and before 2 Jan 2026 15:45 {tail}"
    )
    assert af.describe("on", TimeField.CREATED, None, midnight, "{}", **kw) == (
        f"Only files created before 14 Nov 2025 {tail}"
    )
