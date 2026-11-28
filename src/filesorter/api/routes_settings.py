"""Settings and provider routes.

``PUT /api/settings`` merges the partial update into the current settings and validates the result
through ``config.Settings`` (model id regex, effort enum, loopback Ollama URL, ``claude.exe`` path,
and the rule that ``provider=claude_cli`` needs ``allow_remote_ai``). Only a fully valid result is
saved and published to ``app.state.settings``.
"""

from __future__ import annotations

import logging
import sqlite3
from typing import Annotated, Any

from fastapi import APIRouter, Depends, HTTPException, Request

from filesorter import config
from filesorter.api.deps import get_conn, get_settings
from filesorter.api.schemas import ProviderInfo, SettingsUpdate
from filesorter.config import CLAUDE_MODEL_PRESETS, Settings
from filesorter.errors import ConfigError
from filesorter.models import Effort

log = logging.getLogger("filesorter.api")

router = APIRouter()

_OLLAMA_TIMEOUT_S = 1.0


@router.get("/api/settings")
def read_settings(settings: Annotated[Settings, Depends(get_settings)]) -> dict[str, Any]:
    return settings.model_dump(mode="json")


def _live_folder_reason(conn: sqlite3.Connection) -> str | None:
    """Why the sorted/quarantine folder names are in use (None if nothing depends on them)."""
    row = conn.execute(
        "SELECT COUNT(*) FROM quarantine WHERE restored_at IS NULL AND purged_at IS NULL"
    ).fetchone()
    if row[0]:
        return f"{row[0]} file(s) are still in quarantine"
    row = conn.execute(
        "SELECT COUNT(*) FROM journal j WHERE j.op IN ('move','quarantine') "
        "AND j.state = 'committed' AND j.reversible = 1 "
        "AND NOT EXISTS (SELECT 1 FROM quarantine q "
        "WHERE q.journal_id = j.id AND q.purged_at IS NOT NULL)"
    ).fetchone()
    if row[0]:
        return f"{row[0]} completed move(s) can still be undone"
    return None


@router.put("/api/settings")
def update_settings(
    body: SettingsUpdate,
    request: Request,
    settings: Annotated[Settings, Depends(get_settings)],
    conn: Annotated[sqlite3.Connection, Depends(get_conn)],
) -> dict[str, Any]:
    merged = {**settings.model_dump(mode="json"), **body.root}
    try:
        new = Settings(**merged)
    except ConfigError as e:
        raise HTTPException(status_code=422, detail=str(e)) from e
    if (new.sorted_dir != settings.sorted_dir) or (new.quarantine_dir != settings.quarantine_dir):
        reason = _live_folder_reason(conn)
        if reason:
            raise HTTPException(
                status_code=409,
                detail=(
                    "cannot change the sorted or quarantine folder name now: "
                    f"{reason}. Restore quarantined files or undo the completed batches first."
                ),
            )
    try:
        config.save(new)
    except (ConfigError, OSError) as e:
        log.exception("could not save settings")
        raise HTTPException(status_code=500, detail=f"could not save settings: {e}") from e
    request.app.state.settings = new
    return new.model_dump(mode="json")


# ---- providers ---------------------------------------------------------------------------


def check_ollama(url: str) -> tuple[bool, str]:
    """Short loopback reachability check (the URL is validated as loopback by Settings)."""
    import httpx

    try:
        r = httpx.get(url.rstrip("/") + "/api/tags", timeout=_OLLAMA_TIMEOUT_S)
    except httpx.HTTPError as e:
        return False, f"Ollama not reachable at {url}: {type(e).__name__}"
    if r.status_code != 200:
        return False, f"Ollama answered HTTP {r.status_code}"
    return True, "ok"


def _claude_detect(request: Request, settings: Settings) -> dict[str, Any]:
    from filesorter.classifier.claude_cli_provider import ClaudeCliProvider, default_exe_resolver

    cache: dict[str | None, ClaudeCliProvider] = getattr(
        request.app.state, "claude_probe_cache", None
    ) or {}
    request.app.state.claude_probe_cache = cache
    prov = cache.get(settings.claude_cli_path)
    if prov is None:
        prov = ClaudeCliProvider(exe_path_resolver=default_exe_resolver(settings.claude_cli_path))
        cache[settings.claude_cli_path] = prov
    return prov.detect()


@router.get("/api/providers", response_model=list[ProviderInfo])
def list_providers(
    request: Request, settings: Annotated[Settings, Depends(get_settings)]
) -> list[ProviderInfo]:
    out = [ProviderInfo(name="rules", is_local=True, available=True, reason="always available")]

    ok, reason = check_ollama(settings.ollama_url)
    out.append(ProviderInfo(name="ollama", is_local=True, available=ok, reason=reason))

    try:
        d = _claude_detect(request, settings)
        available = bool(d.get("available"))
        reason = d.get("reason") or None
        missing = list(d.get("flags_missing") or [])
    except Exception as e:  # noqa: BLE001 - a probe problem must never break the endpoint
        available, reason, missing = False, f"{type(e).__name__}: {e}", []
    out.append(
        ProviderInfo(
            name="claude_cli",
            is_local=False,
            available=available,
            reason=reason,
            models_presets=list(CLAUDE_MODEL_PRESETS),
            efforts=[e.value for e in Effort],
            flags_missing=missing,
        )
    )
    return out
