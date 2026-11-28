-- AI File Sorter schema, version 2. All timestamps are UTC ISO-8601 strings.
-- Applied idempotently by db/connection.py (every statement uses IF NOT EXISTS). Version 2 columns
-- (scans.age_*, files.btime_ns) are also added to old DBs, and their triggers are created, by
-- connection.migrate (this file runs on old DBs before those columns exist).

CREATE TABLE IF NOT EXISTS schema_version (
    version INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS settings (
    key        TEXT PRIMARY KEY,
    value_json TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS scans (
    id                      INTEGER PRIMARY KEY AUTOINCREMENT,
    root_path               TEXT NOT NULL,
    root_volume_id          TEXT,
    status                  TEXT NOT NULL DEFAULT 'running'
                            CHECK (status IN ('running','completed','cancelled','failed')),
    started_at              TEXT NOT NULL,
    finished_at             TEXT,
    file_count              INTEGER NOT NULL DEFAULT 0,
    skipped_count           INTEGER NOT NULL DEFAULT 0,
    error_count             INTEGER NOT NULL DEFAULT 0,
    settings_snapshot_json  TEXT NOT NULL DEFAULT '{}',
    ext_filter_mode         TEXT NOT NULL CHECK (ext_filter_mode IN ('allow','all')),
    include_extensions_json TEXT NOT NULL,
    filtered_count          INTEGER NOT NULL DEFAULT 0,
    age_filter_mode         TEXT NOT NULL DEFAULT 'off' CHECK (age_filter_mode IN ('off','on')),
    age_time_field          TEXT NOT NULL DEFAULT 'modified'
                            CHECK (age_time_field IN ('modified','created')),
    age_lo_ns               INTEGER,
    age_hi_ns               INTEGER,
    age_reference_ns        INTEGER,
    age_spec_json           TEXT NOT NULL DEFAULT '{}',
    age_filtered_count      INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS bundles (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_id           INTEGER NOT NULL REFERENCES scans(id) ON DELETE CASCADE,
    kind              TEXT NOT NULL
                      CHECK (kind IN ('html_assets','sidecar','split_archive','app_folder',
                                      'cue_bin','shapefile','project')),
    anchor_rel_path   TEXT NOT NULL,
    partial_selection INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS files (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_id        INTEGER NOT NULL REFERENCES scans(id) ON DELETE CASCADE,
    rel_path       TEXT NOT NULL,
    abs_path       TEXT NOT NULL,
    name           TEXT NOT NULL,
    ext            TEXT NOT NULL DEFAULT '',
    size           INTEGER NOT NULL DEFAULT 0,
    mtime_ns       INTEGER NOT NULL DEFAULT 0,
    ctime_ns       INTEGER NOT NULL DEFAULT 0,
    attributes     INTEGER NOT NULL DEFAULT 0,
    mime_guess     TEXT,
    sha256         TEXT,
    bundle_id      INTEGER REFERENCES bundles(id) ON DELETE SET NULL,
    protected      INTEGER NOT NULL DEFAULT 0,
    protect_reason TEXT,
    error          TEXT,
    selected       INTEGER NOT NULL DEFAULT 1 CHECK (selected IN (0,1)),
    btime_ns       INTEGER,
    UNIQUE (scan_id, rel_path)
);

CREATE TABLE IF NOT EXISTS batches (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_id           INTEGER NOT NULL REFERENCES scans(id),
    kind              TEXT NOT NULL CHECK (kind IN ('execute','undo','restore','purge')),
    status            TEXT NOT NULL DEFAULT 'running'
                      CHECK (status IN ('running','completed','partial','failed')),
    created_at        TEXT NOT NULL,
    finished_at       TEXT,
    undo_of_batch_id  INTEGER REFERENCES batches(id)
);

CREATE TABLE IF NOT EXISTS proposals (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    scan_id             INTEGER NOT NULL REFERENCES scans(id) ON DELETE CASCADE,
    file_id             INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    group_key           TEXT NOT NULL,
    action              TEXT NOT NULL CHECK (action IN ('move','quarantine','keep')),
    category            TEXT NOT NULL,
    dest_rel_path       TEXT,
    confidence          REAL NOT NULL DEFAULT 0,
    source              TEXT NOT NULL,
    rationale           TEXT NOT NULL DEFAULT '',
    guard_status        TEXT NOT NULL DEFAULT 'ok' CHECK (guard_status IN ('ok','warn','blocked')),
    guard_findings_json TEXT NOT NULL DEFAULT '[]',
    user_status         TEXT NOT NULL DEFAULT 'pending'
                        CHECK (user_status IN ('pending','approved','rejected','executed',
                                               'failed','stale')),
    created_at          TEXT NOT NULL,
    decided_at          TEXT
);

CREATE TABLE IF NOT EXISTS journal (
    id                  INTEGER PRIMARY KEY AUTOINCREMENT,
    batch_id            INTEGER NOT NULL REFERENCES batches(id),
    proposal_id         INTEGER REFERENCES proposals(id),
    op                  TEXT NOT NULL
                        CHECK (op IN ('move','quarantine','restore','undo_move','purge',
                                      'mkdir','rmdir')),
    src_path            TEXT NOT NULL,
    dst_path            TEXT NOT NULL,
    temp_path           TEXT,
    size                INTEGER NOT NULL DEFAULT 0,
    sha256              TEXT,
    src_mtime_ns        INTEGER NOT NULL DEFAULT 0,
    state               TEXT NOT NULL DEFAULT 'planned'
                        CHECK (state IN ('planned','copying','copied','verified','committed',
                                         'failed','rolled_back','undone')),
    error               TEXT,
    reversible          INTEGER NOT NULL DEFAULT 0,
    undo_of_journal_id  INTEGER REFERENCES journal(id),
    started_at          TEXT NOT NULL,
    finished_at         TEXT
);

CREATE TABLE IF NOT EXISTS quarantine (
    id                INTEGER PRIMARY KEY AUTOINCREMENT,
    journal_id        INTEGER NOT NULL REFERENCES journal(id),
    original_path     TEXT NOT NULL,
    quarantine_path   TEXT NOT NULL,
    size              INTEGER NOT NULL DEFAULT 0,
    sha256            TEXT,
    quarantined_at    TEXT NOT NULL,
    restored_at       TEXT,
    purged_at         TEXT,
    purge_journal_id  INTEGER REFERENCES journal(id)
);

CREATE INDEX IF NOT EXISTS idx_files_scan          ON files(scan_id);
CREATE INDEX IF NOT EXISTS idx_files_size          ON files(size);
CREATE INDEX IF NOT EXISTS idx_files_scan_selected ON files(scan_id, selected);
CREATE INDEX IF NOT EXISTS idx_files_bundle        ON files(bundle_id);
CREATE INDEX IF NOT EXISTS idx_proposals_scan_stat ON proposals(scan_id, user_status);
CREATE INDEX IF NOT EXISTS idx_journal_batch       ON journal(batch_id);
CREATE INDEX IF NOT EXISTS idx_journal_state       ON journal(state);

-- v2 DB-level defenses -------------------------------------------------------------------------
CREATE TRIGGER IF NOT EXISTS scans_filter_immutable
BEFORE UPDATE OF ext_filter_mode, include_extensions_json ON scans
BEGIN
    SELECT RAISE(ABORT, 'ext filter is immutable');
END;

CREATE TRIGGER IF NOT EXISTS proposals_selected_only_insert
BEFORE INSERT ON proposals
WHEN (SELECT selected FROM files WHERE id = NEW.file_id) = 0
BEGIN
    SELECT RAISE(ABORT, 'proposal for non-selected file');
END;

CREATE TRIGGER IF NOT EXISTS proposals_selected_only_update
BEFORE UPDATE OF file_id ON proposals
WHEN (SELECT selected FROM files WHERE id = NEW.file_id) = 0
BEGIN
    SELECT RAISE(ABORT, 'proposal for non-selected file');
END;
