"""Age / date filter resolution (pure, no I/O except the two injectable system-time helpers).

The user's spec (relative ages and/or calendar dates) is resolved once, at scan start, into a
half-open interval of UTC epoch nanoseconds ``[lo_ns, hi_ns)`` plus a fixed ``reference_ns``.
Nothing here may be called with a moving "now" at plan or execution time: the guard and the batch
only use the stored numbers.

This module must not import ``filesorter.models`` (models imports it).
"""

from __future__ import annotations

import calendar
import json
import os
import sys
from collections.abc import Callable
from dataclasses import dataclass
from datetime import date, datetime, timedelta
from typing import Any

NS_PER_S = 10**9
NS_PER_DAY = 86_400 * NS_PER_S

UNITS: tuple[str, ...] = ("days", "weeks", "months", "years")
MAX_AMOUNT: dict[str, int] = {"days": 18250, "weeks": 2600, "months": 600, "years": 50}
TIME_FIELDS: tuple[str, ...] = ("modified", "created")
MIN_DATE = date(1980, 1, 1)
MAX_DATE = date(2099, 12, 31)

PRESETS: dict[str, tuple[int, str]] = {
    "30d": (30, "days"),
    "90d": (90, "days"),
    "6m": (6, "months"),
    "1y": (1, "years"),
    "2y": (2, "years"),
}
BUCKETS: tuple[str, ...] = (
    "unknown",
    "lt_30d",
    "d30_90d",
    "d90d_6m",
    "m6_1y",
    "y1_2y",
    "gt_2y",
)

LocalToNs = Callable[[datetime], int]
NsToLocal = Callable[[int], datetime]

_MONTHS = ("Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec")


def _is_int(v: object) -> bool:
    return type(v) is int  # excludes bool


# ---------------------------------------------------------------------------------------------
# System time helpers (defaults for the injectable conversions)
# ---------------------------------------------------------------------------------------------


def system_local_to_ns(dt: datetime) -> int:
    """Naive local wall clock -> epoch ns, using the OS zone rules (integer arithmetic)."""
    if dt.tzinfo is not None:
        raise ValueError("expected a naive local datetime")
    try:
        secs = round(dt.replace(microsecond=0).timestamp())
    except (OverflowError, OSError, ValueError) as e:
        raise ValueError(f"date out of range: {dt!r}") from e
    return secs * NS_PER_S + dt.microsecond * 1000


def system_ns_to_local(ns: int) -> datetime:
    """Epoch ns -> naive local wall clock (microsecond precision)."""
    secs, rem = divmod(ns, NS_PER_S)
    try:
        return datetime.fromtimestamp(secs).replace(microsecond=rem // 1000)
    except (OverflowError, OSError, ValueError) as e:
        raise ValueError(f"timestamp out of range: {ns}") from e


# ---------------------------------------------------------------------------------------------
# Spec
# ---------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class AgeAmount:
    value: int
    unit: str

    def __post_init__(self) -> None:
        if self.unit not in UNITS:
            raise ValueError(f"unknown unit: {self.unit!r}")
        if not _is_int(self.value):
            raise ValueError("amount must be an integer")
        if self.value < 1:
            raise ValueError("amount must be at least 1")
        if self.value > MAX_AMOUNT[self.unit]:
            raise ValueError(f"amount too large (max {MAX_AMOUNT[self.unit]} {self.unit})")


def _check_date(name: str, d: object) -> None:
    if d is None:
        return
    if type(d) is not date:  # datetime is a subclass of date: reject it too
        raise ValueError(f"{name} must be a date")
    if d < MIN_DATE or d > MAX_DATE:
        lo, hi = MIN_DATE.isoformat(), MAX_DATE.isoformat()
        raise ValueError(f"{name} must be between {lo} and {hi}")


@dataclass(frozen=True)
class AgeSpec:
    time_field: str = "modified"
    older_than: AgeAmount | None = None
    newer_than: AgeAmount | None = None
    date_from: date | None = None
    date_to: date | None = None

    def __post_init__(self) -> None:
        if self.time_field not in TIME_FIELDS:
            raise ValueError(f"unknown time field: {self.time_field!r}")
        for name in ("older_than", "newer_than"):
            v = getattr(self, name)
            if v is not None and not isinstance(v, AgeAmount):
                raise ValueError(f"{name} must be an AgeAmount")
        _check_date("date_from", self.date_from)
        _check_date("date_to", self.date_to)
        both = self.date_from is not None and self.date_to is not None
        if both and self.date_from > self.date_to:  # type: ignore[operator]
            raise ValueError("date_from must not be after date_to")

    @property
    def has_condition(self) -> bool:
        return any(
            v is not None for v in (self.older_than, self.newer_than, self.date_from, self.date_to)
        )


# ---------------------------------------------------------------------------------------------
# Resolution
# ---------------------------------------------------------------------------------------------


def cutoff_ns(
    amount: AgeAmount,
    reference_ns: int,
    *,
    to_local: LocalToNs = system_local_to_ns,
    from_local: NsToLocal = system_ns_to_local,
) -> int:
    """Instant that is ``amount`` before ``reference_ns``.

    Days and weeks are exact elapsed time. Months and years use calendar arithmetic on the local
    wall clock of the reference (day clamped to the month length, time of day kept).
    """
    if not isinstance(amount, AgeAmount):
        raise ValueError("amount must be an AgeAmount")
    if not _is_int(reference_ns) or reference_ns <= 0:
        raise ValueError("reference_ns must be a positive integer")
    if amount.unit == "days":
        return reference_ns - amount.value * NS_PER_DAY
    if amount.unit == "weeks":
        return reference_ns - amount.value * 7 * NS_PER_DAY
    months = amount.value * (12 if amount.unit == "years" else 1)
    local = from_local(reference_ns)
    total = local.year * 12 + (local.month - 1) - months
    year, month0 = divmod(total, 12)
    month = month0 + 1
    if year < 1:
        raise ValueError("cutoff out of range")
    day = min(local.day, calendar.monthrange(year, month)[1])
    shifted = local.replace(year=year, month=month, day=day)
    # Sub-microsecond remainder of the reference is carried over exactly.
    return to_local(shifted) + reference_ns % 1000


def _day_start_ns(d: date, to_local: LocalToNs) -> int:
    return to_local(datetime(d.year, d.month, d.day))


def resolve_bounds(
    spec: AgeSpec,
    reference_ns: int,
    *,
    to_local: LocalToNs = system_local_to_ns,
    from_local: NsToLocal = system_ns_to_local,
) -> tuple[int | None, int | None]:
    """Intersect all conditions into ``(lo_ns inclusive, hi_ns exclusive)``.

    Raises ValueError for an empty or impossible interval, or a spec with no condition.
    """
    if not isinstance(spec, AgeSpec):
        raise ValueError("spec must be an AgeSpec")
    if not _is_int(reference_ns) or reference_ns <= 0:
        raise ValueError("reference_ns must be a positive integer")
    if not spec.has_condition:
        raise ValueError("at least one age or date condition is required")

    los: list[int] = []
    his: list[int] = []
    if spec.newer_than is not None:
        los.append(
            cutoff_ns(spec.newer_than, reference_ns, to_local=to_local, from_local=from_local)
        )
    if spec.date_from is not None:
        los.append(_day_start_ns(spec.date_from, to_local))
    if spec.older_than is not None:
        his.append(
            cutoff_ns(spec.older_than, reference_ns, to_local=to_local, from_local=from_local)
        )
    if spec.date_to is not None:
        his.append(_day_start_ns(spec.date_to + timedelta(days=1), to_local))

    lo = max(los) if los else None
    hi = min(his) if his else None
    if (lo is not None and hi is not None and lo >= hi) or (lo is not None and lo > reference_ns):
        raise ValueError("this age/date filter cannot match any file")
    if hi is not None and hi <= 0:
        raise ValueError("this age/date filter cannot match any file")
    return lo, hi


def timestamp_matches(ts: object, lo_ns: int | None, hi_ns: int | None, reference_ns: int) -> bool:
    """Core of ``AgeFilter.matches`` for an ON filter. Unknown/zero/negative/future -> False."""
    if not _is_int(ts) or ts <= 0:  # type: ignore[operator]
        return False
    if ts > reference_ns:  # type: ignore[operator]
        return False
    if lo_ns is not None and ts < lo_ns:  # type: ignore[operator]
        return False
    if hi_ns is not None and ts >= hi_ns:  # type: ignore[operator]
        return False
    return True


# ---------------------------------------------------------------------------------------------
# Creation time
# ---------------------------------------------------------------------------------------------


def created_ns(st: Any) -> int | None:
    """Birth (creation) time of a stat result in epoch ns, or None when unavailable."""
    v = getattr(st, "st_birthtime_ns", None)
    if v is not None:
        return int(v) if _is_int(v) else None
    f = getattr(st, "st_birthtime", None)
    if f is not None:
        try:
            return round(f * 1e9)
        except (TypeError, ValueError, OverflowError):
            return None
    if sys.platform == "win32":
        c = getattr(st, "st_ctime_ns", None)
        return c if _is_int(c) else None
    return None


def created_time_supported() -> bool:
    """True when this platform exposes a real creation time."""
    if sys.platform == "win32":
        return True
    return hasattr(os.stat_result, "st_birthtime_ns") or hasattr(os.stat_result, "st_birthtime")


# ---------------------------------------------------------------------------------------------
# Histogram helpers
# ---------------------------------------------------------------------------------------------


def preset_edges(
    reference_ns: int,
    *,
    to_local: LocalToNs = system_local_to_ns,
    from_local: NsToLocal = system_ns_to_local,
) -> tuple[int, int, int, int, int]:
    """Cutoffs for the presets 30d, 90d, 6m, 1y, 2y (strictly decreasing)."""
    e = tuple(
        cutoff_ns(AgeAmount(v, u), reference_ns, to_local=to_local, from_local=from_local)
        for v, u in PRESETS.values()
    )
    return e  # type: ignore[return-value]


def bucket_index(ts: object, reference_ns: int, edges: tuple[int, ...]) -> int:
    """Index into ``BUCKETS``. Unknown, <=0 and future timestamps -> 0.

    A timestamp exactly at an edge belongs to the younger bucket (``older than`` is strict).
    """
    if not _is_int(ts) or ts <= 0 or ts > reference_ns:  # type: ignore[operator]
        return 0
    for i, edge in enumerate(edges):
        if ts >= edge:  # type: ignore[operator]
            return i + 1
    return len(edges) + 1


# ---------------------------------------------------------------------------------------------
# Display
# ---------------------------------------------------------------------------------------------


def spec_to_json(
    spec: AgeSpec,
    reference_ns: int,
    *,
    tz_name: str | None = None,
    utc_offset_min: int | None = None,
) -> str:
    """Normalised spec plus zone info at the reference. Display only, never used to decide."""
    if tz_name is None or utc_offset_min is None:
        aware = datetime.fromtimestamp(reference_ns // NS_PER_S).astimezone()
        if tz_name is None:
            tz_name = aware.tzname() or ""
        if utc_offset_min is None:
            off = aware.utcoffset()
            utc_offset_min = int(off.total_seconds() // 60) if off is not None else 0

    def amt(a: AgeAmount | None) -> dict[str, Any] | None:
        return None if a is None else {"value": a.value, "unit": a.unit}

    doc = {
        "time_field": spec.time_field,
        "older_than": amt(spec.older_than),
        "newer_than": amt(spec.newer_than),
        "date_from": spec.date_from.isoformat() if spec.date_from else None,
        "date_to": spec.date_to.isoformat() if spec.date_to else None,
        "tz_name": tz_name,
        "utc_offset_min": utc_offset_min,
    }
    return json.dumps(doc, sort_keys=True, separators=(",", ":"))


def _fmt_instant(dt: datetime) -> str:
    s = f"{dt.day} {_MONTHS[dt.month - 1]} {dt.year}"
    if (dt.hour, dt.minute, dt.second, dt.microsecond) != (0, 0, 0, 0):
        s += f" {dt.hour:02d}:{dt.minute:02d}"
    return s


def describe(
    mode: Any,
    time_field: Any,
    lo_ns: int | None,
    hi_ns: int | None,
    spec_json: str = "{}",
    *,
    from_local: NsToLocal = system_ns_to_local,
) -> str:
    """Plain-language summary of a stored filter."""
    del spec_json  # display-only payload; the summary is built from the decisive bounds
    mode_v = getattr(mode, "value", mode)
    if mode_v != "on" or (lo_ns is None and hi_ns is None):
        return "No age or date restriction."
    field_v = getattr(time_field, "value", time_field)
    what = "created" if field_v == "created" else "last modified"
    try:
        lo_s = _fmt_instant(from_local(lo_ns)) if lo_ns is not None else None
        hi_s = _fmt_instant(from_local(hi_ns)) if hi_ns is not None else None
    except ValueError:
        return "An age or date restriction is active."
    if lo_s is not None and hi_s is not None:
        cond = f"{what} on or after {lo_s} and before {hi_s}"
    elif hi_s is not None:
        cond = f"{what} before {hi_s}"
    else:
        cond = f"{what} on or after {lo_s}"
    return (
        f"Only files {cond} will be sorted or quarantined. "
        "All other files are left untouched."
    )


__all__ = [
    "BUCKETS",
    "MAX_AMOUNT",
    "MAX_DATE",
    "MIN_DATE",
    "PRESETS",
    "UNITS",
    "AgeAmount",
    "AgeSpec",
    "LocalToNs",
    "NsToLocal",
    "bucket_index",
    "created_ns",
    "created_time_supported",
    "cutoff_ns",
    "describe",
    "preset_edges",
    "resolve_bounds",
    "spec_to_json",
    "system_local_to_ns",
    "system_ns_to_local",
    "timestamp_matches",
]
