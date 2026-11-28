"""Shared contracts: enums and frozen dataclasses. Frozen after T02."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Literal

from filesorter import agefilter
from filesorter.extfilter import ext_of


class Action(str, Enum):
    MOVE = "move"
    QUARANTINE = "quarantine"
    KEEP = "keep"


class GuardStatus(str, Enum):
    OK = "ok"
    WARN = "warn"
    BLOCKED = "blocked"


class UserStatus(str, Enum):
    PENDING = "pending"
    APPROVED = "approved"
    REJECTED = "rejected"
    EXECUTED = "executed"
    FAILED = "failed"
    STALE = "stale"


class JournalOp(str, Enum):
    MOVE = "move"
    QUARANTINE = "quarantine"
    RESTORE = "restore"
    UNDO_MOVE = "undo_move"
    PURGE = "purge"
    MKDIR = "mkdir"
    RMDIR = "rmdir"


class JournalState(str, Enum):
    PLANNED = "planned"
    COPYING = "copying"
    COPIED = "copied"
    VERIFIED = "verified"
    COMMITTED = "committed"
    FAILED = "failed"
    ROLLED_BACK = "rolled_back"
    UNDONE = "undone"


class BundleKind(str, Enum):
    HTML_ASSETS = "html_assets"
    SIDECAR = "sidecar"
    SPLIT_ARCHIVE = "split_archive"
    APP_FOLDER = "app_folder"
    CUE_BIN = "cue_bin"
    SHAPEFILE = "shapefile"
    PROJECT = "project"


class GuardCode(str, Enum):
    OUTSIDE_ROOT = "OUTSIDE_ROOT"
    REPARSE_POINT = "REPARSE_POINT"
    LOCKED = "LOCKED"
    SYSTEM_FILE = "SYSTEM_FILE"
    PROTECTED_LOCATION = "PROTECTED_LOCATION"
    CLOUD_PLACEHOLDER = "CLOUD_PLACEHOLDER"
    DEST_EXISTS = "DEST_EXISTS"
    DISK_SPACE = "DISK_SPACE"
    PATH_TOO_LONG = "PATH_TOO_LONG"
    ILLEGAL_NAME = "ILLEGAL_NAME"
    BUNDLE_BREAK = "BUNDLE_BREAK"
    CHANGED_SINCE_SCAN = "CHANGED_SINCE_SCAN"
    RECENTLY_MODIFIED = "RECENTLY_MODIFIED"
    SAME_PATH = "SAME_PATH"
    DEST_PROTECTED = "DEST_PROTECTED"
    READ_ONLY = "READ_ONLY"
    EXTENSION_NOT_SELECTED = "EXTENSION_NOT_SELECTED"
    BUNDLE_PARTIAL_SELECTION = "BUNDLE_PARTIAL_SELECTION"
    EXTENSION_CHANGED = "EXTENSION_CHANGED"
    AGE_OUT_OF_RANGE = "AGE_OUT_OF_RANGE"
    BUNDLE_PARTIAL_AGE = "BUNDLE_PARTIAL_AGE"


class ExtFilterMode(str, Enum):
    ALLOW = "allow"
    ALL = "all"


class AgeFilterMode(str, Enum):
    OFF = "off"
    ON = "on"


class TimeField(str, Enum):
    MODIFIED = "modified"
    CREATED = "created"


class Effort(str, Enum):
    LOW = "low"
    MEDIUM = "medium"
    HIGH = "high"
    XHIGH = "xhigh"
    MAX = "max"


@dataclass(frozen=True)
class ExtFilter:
    """Extension allow-list. ``mode=all`` allows everything."""

    mode: ExtFilterMode
    extensions: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        if not isinstance(self.mode, ExtFilterMode):
            raise ValueError("mode must be an ExtFilterMode")
        if not isinstance(self.extensions, frozenset):
            raise ValueError("extensions must be a frozenset")
        if self.mode is ExtFilterMode.ALLOW and not self.extensions:
            raise ValueError("allow mode requires at least one extension")

    def allows(self, name: str) -> bool:
        """True if a file with this *name* is allowed (matched by last suffix).

        The argument is always treated as a file name, never as a bare extension, so a file
        literally named ``.pdf`` has no extension. Use ``allows_ext`` for a normalised extension.
        """
        if self.mode is ExtFilterMode.ALL:
            return True
        return ext_of(name) in self.extensions

    def allows_ext(self, ext: str) -> bool:
        """True if an already-normalised extension (``".pdf"`` or ``""``) is allowed."""
        if self.mode is ExtFilterMode.ALL:
            return True
        return ext in self.extensions


def _is_pos_int(v: object) -> bool:
    return type(v) is int and v > 0


@dataclass(frozen=True)
class AgeFilter:
    """Resolved age/date filter: ``[lo_ns, hi_ns)`` in UTC epoch ns, fixed at ``reference_ns``.

    ``mode=off`` means no restriction. Unknown, zero, negative and future timestamps never match
    an ON filter (fail closed).
    """

    mode: AgeFilterMode
    time_field: TimeField = TimeField.MODIFIED
    lo_ns: int | None = None  # inclusive
    hi_ns: int | None = None  # exclusive
    reference_ns: int | None = None

    def __post_init__(self) -> None:
        if not isinstance(self.mode, AgeFilterMode):
            raise ValueError("mode must be an AgeFilterMode")
        if not isinstance(self.time_field, TimeField):
            raise ValueError("time_field must be a TimeField")
        if self.mode is AgeFilterMode.OFF:
            if self.lo_ns is not None or self.hi_ns is not None or self.reference_ns is not None:
                raise ValueError("an off age filter must not carry bounds or a reference")
            return
        if not _is_pos_int(self.reference_ns):
            raise ValueError("reference_ns must be a positive integer")
        if self.lo_ns is None and self.hi_ns is None:
            raise ValueError("an on age filter needs at least one bound")
        for v in (self.lo_ns, self.hi_ns):
            if v is not None and type(v) is not int:
                raise ValueError("bounds must be integers")
        if self.lo_ns is not None and self.hi_ns is not None and self.lo_ns >= self.hi_ns:
            raise ValueError("lo_ns must be less than hi_ns")

    def timestamp_of(self, mtime_ns: int | None, btime_ns: int | None) -> int | None:
        """The timestamp this filter looks at (per ``time_field``)."""
        return mtime_ns if self.time_field is TimeField.MODIFIED else btime_ns

    def matches(self, mtime_ns: int | None, btime_ns: int | None) -> bool:
        if self.mode is AgeFilterMode.OFF:
            return True
        assert self.reference_ns is not None
        return agefilter.timestamp_matches(
            self.timestamp_of(mtime_ns, btime_ns), self.lo_ns, self.hi_ns, self.reference_ns
        )


AGE_FILTER_OFF = AgeFilter(AgeFilterMode.OFF)


@dataclass(frozen=True)
class FileRecord:
    id: int
    scan_id: int
    rel_path: str
    abs_path: str
    name: str
    ext: str
    size: int
    mtime_ns: int
    attributes: int
    mime_guess: str | None
    bundle_id: int | None
    protected: bool
    protect_reason: str | None
    selected: bool
    btime_ns: int | None = None


@dataclass(frozen=True)
class Suggestion:
    file_id: int
    category: str
    action: Action
    confidence: float
    rationale: str
    source: str


@dataclass(frozen=True)
class ActionRequest:
    op: JournalOp
    src: Path
    dst: Path | None
    root: Path
    size: int
    expected_mtime_ns: int
    bundle_members: tuple[Path, ...]
    ext_filter: ExtFilter  # required, no default: forgetting it must fail with TypeError
    age_filter: AgeFilter  # required, no default (fail closed): TypeError if forgotten


@dataclass(frozen=True)
class GuardFinding:
    code: GuardCode
    severity: Literal["block", "warn"]
    message: str


@dataclass(frozen=True)
class Verdict:
    status: GuardStatus
    findings: tuple[GuardFinding, ...] = ()

    @property
    def allowed(self) -> bool:
        return not any(f.severity == "block" for f in self.findings)


@dataclass(frozen=True)
class MoveResult:
    journal_id: int
    ok: bool
    error: str | None = None
