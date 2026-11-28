"""Provider lookup (lazy imports), remote gate, and output validation (section 3.7)."""

from __future__ import annotations

import importlib
import math
from collections.abc import Callable, Iterable
from typing import Any

from filesorter.classifier.base import Classifier, FileDescriptor, SettingsLike
from filesorter.classifier.redaction import build_descriptor
from filesorter.classifier.rules_provider import RulesProvider
from filesorter.errors import ConfigError, ProviderUnavailable
from filesorter.models import Action, FileRecord, Suggestion

OTHER = "Other"
# Providers known to be remote; gated before their module is even imported.
REMOTE_PROVIDERS = frozenset({"claude_cli"})
_LAZY_MODULES = {
    "ollama": "filesorter.classifier.ollama_provider",
    "claude_cli": "filesorter.classifier.claude_cli_provider",
}
_EXTRA: dict[str, Callable[[Any], Classifier]] = {}


def register_provider(name: str, factory: Callable[[Any], Classifier]) -> None:
    """Register an extra provider factory (used by tests)."""
    _EXTRA[name] = factory


def unregister_provider(name: str) -> None:
    _EXTRA.pop(name, None)


def get_provider(name: str, cfg: Any = None, allow_remote: bool = False) -> Classifier:
    """Return a provider by name.

    Lazy modules must expose ``create_provider(cfg) -> Classifier``. A missing module raises
    ``ProviderUnavailable``. Any provider with ``is_local=False`` needs ``allow_remote=True``.
    """
    if name in REMOTE_PROVIDERS and not allow_remote:
        raise ConfigError("REMOTE_AI_NOT_ENABLED")
    if name == "rules":
        provider: Classifier = RulesProvider()
    elif name in _EXTRA:
        provider = _EXTRA[name](cfg)
    elif name in _LAZY_MODULES:
        try:
            mod = importlib.import_module(_LAZY_MODULES[name])
        except ImportError as exc:
            raise ProviderUnavailable(f"provider {name!r} is not available: {exc}") from exc
        factory = getattr(mod, "create_provider", None)
        if factory is None:
            raise ProviderUnavailable(f"provider {name!r} has no create_provider()")
        provider = factory(cfg)
    else:
        raise ProviderUnavailable(f"unknown provider {name!r}")
    if not provider.is_local and not allow_remote:
        raise ConfigError("REMOTE_AI_NOT_ENABLED")
    return provider


def validate_suggestions(
    suggestions: Iterable[Suggestion],
    taxonomy: list[str],
    quarantine_min_confidence: float = 0.9,
    valid_ids: set[int] | None = None,
) -> list[Suggestion]:
    """Clamp and sanitise provider output. Drops unknown ids and duplicates."""
    out: list[Suggestion] = []
    seen: set[int] = set()
    for s in suggestions:
        if valid_ids is not None and s.file_id not in valid_ids:
            continue
        if s.file_id in seen:
            continue
        seen.add(s.file_id)
        try:
            action = s.action if isinstance(s.action, Action) else Action(s.action)
        except ValueError:
            action = Action.KEEP
        try:
            conf = float(s.confidence)
        except (TypeError, ValueError):
            conf = 0.0
        if math.isnan(conf):
            conf = 0.0
        conf = min(1.0, max(0.0, conf))
        category = s.category if s.category in taxonomy else OTHER
        rationale = s.rationale
        if action is Action.QUARANTINE and conf < quarantine_min_confidence:
            action = Action.KEEP
            rationale = f"{rationale} (quarantine downgraded: low confidence)".strip()
        out.append(
            Suggestion(s.file_id, category, action, conf, str(rationale)[:200], s.source)
        )
    return out


def classify_records(
    provider: Classifier,
    records: list[FileRecord],
    settings: SettingsLike,
    taxonomy: list[str],
    quarantine_min_confidence: float = 0.9,
) -> list[Suggestion]:
    """Describe (redacted), classify, validate, and map back to database file ids.

    Only ``selected`` records are accepted; a non-selected record raises.
    """
    descriptors: list[FileDescriptor] = []
    id_map: dict[int, int] = {}
    for i, rec in enumerate(records):
        descriptors.append(build_descriptor(rec, settings, provider.is_local, local_id=i))
        id_map[i] = rec.id
    raw = provider.classify(descriptors, list(taxonomy))
    clean = validate_suggestions(raw, taxonomy, quarantine_min_confidence, set(id_map))
    return [
        Suggestion(id_map[s.file_id], s.category, s.action, s.confidence, s.rationale, s.source)
        for s in clean
    ]
