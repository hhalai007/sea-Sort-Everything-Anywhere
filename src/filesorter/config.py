"""Application settings, app-data location, and atomic load/save."""

from __future__ import annotations

import ipaddress
import json
import os
import re
import string
import tempfile
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, ValidationError, field_validator, model_validator

from filesorter.errors import ConfigError
from filesorter.extfilter import normalize_ext, parse_allow_list
from filesorter.models import Effort

CLAUDE_MODEL_PRESETS: tuple[str, ...] = (
    "claude-opus-5-5",
    "claude-sonnet-5-5",
    "claude-haiku-5-5",
)
PROVIDERS = ("rules", "ollama", "claude_cli")
SETTINGS_FILENAME = "settings.json"
MODEL_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:\[\]/-]{0,99}$")
_DEST_PLACEHOLDERS = {"category", "ext"}

DEFAULT_TAXONOMY: tuple[str, ...] = (
    "Documents", "PDFs", "Spreadsheets", "Presentations", "Images", "Videos", "Audio",
    "Archives", "Code", "Installers", "Fonts", "Ebooks", "Other",
)

DEFAULT_EXTENSION_MAP: dict[str, list[str]] = {
    "Documents": [".doc", ".docx", ".odt", ".rtf", ".txt", ".md"],
    "PDFs": [".pdf"],
    "Spreadsheets": [".xls", ".xlsx", ".ods", ".csv"],
    "Presentations": [".ppt", ".pptx", ".odp", ".key"],
    "Images": [".jpg", ".jpeg", ".png", ".gif", ".bmp", ".tif", ".tiff", ".webp", ".heic", ".svg"],
    "Videos": [".mp4", ".mkv", ".avi", ".mov", ".wmv", ".webm", ".m4v"],
    "Audio": [".mp3", ".wav", ".flac", ".aac", ".ogg", ".m4a", ".wma"],
    "Archives": [".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz"],
    "Code": [
        ".py", ".js", ".ts", ".java", ".c", ".cpp", ".h", ".cs", ".go", ".rs", ".html", ".css",
    ],
    "Installers": [".exe", ".msi", ".msix", ".dmg", ".pkg", ".deb"],
    "Fonts": [".ttf", ".otf", ".woff", ".woff2"],
    "Ebooks": [".epub", ".mobi", ".azw3"],
}


def app_home() -> Path:
    """App-data directory: ``FILESORTER_HOME`` or ``%LOCALAPPDATA%\\FileSorter``."""
    env = os.environ.get("FILESORTER_HOME")
    if env:
        return Path(env)
    local = os.environ.get("LOCALAPPDATA")
    if local:
        return Path(local) / "FileSorter"
    return Path.home() / "AppData" / "Local" / "FileSorter"


def settings_path() -> Path:
    return app_home() / SETTINGS_FILENAME


def _check_folder_name(v: str, field: str) -> str:
    if not v or v != v.strip():
        raise ValueError(f"{field} must be a non-empty name without surrounding spaces")
    if "/" in v or "\\" in v or ".." in v or ":" in v or v in (".", ".."):
        raise ValueError(f"{field} must be a plain folder name (no separators or '..')")
    if v.endswith("."):
        raise ValueError(f"{field} must not end with a dot")
    return v


def _check_model_id(v: str, field: str) -> str:
    if not isinstance(v, str) or not MODEL_ID_RE.match(v):
        raise ValueError(f"{field} is not a valid model id")
    return v


def _is_loopback_host(host: str) -> bool:
    if host.lower() == "localhost":
        return True
    try:
        return ipaddress.ip_address(host).is_loopback
    except ValueError:
        return False


class Settings(BaseModel):
    model_config = ConfigDict(extra="forbid", validate_assignment=True, validate_default=True)

    # Taxonomy and destinations
    taxonomy: list[str] = list(DEFAULT_TAXONOMY)
    extension_map: dict[str, list[str]] = {k: list(v) for k, v in DEFAULT_EXTENSION_MAP.items()}
    sorted_dir: str = "_Sorted"
    quarantine_dir: str = "_FileSorter_Quarantine"
    dest_pattern: str = "{category}"

    # Classification
    provider: str = "rules"
    ollama_url: str = "http://127.0.0.1:11434"
    ollama_model: str = "llama3.2"
    send_excerpt: bool = False
    excerpt_bytes: int = 512
    quarantine_min_confidence: float = 0.9

    # Guard
    recent_minutes: int = 10
    block_hidden: bool = False
    block_recent: bool = False
    max_path: int = 259
    allow_long_paths: bool = False
    extra_protected_names: list[str] = []

    # v2: extension filter / prescan
    default_include_extensions: list[str] = []
    prescan_max_files: int = 200_000

    # v2: remote AI (Claude CLI)
    allow_remote_ai: bool = False
    allow_remote_excerpt: bool = False
    claude_cli_path: str | None = None
    claude_model: str = "claude-haiku-5-5"
    claude_effort: str = "low"
    claude_timeout_s: int = 120
    claude_batch_size: int = 25
    claude_max_consecutive_failures: int = 3
    claude_max_turns: int = 1
    claude_max_budget_usd: float | None = None

    def __init__(self, **data: Any) -> None:
        try:
            super().__init__(**data)
        except ValidationError as e:
            raise ConfigError(_format_validation_error(e)) from e

    def __setattr__(self, name: str, value: Any) -> None:
        try:
            super().__setattr__(name, value)
        except ValidationError as e:
            raise ConfigError(_format_validation_error(e)) from e

    # ---- field validators ----

    @field_validator("taxonomy")
    @classmethod
    def _v_taxonomy(cls, v: list[str]) -> list[str]:
        if not v or len(set(v)) != len(v):
            raise ValueError("taxonomy must be non-empty and unique")
        for c in v:
            _check_folder_name(c, "taxonomy entry")
        if "Other" not in v:
            raise ValueError("taxonomy must contain 'Other'")
        return v

    @field_validator("extension_map")
    @classmethod
    def _v_extmap(cls, v: dict[str, list[str]]) -> dict[str, list[str]]:
        out: dict[str, list[str]] = {}
        for cat, exts in v.items():
            out[cat] = sorted(parse_allow_list(exts))
        return out

    @field_validator("sorted_dir")
    @classmethod
    def _v_sorted(cls, v: str) -> str:
        return _check_folder_name(v, "sorted_dir")

    @field_validator("quarantine_dir")
    @classmethod
    def _v_quar(cls, v: str) -> str:
        return _check_folder_name(v, "quarantine_dir")

    @field_validator("dest_pattern")
    @classmethod
    def _v_pattern(cls, v: str) -> str:
        if not v or "{category}" not in v:
            raise ValueError("dest_pattern must contain {category}")
        if v.startswith(("/", "\\")) or ":" in v or "\\" in v:
            raise ValueError("dest_pattern must be relative and use '/' separators")
        for _, field, _, _ in string.Formatter().parse(v):
            if field is not None and field not in _DEST_PLACEHOLDERS:
                raise ValueError(f"unknown placeholder {{{field}}} in dest_pattern")
        probe = v.format(category="X", ext="y")
        if any(part in ("..", ".") or part == "" for part in probe.split("/")):
            raise ValueError("dest_pattern must not contain '..' or empty components")
        return v

    @field_validator("provider")
    @classmethod
    def _v_provider(cls, v: str) -> str:
        if v not in PROVIDERS:
            raise ValueError(f"provider must be one of {PROVIDERS}")
        return v

    @field_validator("ollama_url")
    @classmethod
    def _v_ollama_url(cls, v: str) -> str:
        parts = urlsplit(v)
        if parts.scheme not in ("http", "https") or not parts.hostname:
            raise ValueError("ollama_url must be an http(s) URL")
        if not _is_loopback_host(parts.hostname):
            raise ValueError("ollama_url must point to a loopback address")
        return v

    @field_validator("ollama_model")
    @classmethod
    def _v_ollama_model(cls, v: str) -> str:
        return _check_model_id(v, "ollama_model")

    @field_validator("excerpt_bytes")
    @classmethod
    def _v_excerpt(cls, v: int) -> int:
        if not 0 <= v <= 4096:
            raise ValueError("excerpt_bytes must be 0..4096")
        return v

    @field_validator("quarantine_min_confidence")
    @classmethod
    def _v_conf(cls, v: float) -> float:
        if not 0.0 <= v <= 1.0:
            raise ValueError("quarantine_min_confidence must be 0..1")
        return v

    @field_validator("recent_minutes")
    @classmethod
    def _v_recent(cls, v: int) -> int:
        if v < 0:
            raise ValueError("recent_minutes must be >= 0")
        return v

    @field_validator("max_path")
    @classmethod
    def _v_maxpath(cls, v: int) -> int:
        if not 100 <= v <= 32000:
            raise ValueError("max_path must be 100..32000")
        return v

    @field_validator("extra_protected_names")
    @classmethod
    def _v_extra(cls, v: list[str]) -> list[str]:
        for n in v:
            _check_folder_name(n, "extra_protected_names entry")
        return v

    @field_validator("default_include_extensions")
    @classmethod
    def _v_default_ext(cls, v: list[str]) -> list[str]:
        return sorted(parse_allow_list(v))

    @field_validator("prescan_max_files")
    @classmethod
    def _v_prescan(cls, v: int) -> int:
        if v < 1:
            raise ValueError("prescan_max_files must be >= 1")
        return v

    @field_validator("claude_cli_path")
    @classmethod
    def _v_claude_path(cls, v: str | None) -> str | None:
        if v is None:
            return v
        p = Path(v)
        if not p.is_absolute():
            raise ValueError("claude_cli_path must be absolute")
        if p.name.lower() != "claude.exe":
            raise ValueError("claude_cli_path must point to claude.exe")
        if not p.is_file():
            raise ValueError("claude_cli_path does not exist")
        return v

    @field_validator("claude_model")
    @classmethod
    def _v_claude_model(cls, v: str) -> str:
        return _check_model_id(v, "claude_model")

    @field_validator("claude_effort")
    @classmethod
    def _v_claude_effort(cls, v: str) -> str:
        if v not in {e.value for e in Effort}:
            raise ValueError("claude_effort must be one of low, medium, high, xhigh, max")
        return v

    @field_validator("claude_timeout_s")
    @classmethod
    def _v_timeout(cls, v: int) -> int:
        if not 10 <= v <= 600:
            raise ValueError("claude_timeout_s must be 10..600")
        return v

    @field_validator("claude_batch_size")
    @classmethod
    def _v_batch(cls, v: int) -> int:
        if not 1 <= v <= 100:
            raise ValueError("claude_batch_size must be 1..100")
        return v

    @field_validator("claude_max_consecutive_failures")
    @classmethod
    def _v_fail(cls, v: int) -> int:
        if v < 1:
            raise ValueError("claude_max_consecutive_failures must be >= 1")
        return v

    @field_validator("claude_max_turns")
    @classmethod
    def _v_turns(cls, v: int) -> int:
        if not 1 <= v <= 10:
            raise ValueError("claude_max_turns must be 1..10")
        return v

    @field_validator("claude_max_budget_usd")
    @classmethod
    def _v_budget(cls, v: float | None) -> float | None:
        if v is not None and v <= 0:
            raise ValueError("claude_max_budget_usd must be > 0 when set")
        return v

    @model_validator(mode="after")
    def _v_cross(self) -> Settings:
        if self.provider == "claude_cli" and not self.allow_remote_ai:
            raise ValueError("provider 'claude_cli' requires allow_remote_ai=True")
        unknown = set(self.extension_map) - set(self.taxonomy)
        if unknown:
            raise ValueError(f"extension_map has categories not in taxonomy: {sorted(unknown)}")
        return self

    # ---- helpers ----

    def category_for_ext(self, ext: str) -> str:
        """Taxonomy category for an extension (normalised), ``Other`` if unmapped."""
        try:
            e = normalize_ext(ext)
        except ValueError:
            return "Other"
        for cat, exts in self.extension_map.items():
            if e in exts:
                return cat
        return "Other"


def _format_validation_error(e: ValidationError) -> str:
    parts = []
    for err in e.errors():
        loc = ".".join(str(x) for x in err["loc"]) or "settings"
        parts.append(f"{loc}: {err['msg']}")
    return "invalid settings: " + "; ".join(parts)


def load(path: Path | None = None) -> Settings:
    """Load settings from ``settings.json`` in app home. Missing file gives defaults."""
    p = path or settings_path()
    if not p.exists():
        return Settings()
    try:
        data = json.loads(p.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        raise ConfigError(f"cannot read settings file: {e}") from e
    if not isinstance(data, dict):
        raise ConfigError("settings file must contain a JSON object")
    return Settings(**data)


def save(settings: Settings, path: Path | None = None) -> Path:
    """Atomically write settings. Only writes inside ``app_home()``."""
    home = app_home().resolve()
    target = (path or settings_path())
    target = target.resolve()
    if target.parent != home:
        raise ConfigError("settings must be written inside the app home directory")
    home.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(settings.model_dump(mode="json"), indent=2, sort_keys=True)
    fd, tmp = tempfile.mkstemp(prefix=".settings-", suffix=".tmp", dir=home)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(payload)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, target)
    except BaseException:
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    return target
