"""Pydantic request/response models for every endpoint in plan section 4."""

from __future__ import annotations

import re
from datetime import UTC, date, datetime
from typing import Any, Literal

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    RootModel,
    StrictInt,
    field_validator,
    model_validator,
)

from filesorter import agefilter
from filesorter.config import MODEL_ID_RE, PROVIDERS
from filesorter.extfilter import parse_allow_list
from filesorter.models import (
    AGE_FILTER_OFF,
    AgeFilter,
    AgeFilterMode,
    Effort,
    ExtFilter,
    ExtFilterMode,
    TimeField,
)

_EFFORTS = {e.value for e in Effort}
_DRIVE_RE = re.compile(r"^[A-Za-z]:")


class _Strict(BaseModel):
    model_config = ConfigDict(extra="forbid")


# ---- generic ----

class HealthOut(BaseModel):
    ok: bool
    version: str


class CsrfOut(BaseModel):
    token: str


class JobProgress(BaseModel):
    done: int = 0
    total: int = 0


class JobStatus(BaseModel):
    job_id: str
    kind: str = ""
    status: Literal["queued", "running", "completed", "failed", "cancelled"]
    progress: JobProgress = JobProgress()
    result: Any = None
    error: str | None = None


class JobRef(BaseModel):
    job_id: str


# ---- roots ----

class RootValidateRequest(_Strict):
    path: str = Field(max_length=4096)


class RootValidateResponse(BaseModel):
    ok: bool
    normalized: str | None = None
    reasons: list[str] = []


# ---- scans (v2 extension filter) ----

class ExtFilterIn(_Strict):
    mode: Literal["allow", "all"]
    extensions: list[str] = []

    @field_validator("extensions")
    @classmethod
    def _norm(cls, v: list[str]) -> list[str]:
        return sorted(parse_allow_list(v))  # raises ValueError on invalid -> 422

    @model_validator(mode="after")
    def _check_mode(self) -> ExtFilterIn:
        if self.mode == "allow" and not self.extensions:
            raise ValueError("mode 'allow' needs at least one extension")
        if self.mode == "all" and self.extensions:
            raise ValueError("mode 'all' must not list extensions")
        return self

    def to_model(self) -> ExtFilter:
        return ExtFilter(ExtFilterMode(self.mode), frozenset(self.extensions))


_ISO_DATE_RE = r"^\d{4}-\d{2}-\d{2}$"


def ns_to_iso(ns: object) -> str | None:
    """Epoch ns -> ISO-8601 UTC string (microsecond precision), or None when unknown/invalid.

    Raw epoch-ns integers exceed JS's 2^53 and are never sent to the browser as numbers.
    """
    if type(ns) is not int or ns <= 0:
        return None
    try:
        secs, rem = divmod(ns, 10**9)
        dt = datetime.fromtimestamp(secs, tz=UTC).replace(microsecond=rem // 1000)
    except (OverflowError, OSError, ValueError):
        return None
    return dt.isoformat(timespec="microseconds").replace("+00:00", "Z")


class AgeAmountIn(_Strict):
    value: StrictInt
    unit: Literal["days", "weeks", "months", "years"]

    @model_validator(mode="after")
    def _range(self) -> AgeAmountIn:
        if self.value < 1:
            raise ValueError("amount must be at least 1")
        if self.value > agefilter.MAX_AMOUNT[self.unit]:
            raise ValueError(
                f"amount too large (max {agefilter.MAX_AMOUNT[self.unit]} {self.unit})"
            )
        return self

    def to_amount(self) -> agefilter.AgeAmount:
        return agefilter.AgeAmount(self.value, self.unit)


class AgeFilterIn(_Strict):
    """Optional age/date filter of a scan (plan 05 section 1.2). Absent or ``off`` = no limit."""

    mode: Literal["off", "on"] = "off"
    time_field: Literal["modified", "created"] = "modified"
    older_than: AgeAmountIn | None = None
    newer_than: AgeAmountIn | None = None
    date_from: str | None = Field(default=None, pattern=_ISO_DATE_RE, max_length=10)
    date_to: str | None = Field(default=None, pattern=_ISO_DATE_RE, max_length=10)
    # Browser UTC offset in minutes (east positive), only used for a time-zone mismatch hint.
    client_utc_offset_min: int | None = Field(default=None, ge=-840, le=840)

    def _conditions(self) -> list[object]:
        return [self.older_than, self.newer_than, self.date_from, self.date_to]

    @model_validator(mode="after")
    def _check(self) -> AgeFilterIn:
        has = any(c is not None for c in self._conditions())
        if self.mode == "off" and has:
            raise ValueError("mode 'off' must not have any age or date condition")
        if self.mode == "on" and not has:
            raise ValueError("mode 'on' needs at least one age or date condition")
        self._spec()  # ValueError (bad calendar date, from > to, range) -> 422
        return self

    def _spec(self) -> agefilter.AgeSpec:
        def parse(v: str | None) -> date | None:
            return None if v is None else date.fromisoformat(v)  # ValueError on 2025-02-30

        return agefilter.AgeSpec(
            time_field=self.time_field,
            older_than=self.older_than.to_amount() if self.older_than else None,
            newer_than=self.newer_than.to_amount() if self.newer_than else None,
            date_from=parse(self.date_from),
            date_to=parse(self.date_to),
        )

    @property
    def is_on(self) -> bool:
        return self.mode == "on"

    def to_model(self, reference_ns: int) -> tuple[AgeFilter, str]:
        """Resolve against ``reference_ns`` (captured once by the caller).

        Raises ValueError for anything that cannot be a usable filter (the route maps it to 422).
        """
        if not self.is_on:
            return AGE_FILTER_OFF, "{}"
        if self.time_field == "created" and not agefilter.created_time_supported():
            raise ValueError("creation time is not available on this system; use 'modified'")
        spec = self._spec()
        lo, hi = agefilter.resolve_bounds(spec, reference_ns)
        flt = AgeFilter(AgeFilterMode.ON, TimeField(self.time_field), lo, hi, reference_ns)
        return flt, agefilter.spec_to_json(spec, reference_ns)


class ScanOptions(_Strict):
    include_hidden: bool = True
    max_depth: int | None = Field(default=None, ge=0, le=64)
    exclude_globs: list[str] = Field(default=[], max_length=100)

    @field_validator("exclude_globs")
    @classmethod
    def _globs(cls, v: list[str]) -> list[str]:
        for g in v:
            if not g or len(g) > 256:
                raise ValueError("invalid exclude glob")
        return v


class PrescanRequest(_Strict):
    root: str = Field(max_length=4096)
    options: ScanOptions = ScanOptions()
    # Optional: the census itself is never restricted (the histogram needs every file); a given
    # filter is only validated and echoed back resolved, so the UI can show errors early.
    age_filter: AgeFilterIn = AgeFilterIn()


class ExtCount(BaseModel):
    ext: str
    count: int
    bytes: int


class PrescanResult(BaseModel):
    extensions: list[ExtCount]
    total_files: int
    protected_skipped: int
    truncated: bool
    protected_items: list[dict[str, str]] = []
    protected_total: int = 0
    root_protected: dict[str, str] | None = None


class ScanCreate(_Strict):
    root: str = Field(max_length=4096)
    options: ScanOptions = ScanOptions()
    ext_filter: ExtFilterIn  # required: omitting it is a 422
    age_filter: AgeFilterIn = AgeFilterIn()  # optional (Q3): omitted = off = no restriction


class ScanCreated(BaseModel):
    scan_id: int
    job_id: str
    age_filter: dict[str, Any] | None = None


class ScanOut(BaseModel):
    id: int
    root_path: str
    status: str
    started_at: str | None = None
    finished_at: str | None = None
    file_count: int = 0
    skipped_count: int = 0
    error_count: int = 0
    filtered_count: int = 0
    partial_bundle_count: int = 0
    ext_filter: ExtFilterIn | None = None
    age_filtered_count: int = 0
    age_filter: dict[str, Any] | None = None


class PlanRequest(_Strict):
    provider: str | None = None
    model: str | None = None
    effort: str | None = None

    @field_validator("provider")
    @classmethod
    def _provider(cls, v: str | None) -> str | None:
        if v is not None and v not in PROVIDERS:
            raise ValueError(f"provider must be one of {PROVIDERS}")
        return v

    @field_validator("model")
    @classmethod
    def _model(cls, v: str | None) -> str | None:
        if v is not None and not MODEL_ID_RE.match(v):
            raise ValueError("invalid model id")
        return v

    @field_validator("effort")
    @classmethod
    def _effort(cls, v: str | None) -> str | None:
        if v is not None and v not in _EFFORTS:
            raise ValueError(f"effort must be one of {sorted(_EFFORTS)}")
        return v


class PlanReport(BaseModel):
    provider_used: str
    fallback_count: int = 0
    warnings: list[str] = []


# ---- proposals ----

def check_relative_dest(v: str) -> str:
    """Destination overrides must be relative, drive-less and free of ``..``."""
    if not v or len(v) > 1024:
        raise ValueError("dest_rel_path must be a non-empty relative path")
    if v.startswith(("/", "\\")) or _DRIVE_RE.match(v) or "\x00" in v:
        raise ValueError("dest_rel_path must be relative (no absolute path or drive letter)")
    if any(part == ".." for part in re.split(r"[\\/]", v)):
        raise ValueError("dest_rel_path must not contain '..'")
    return v


class ProposalPatch(_Strict):
    user_status: Literal["pending", "approved", "rejected"] | None = None
    category: str | None = Field(default=None, max_length=100)
    dest_rel_path: str | None = None
    action: Literal["move", "quarantine", "keep"] | None = None

    @field_validator("dest_rel_path")
    @classmethod
    def _dest(cls, v: str | None) -> str | None:
        return None if v is None else check_relative_dest(v)


class ProposalFilter(_Strict):
    scan_id: int
    user_status: str | None = None
    guard_status: str | None = None
    action: str | None = None
    category: str | None = None
    q: str | None = Field(default=None, max_length=200)


class ProposalBulk(_Strict):
    ids: list[int] | None = Field(default=None, max_length=100_000)
    filter: ProposalFilter | None = None
    user_status: Literal["approved", "rejected"]

    @model_validator(mode="after")
    def _one_of(self) -> ProposalBulk:
        if (self.ids is None) == (self.filter is None):
            raise ValueError("give exactly one of 'ids' or 'filter'")
        return self


class BulkResult(BaseModel):
    updated: int
    skipped_blocked: int = 0
    skipped_other: int = 0


class Page(BaseModel):
    items: list[Any]
    total: int
    page: int
    page_size: int


# ---- batches / quarantine ----

class BatchCreate(_Strict):
    scan_id: int


class BatchCreated(BaseModel):
    batch_id: int | None = None
    job_id: str


class QuarantineRestoreRequest(_Strict):
    ids: list[int] = Field(min_length=1, max_length=100_000)


class QuarantinePurgeRequest(_Strict):
    ids: list[int] = Field(min_length=1, max_length=100_000)
    confirm: str = Field(max_length=64)


# ---- settings / providers ----

class SettingsUpdate(RootModel[dict[str, Any]]):
    """Partial settings update; the route merges it into current settings and re-validates
    through ``config.Settings`` (which holds the v2 Claude fields and their validators)."""


class ProviderInfo(BaseModel):
    name: str
    is_local: bool
    available: bool
    reason: str | None = None
    models_presets: list[str] | None = None
    efforts: list[str] | None = None
    flags_missing: list[str] | None = None
