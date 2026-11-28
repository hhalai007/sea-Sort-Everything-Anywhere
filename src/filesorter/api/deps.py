"""FastAPI dependencies: per-request DB connection, settings, job runner, security state."""

from __future__ import annotations

import sqlite3
from collections.abc import Iterator
from pathlib import Path

from fastapi import Request

from filesorter.api.jobs import JobRunner
from filesorter.api.security import SecurityState
from filesorter.config import Settings
from filesorter.db.connection import connect


def get_settings(request: Request) -> Settings:
    return request.app.state.settings


def get_db_path(request: Request) -> Path:
    return request.app.state.db_path


def get_conn(request: Request) -> Iterator[sqlite3.Connection]:
    """A short-lived connection per request (plan: per-call connection pattern)."""
    conn = connect(request.app.state.db_path)
    try:
        yield conn
    finally:
        conn.close()


def get_jobs(request: Request) -> JobRunner:
    return request.app.state.jobs


def get_security(request: Request) -> SecurityState:
    return request.app.state.security
