"""SQLite connection factory and idempotent migrations.

Pattern: open a short-lived connection per unit of work (``connect(path)``). Connections run in
autocommit mode (``isolation_level=None``), so every single statement, e.g. a journal state change,
is durable immediately. Use ``transaction(conn)`` to group statements atomically.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path

SCHEMA_VERSION = 2
_SCHEMA_FILE = Path(__file__).with_name("schema.sql")


def _enable_wal(conn: sqlite3.Connection, attempts: int = 200) -> None:
    """Switch to WAL. The mode switch of a non-WAL file can fail at once with "locked" (the busy
    timeout does not always apply) when several connections open the same new file together."""
    for attempt in range(attempts):
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            return
        except sqlite3.OperationalError as exc:
            if "locked" not in str(exc).lower() or attempt == attempts - 1:
                raise
            time.sleep(0.05)


def connect(path: str | Path) -> sqlite3.Connection:
    """Open (and migrate) the database at ``path``."""
    conn = sqlite3.connect(
        str(path), timeout=30, isolation_level=None, check_same_thread=False
    )
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA busy_timeout = 30000")
    conn.execute("PRAGMA foreign_keys = ON")
    _enable_wal(conn)
    conn.execute("PRAGMA synchronous = FULL")
    migrate(conn)
    return conn


_V2_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("scans", "age_filter_mode",
     "TEXT NOT NULL DEFAULT 'off' CHECK (age_filter_mode IN ('off','on'))"),
    ("scans", "age_time_field",
     "TEXT NOT NULL DEFAULT 'modified' CHECK (age_time_field IN ('modified','created'))"),
    ("scans", "age_lo_ns", "INTEGER"),
    ("scans", "age_hi_ns", "INTEGER"),
    ("scans", "age_reference_ns", "INTEGER"),
    ("scans", "age_spec_json", "TEXT NOT NULL DEFAULT '{}'"),
    ("scans", "age_filtered_count", "INTEGER NOT NULL DEFAULT 0"),
    ("files", "btime_ns", "INTEGER"),
)

# Defined here, not in schema.sql: schema.sql runs on old DBs before the v2 columns exist.
_V2_TRIGGERS_SQL = """
CREATE TRIGGER IF NOT EXISTS scans_age_filter_immutable
BEFORE UPDATE OF age_filter_mode, age_time_field, age_lo_ns, age_hi_ns, age_reference_ns,
                 age_spec_json ON scans
BEGIN
    SELECT RAISE(ABORT, 'age filter is immutable');
END;

CREATE TRIGGER IF NOT EXISTS scans_age_filter_valid_insert
BEFORE INSERT ON scans
WHEN (NEW.age_filter_mode = 'on' AND (
          NEW.age_reference_ns IS NULL
          OR NEW.age_reference_ns <= 0
          OR (NEW.age_lo_ns IS NULL AND NEW.age_hi_ns IS NULL)
          OR (NEW.age_lo_ns IS NOT NULL AND NEW.age_hi_ns IS NOT NULL
              AND NEW.age_lo_ns >= NEW.age_hi_ns)))
  OR (NEW.age_filter_mode = 'off' AND (
          NEW.age_lo_ns IS NOT NULL
          OR NEW.age_hi_ns IS NOT NULL
          OR NEW.age_reference_ns IS NOT NULL))
BEGIN
    SELECT RAISE(ABORT, 'invalid age filter');
END;
"""


def _add_missing_v2_columns(conn: sqlite3.Connection) -> None:
    """Add the v2 columns inside one write transaction, re-checking after taking the lock."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        existing: dict[str, set[str]] = {}
        for table, column, definition in _V2_COLUMNS:
            if table not in existing:
                existing[table] = {
                    r["name"] for r in conn.execute(f"PRAGMA table_info({table})")  # noqa: S608
                }
            if column in existing[table]:
                continue
            try:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {definition}")  # noqa: S608
            except sqlite3.OperationalError as exc:
                if "duplicate column name" not in str(exc).lower():
                    raise
            existing[table].add(column)
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    conn.execute("COMMIT")


def migrate(conn: sqlite3.Connection) -> None:
    """Apply the schema. Safe to run any number of times, also from concurrent connections."""
    conn.executescript(_SCHEMA_FILE.read_text(encoding="utf-8"))
    _add_missing_v2_columns(conn)
    conn.executescript(_V2_TRIGGERS_SQL)
    row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
    current = row["v"] if row and row["v"] is not None else 0
    if current < SCHEMA_VERSION:
        conn.execute("BEGIN IMMEDIATE")
        try:
            row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
            if (row["v"] or 0) < SCHEMA_VERSION:
                conn.execute("INSERT INTO schema_version(version) VALUES (?)", (SCHEMA_VERSION,))
        except BaseException:
            conn.execute("ROLLBACK")
            raise
        conn.execute("COMMIT")


def schema_version(conn: sqlite3.Connection) -> int:
    row = conn.execute("SELECT MAX(version) AS v FROM schema_version").fetchone()
    return int(row["v"] or 0)


@contextmanager
def transaction(conn: sqlite3.Connection) -> Iterator[sqlite3.Connection]:
    """Group statements into one atomic transaction (commit on success, rollback on error)."""
    conn.execute("BEGIN IMMEDIATE")
    try:
        yield conn
    except BaseException:
        conn.execute("ROLLBACK")
        raise
    else:
        conn.execute("COMMIT")
