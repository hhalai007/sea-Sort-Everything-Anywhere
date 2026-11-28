"""Exception hierarchy for filesorter."""

from __future__ import annotations

from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from filesorter.models import Verdict


class FileSorterError(Exception):
    """Base class for all filesorter errors."""


class GuardBlocked(FileSorterError):
    """The guard blocked an action. Carries the verdict."""

    def __init__(self, verdict: Verdict, message: str | None = None) -> None:
        self.verdict = verdict
        if message is None:
            codes = ", ".join(f.code.value for f in verdict.findings if f.severity == "block")
            message = f"blocked by guard: {codes}" if codes else "blocked by guard"
        super().__init__(message)


class VerificationError(FileSorterError):
    """Size or hash verification failed."""


class DestinationExists(FileSorterError):
    """The destination already exists; nothing is ever overwritten."""


class JournalError(FileSorterError):
    """Journal inconsistency or invalid journal transition."""


class ConfigError(FileSorterError):
    """Invalid configuration or disallowed configuration state."""


class RootRefused(FileSorterError):
    """A scan root was refused by validation."""


class ProviderUnavailable(FileSorterError):
    """A classifier provider cannot be used."""
