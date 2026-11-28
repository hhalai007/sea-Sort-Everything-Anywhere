from __future__ import annotations

import sqlite3
import threading

import pytest

from filesorter.db import repo
from filesorter.db.connection import connect, migrate, schema_version, transaction
from filesorter.models import (
    AGE_FILTER_OFF,
    AgeFilter,
    AgeFilterMode,
    BundleKind,
    ExtFilter,
    ExtFilterMode,
    JournalOp,
    JournalState,
    TimeField,
)

PDF = ExtFilter(ExtFilterMode.ALLOW, frozenset({".pdf"}))
ALL = ExtFilter(ExtFilterMode.ALL, frozenset())


@pytest.fixture
def conn(tmp_path):
    c = connect(tmp_path / "t.db")
    yield c
    c.close()


def _scan(conn, flt=PDF):
    return repo.create_scan(conn, "C:/tmp/root", flt)


def _file(conn, scan_id, name="a.pdf", **kw):
    repo.insert_files(
        conn,
        scan_id,
        [repo.NewFile(rel_path=name, abs_path=f"C:/tmp/root/{name}", name=name, **kw)],
    )
    return [f for f in repo.list_files(conn, scan_id) if f.name == name][0]


def test_fresh_db_and_pragmas(conn, tmp_path):
    assert (tmp_path / "t.db").exists()
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA journal_mode").fetchone()[0].lower() == "wal"
    assert schema_version(conn) == 2


def test_migrations_idempotent(conn, tmp_path):
    migrate(conn)
    migrate(conn)
    assert conn.execute("SELECT COUNT(*) FROM schema_version").fetchone()[0] == 1
    c2 = connect(tmp_path / "t.db")  # reopen runs migrate again
    assert schema_version(c2) == 2
    c2.close()


def test_foreign_key_violation(conn):
    with pytest.raises(sqlite3.IntegrityError):
        repo.insert_files(conn, 999, [repo.NewFile("a", "a", "a")])
    with pytest.raises(sqlite3.IntegrityError):
        repo.create_batch(conn, 999, "execute")


def test_ext_filter_roundtrip_both_modes(conn):
    s1 = _scan(conn, ExtFilter(ExtFilterMode.ALLOW, frozenset({".pdf", "", ".jpg"})))
    s2 = _scan(conn, ALL)
    f1 = repo.get_scan_ext_filter(conn, s1)
    assert f1.mode is ExtFilterMode.ALLOW and f1.extensions == frozenset({".pdf", "", ".jpg"})
    assert f1.allows("x.JPG") and f1.allows("README") and not f1.allows("a.docx")
    f2 = repo.get_scan_ext_filter(conn, s2)
    assert f2.mode is ExtFilterMode.ALL and f2.allows("anything.xyz")
    assert repo.get_scan(conn, s1)["include_extensions_json"] == '["", ".jpg", ".pdf"]'
    with pytest.raises(LookupError):
        repo.get_scan_ext_filter(conn, 12345)


def test_filter_immutable_trigger(conn):
    s = _scan(conn)
    with pytest.raises(sqlite3.DatabaseError, match="immutable"):
        conn.execute("UPDATE scans SET ext_filter_mode='all' WHERE id=?", (s,))
    with pytest.raises(sqlite3.DatabaseError, match="immutable"):
        conn.execute("UPDATE scans SET include_extensions_json='[]' WHERE id=?", (s,))
    with pytest.raises(ValueError):
        repo.update_scan(conn, s, ext_filter_mode="all")
    repo.update_scan(conn, s, status="completed", file_count=3, filtered_count=2)
    row = repo.get_scan(conn, s)
    assert (row["status"], row["file_count"], row["filtered_count"]) == ("completed", 3, 2)
    assert repo.get_scan_ext_filter(conn, s) == PDF


def test_proposal_for_non_selected_file_rejected(conn):
    s = _scan(conn)
    sel = _file(conn, s, "a.pdf")
    unsel = _file(conn, s, "b.jpg", selected=False)
    assert sel.selected and not unsel.selected
    repo.insert_proposal(conn, s, sel.id, "g1", "move", "PDFs", "PDFs/a.pdf", 0.9, "user")
    with pytest.raises(sqlite3.DatabaseError, match="non-selected"):
        repo.insert_proposal(conn, s, unsel.id, "g2", "move", "Images", None, 0.9, "user")
    pid = repo.insert_proposal(conn, s, sel.id, "g3", "keep", "Other", None, 0.1, "user")
    with pytest.raises(sqlite3.DatabaseError, match="non-selected"):
        conn.execute("UPDATE proposals SET file_id=? WHERE id=?", (unsel.id, pid))


def test_bundle_member_paths_includes_non_selected(conn):
    s = _scan(conn)
    b = repo.insert_bundle(conn, s, BundleKind.SIDECAR, "a.pdf", partial_selection=True)
    _file(conn, s, "a.pdf", bundle_id=b)
    _file(conn, s, "a.xmp", bundle_id=b, selected=False)
    _file(conn, s, "other.pdf")
    paths = repo.bundle_member_paths(conn, b)
    assert sorted(p.name for p in paths) == ["a.pdf", "a.xmp"]
    assert repo.get_bundle(conn, b)["partial_selection"] == 1
    repo.set_bundle_partial(conn, b, False)
    assert repo.get_bundle(conn, b)["partial_selection"] == 0
    assert len(repo.bundle_members(conn, b)) == 2
    assert [f.name for f in repo.list_files(conn, s, selected_only=True)] == ["a.pdf", "other.pdf"]


def test_file_record_mapping(conn):
    s = _scan(conn)
    f = _file(conn, s, "doc.pdf", ext=".pdf", size=10, mtime_ns=5, attributes=32,
              protected=True, protect_reason="git", mime_guess="application/pdf")
    assert (f.ext, f.size, f.mtime_ns, f.attributes) == (".pdf", 10, 5, 32)
    assert f.protected is True and f.protect_reason == "git" and f.selected is True
    repo.set_file_sha256(conn, f.id, "ab" * 32)
    assert repo.get_file_sha256(conn, f.id) == "ab" * 32
    assert repo.get_file(conn, 9999) is None


def test_files_unique_per_scan(conn):
    s = _scan(conn)
    _file(conn, s, "a.pdf")
    with pytest.raises(sqlite3.IntegrityError):
        _file(conn, s, "a.pdf")
    assert len(repo.list_files(conn, s)) == 1  # failed bulk insert rolled back


def test_bulk_insert_atomic(conn):
    s = _scan(conn)
    rows = [repo.NewFile(f"f{i}.pdf", f"/x/f{i}.pdf", f"f{i}.pdf") for i in range(5)]
    rows.append(rows[0])  # duplicate -> whole batch must roll back
    with pytest.raises(sqlite3.IntegrityError):
        repo.insert_files(conn, s, rows)
    assert repo.list_files(conn, s) == []
    assert repo.insert_files(conn, s, rows[:5]) == 5


def test_proposal_filters_and_pagination(conn):
    s = _scan(conn)
    other = _scan(conn)
    for i in range(25):
        f = _file(conn, s, f"file{i:02d}.pdf")
        repo.insert_proposal(
            conn, s, f.id, f"g{i}", "move" if i % 2 == 0 else "keep",
            "PDFs" if i % 5 else "Other", None, i / 25, "classifier:rules",
            guard_status="blocked" if i % 10 == 0 else "ok",
            guard_findings=[{"code": "LOCKED"}] if i % 10 == 0 else [],
        )
    f_other = _file(conn, other, "zzz.pdf")
    repo.insert_proposal(conn, other, f_other.id, "gx", "move", "PDFs", None, 1.0, "user")

    items, total = repo.list_proposals(conn, s, page=1, page_size=10)
    assert total == 25 and len(items) == 10
    assert items[0]["file_rel_path"] == "file00.pdf"
    items3, _ = repo.list_proposals(conn, s, page=3, page_size=10)
    assert [i["file_name"] for i in items3] == [f"file{n:02d}.pdf" for n in range(20, 25)]
    assert repo.list_proposals(conn, s, page=4, page_size=10)[0] == []
    pages = [repo.list_proposals(conn, s, page=p, page_size=10)[0] for p in (1, 2, 3)]
    seen = {i["id"] for pg in pages for i in pg}
    assert len(seen) == 25

    _, t_move = repo.list_proposals(conn, s, action="move")
    assert t_move == 13
    _, t_blocked = repo.list_proposals(conn, s, guard_status="blocked")
    assert t_blocked == 3
    _, t_combo = repo.list_proposals(
        conn, s, action="move", guard_status="blocked", category="Other"
    )
    assert t_combo == 3  # i in {0,10,20} all even and i%5==0
    items_q, t_q = repo.list_proposals(conn, s, q="file1")
    assert t_q == 10 and all("file1" in i["file_rel_path"] for i in items_q)
    assert repo.list_proposals(conn, s, q="100%")[1] == 0  # LIKE wildcard escaped
    assert repo.list_proposals(conn, s, user_status="approved")[1] == 0
    assert items[0]["guard_findings"] == [{"code": "LOCKED"}]
    with pytest.raises(ValueError):
        repo.list_proposals(conn, s, page=0)


def test_proposal_update(conn):
    s = _scan(conn)
    f = _file(conn, s)
    pid = repo.insert_proposal(conn, s, f.id, "g", "move", "PDFs", "PDFs/a.pdf", 0.8, "user")
    repo.update_proposal(conn, pid, user_status="approved", decided_at=repo.utcnow(),
                         guard_findings=[{"code": "READ_ONLY"}], guard_status="warn")
    p = repo.get_proposal(conn, pid)
    assert p["user_status"] == "approved" and p["guard_status"] == "warn"
    assert p["guard_findings"] == [{"code": "READ_ONLY"}]
    assert [x["id"] for x in repo.proposals_for_scan_status(conn, s, "approved")] == [pid]
    with pytest.raises(ValueError):
        repo.update_proposal(conn, pid, file_id=1)
    with pytest.raises(sqlite3.IntegrityError):
        repo.update_proposal(conn, pid, user_status="bogus")


def _batch_with_journal(conn):
    s = _scan(conn)
    b = repo.create_batch(conn, s, "execute")
    j = repo.insert_journal(conn, b, JournalOp.MOVE, "C:/a", "C:/b", size=3, src_mtime_ns=7)
    return s, b, j


def test_journal_state_durable_across_reconnect(tmp_path):
    path = tmp_path / "d.db"
    c = connect(path)
    s, b, j = _batch_with_journal(c)
    repo.update_journal_state(c, j, JournalState.COPYING, temp_path="C:/.b.partial", sha256="aa")
    # no explicit commit, hard-drop the connection without close
    del c
    c2 = connect(path)
    row = repo.get_journal(c2, j)
    assert row["state"] == "copying" and row["sha256"] == "aa"
    assert row["temp_path"] == "C:/.b.partial"
    assert [r["id"] for r in repo.incomplete_journal_rows(c2)] == [j]
    c2.close()


def test_incomplete_and_committed_rows(conn):
    s, b, j1 = _batch_with_journal(conn)
    j2 = repo.insert_journal(conn, b, JournalOp.MKDIR, "", "C:/d")
    j3 = repo.insert_journal(conn, b, JournalOp.MOVE, "C:/c", "C:/d/c")
    repo.update_journal_state(conn, j1, JournalState.COMMITTED, reversible=1)
    repo.update_journal_state(conn, j2, JournalState.VERIFIED)
    repo.update_journal_state(conn, j3, JournalState.FAILED, error="LOCKED")
    assert [r["id"] for r in repo.incomplete_journal_rows(conn)] == [j2]
    committed = repo.committed_rows_for_batch(conn, b)
    assert [r["id"] for r in committed] == [j1]
    assert committed[0]["reversible"] == 1 and committed[0]["finished_at"]
    assert repo.get_journal(conn, j3)["error"] == "LOCKED"
    assert [r["id"] for r in repo.list_journal(conn, b)] == [j1, j2, j3]
    with pytest.raises(ValueError):
        repo.update_journal_state(conn, j1, JournalState.UNDONE, batch_id=2)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("UPDATE journal SET state='nonsense' WHERE id=?", (j1,))


def test_batch_update(conn):
    s = _scan(conn)
    b = repo.create_batch(conn, s, "execute")
    u = repo.create_batch(conn, s, "undo", undo_of_batch_id=b)
    repo.update_batch(conn, b, status="completed", finished_at=repo.utcnow())
    assert repo.get_batch(conn, b)["status"] == "completed"
    assert repo.get_batch(conn, u)["undo_of_batch_id"] == b
    assert [x["id"] for x in repo.list_batches(conn)] == [u, b]


def test_quarantine_crud(conn):
    s, b, j = _batch_with_journal(conn)
    q1 = repo.insert_quarantine(conn, j, "C:/a", "C:/q/a", 3, "aa")
    q2 = repo.insert_quarantine(conn, j, "C:/a2", "C:/q/a2", 3, "bb")
    q3 = repo.insert_quarantine(conn, j, "C:/a3", "C:/q/a3", 3, "cc")
    repo.mark_quarantine_restored(conn, q2)
    repo.mark_quarantine_purged(conn, q3, None)
    assert [r["id"] for r in repo.list_quarantine(conn, "active")] == [q1]
    assert [r["id"] for r in repo.list_quarantine(conn, "restored")] == [q2]
    assert [r["id"] for r in repo.list_quarantine(conn, "purged")] == [q3]
    assert len(repo.list_quarantine(conn)) == 3
    assert repo.get_quarantine(conn, q1)["original_path"] == "C:/a"
    with pytest.raises(ValueError):
        repo.list_quarantine(conn, "weird")


def test_transaction_rollback(conn):
    s = _scan(conn)
    with pytest.raises(RuntimeError):
        with transaction(conn):
            repo.create_batch(conn, s, "execute")
            raise RuntimeError("boom")
    assert repo.list_batches(conn) == []
    with transaction(conn):
        repo.create_batch(conn, s, "execute")
    assert len(repo.list_batches(conn)) == 1


# ---------------------------------------------------------------------- schema v2 (age filter)

V1_SCHEMA = """
-- v1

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
    filtered_count          INTEGER NOT NULL DEFAULT 0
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
"""

V2_SCAN_COLS = (
    "age_filter_mode", "age_time_field", "age_lo_ns", "age_hi_ns", "age_reference_ns",
    "age_spec_json", "age_filtered_count",
)
REF = 1_800_000_000_123_456_789
LO = 1_700_000_000_000_000_001
HI = 1_790_000_000_999_999_999
ON = AgeFilter(AgeFilterMode.ON, TimeField.CREATED, LO, HI, REF)


def _make_v1_db(path):
    """A v1 database with a scan, files, an approved proposal and a journal row."""
    c = sqlite3.connect(str(path), isolation_level=None)
    c.executescript(V1_SCHEMA)
    c.execute("INSERT INTO schema_version(version) VALUES (1)")
    c.execute(
        "INSERT INTO scans(root_path, status, started_at, ext_filter_mode,"
        " include_extensions_json, file_count, filtered_count)"
        " VALUES ('C:/old', 'completed', 't0', 'allow', '[\".pdf\"]', 2, 5)"
    )
    c.execute(
        "INSERT INTO files(scan_id, rel_path, abs_path, name, ext, size, mtime_ns)"
        " VALUES (1, 'a.pdf', 'C:/old/a.pdf', 'a.pdf', '.pdf', 10, 123)"
    )
    c.execute(
        "INSERT INTO files(scan_id, rel_path, abs_path, name, ext, size, mtime_ns)"
        " VALUES (1, 'b.pdf', 'C:/old/b.pdf', 'b.pdf', '.pdf', 20, 456)"
    )
    c.execute(
        "INSERT INTO proposals(scan_id, file_id, group_key, action, category, dest_rel_path,"
        " source, user_status, created_at)"
        " VALUES (1, 1, 'g', 'move', 'PDFs', 'PDFs/a.pdf', 'user', 'approved', 't1')"
    )
    c.execute("INSERT INTO batches(scan_id, kind, created_at) VALUES (1, 'execute', 't2')")
    c.execute(
        "INSERT INTO journal(batch_id, proposal_id, op, src_path, dst_path, state, started_at)"
        " VALUES (1, 1, 'move', 'C:/old/a.pdf', 'C:/old/PDFs/a.pdf', 'committed', 't3')"
    )
    c.close()


def _table_info(conn, table):
    return [tuple(r)[1:] for r in conn.execute(f"PRAGMA table_info({table})")]


def _triggers(conn):
    return sorted(r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='trigger'"))


def _versions(conn):
    return [r[0] for r in conn.execute("SELECT version FROM schema_version ORDER BY version")]


def test_v1_db_upgrades_to_v2(tmp_path):
    path = tmp_path / "v1.db"
    _make_v1_db(path)
    c = connect(path)
    try:
        assert schema_version(c) == 2
        scan_cols = {r["name"] for r in c.execute("PRAGMA table_info(scans)")}
        assert set(V2_SCAN_COLS) <= scan_cols
        assert "btime_ns" in {r["name"] for r in c.execute("PRAGMA table_info(files)")}
        # the old scan reads as "no restriction"
        assert repo.get_scan_age_filter(c, 1) == AGE_FILTER_OFF
        row = repo.get_scan(c, 1)
        assert row["age_filter_mode"] == "off" and row["age_time_field"] == "modified"
        assert row["age_spec_json"] == "{}" and row["age_filtered_count"] == 0
        assert row["age_lo_ns"] is None and row["age_reference_ns"] is None
        # old rows are intact
        assert (row["root_path"], row["file_count"], row["filtered_count"]) == ("C:/old", 2, 5)
        files = repo.list_files(c, 1)
        assert [(f.name, f.size, f.mtime_ns, f.btime_ns) for f in files] == [
            ("a.pdf", 10, 123, None), ("b.pdf", 20, 456, None),
        ]
        assert repo.get_proposal(c, 1)["user_status"] == "approved"
        assert c.execute("SELECT state FROM journal WHERE id=1").fetchone()[0] == "committed"
        # idempotent: three more migrations change nothing
        before = (_table_info(c, "scans"), _table_info(c, "files"), _triggers(c))
        for _ in range(3):
            migrate(c)
        assert (_table_info(c, "scans"), _table_info(c, "files"), _triggers(c)) == before
        assert _versions(c) == [1, 2]
        # the new triggers guard the migrated DB too
        with pytest.raises(sqlite3.DatabaseError, match="age filter is immutable"):
            c.execute("UPDATE scans SET age_hi_ns = 5 WHERE id = 1")
    finally:
        c.close()


def test_fresh_and_migrated_schemas_are_identical(tmp_path):
    _make_v1_db(tmp_path / "v1.db")
    migrated = connect(tmp_path / "v1.db")
    fresh = connect(tmp_path / "fresh.db")
    try:
        for table in ("scans", "files"):
            assert _table_info(migrated, table) == _table_info(fresh, table), table
        assert _triggers(migrated) == _triggers(fresh)
        assert "scans_age_filter_immutable" in _triggers(fresh)
        assert "scans_age_filter_valid_insert" in _triggers(fresh)
    finally:
        migrated.close()
        fresh.close()


def test_concurrent_connect_on_new_v1_file(tmp_path):
    path = tmp_path / "race.db"
    _make_v1_db(path)
    n = 6
    barrier = threading.Barrier(n)
    results: list[object] = []

    def worker():
        try:
            barrier.wait(timeout=10)
            c = connect(path)
            results.append(schema_version(c))
            c.close()
        except BaseException:  # noqa: BLE001
            import traceback

            results.append(traceback.format_exc())

    threads = [threading.Thread(target=worker) for _ in range(n)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(timeout=60)
    assert results == [2] * n, results
    c = connect(path)
    try:
        names = [r["name"] for r in c.execute("PRAGMA table_info(scans)")]
        assert len(names) == len(set(names))
        assert _versions(c) == [1, 2]
    finally:
        c.close()


@pytest.mark.parametrize(
    "assignment",
    [
        "age_filter_mode = 'off'",
        "age_time_field = 'modified'",
        "age_lo_ns = 1",
        "age_hi_ns = 2",
        "age_reference_ns = 3",
        "age_spec_json = '{\"x\":1}'",
    ],
)
def test_age_columns_immutable(conn, assignment):
    s = repo.create_scan(conn, "C:/r", ALL, age_filter=ON, age_spec_json="{}")
    with pytest.raises(sqlite3.DatabaseError, match="age filter is immutable"):
        conn.execute(f"UPDATE scans SET {assignment} WHERE id = ?", (s,))
    assert repo.get_scan_age_filter(conn, s) == ON


def test_age_filtered_count_is_updatable(conn):
    s = repo.create_scan(conn, "C:/r", ALL, age_filter=ON)
    repo.update_scan(conn, s, age_filtered_count=3)
    assert repo.get_scan(conn, s)["age_filtered_count"] == 3
    conn.execute("UPDATE scans SET age_filtered_count = 4 WHERE id = ?", (s,))  # raw SQL ok too
    for col in ("age_filter_mode", "age_lo_ns", "age_hi_ns", "age_reference_ns",
                "age_time_field", "age_spec_json"):
        with pytest.raises(ValueError):
            repo.update_scan(conn, s, **{col: 1})
    assert repo.get_scan_age_filter(conn, s) == ON


_BAD_INSERTS = {
    "on_without_bounds": ("on", "modified", None, None, REF),
    "on_without_reference": ("on", "modified", LO, None, None),
    "on_with_zero_reference": ("on", "modified", LO, None, 0),
    "on_lo_equals_hi": ("on", "modified", LO, LO, REF),
    "on_lo_above_hi": ("on", "modified", HI, LO, REF),
    "off_with_lo": ("off", "modified", LO, None, None),
    "off_with_hi": ("off", "modified", None, HI, None),
    "off_with_reference": ("off", "modified", None, None, REF),
}


@pytest.mark.parametrize("case", sorted(_BAD_INSERTS))
def test_inconsistent_age_insert_aborts(conn, case):
    mode, field, lo, hi, ref = _BAD_INSERTS[case]
    with pytest.raises(sqlite3.DatabaseError, match="invalid age filter"):
        conn.execute(
            "INSERT INTO scans(root_path, started_at, ext_filter_mode, include_extensions_json,"
            " age_filter_mode, age_time_field, age_lo_ns, age_hi_ns, age_reference_ns)"
            " VALUES ('C:/r', 't', 'all', '[]', ?, ?, ?, ?, ?)",
            (mode, field, lo, hi, ref),
        )
    assert conn.execute("SELECT COUNT(*) FROM scans").fetchone()[0] == 0


def test_age_filter_roundtrip_exact(conn):
    s_on = repo.create_scan(conn, "C:/r", ALL, age_filter=ON, age_spec_json='{"k": 1}')
    only_hi = AgeFilter(AgeFilterMode.ON, TimeField.MODIFIED, None, HI, REF)
    only_lo = AgeFilter(AgeFilterMode.ON, TimeField.MODIFIED, LO, None, REF)
    s_hi = repo.create_scan(conn, "C:/r", ALL, age_filter=only_hi)
    s_lo = repo.create_scan(conn, "C:/r", ALL, age_filter=only_lo)
    s_off = repo.create_scan(conn, "C:/r", ALL)
    got = repo.get_scan_age_filter(conn, s_on)
    assert got == ON and (got.lo_ns, got.hi_ns, got.reference_ns) == (LO, HI, REF)
    assert got.time_field is TimeField.CREATED
    assert repo.get_scan(conn, s_on)["age_spec_json"] == '{"k": 1}'
    assert repo.get_scan_age_filter(conn, s_hi) == only_hi
    assert repo.get_scan_age_filter(conn, s_lo) == only_lo
    assert repo.get_scan_age_filter(conn, s_off) == AGE_FILTER_OFF
    with pytest.raises(LookupError):
        repo.get_scan_age_filter(conn, 99999)


def test_btime_roundtrip_including_null(conn):
    s = _scan(conn)
    a = _file(conn, s, "a.pdf", btime_ns=REF)
    b = _file(conn, s, "b.pdf")
    assert a.btime_ns == REF and b.btime_ns is None
    assert repo.get_file(conn, a.id).btime_ns == REF
    assert [f.btime_ns for f in repo.list_files(conn, s)] == [REF, None]
    pid = repo.insert_proposal(conn, s, a.id, "g", "move", "PDFs", "PDFs/a.pdf", 0.9, "user")
    items, _ = repo.list_proposals(conn, s)
    assert items[0]["id"] == pid
    assert items[0]["file_btime_ns"] == REF and items[0]["file_mtime_ns"] == 0


def test_corrupt_age_row_fails_closed(conn):
    s = repo.create_scan(conn, "C:/r", ALL, age_filter=ON)
    conn.execute("DROP TRIGGER scans_age_filter_immutable")
    conn.execute("UPDATE scans SET age_lo_ns = age_hi_ns + 5 WHERE id = ?", (s,))
    with pytest.raises(ValueError):
        repo.get_scan_age_filter(conn, s)
    conn.execute("UPDATE scans SET age_lo_ns = 1, age_reference_ns = NULL WHERE id = ?", (s,))
    with pytest.raises(ValueError):
        repo.get_scan_age_filter(conn, s)
    conn.execute(
        "UPDATE scans SET age_reference_ns = 5, age_filter_mode = 'off' WHERE id = ?", (s,)
    )
    with pytest.raises(ValueError):  # off but still carries bounds
        repo.get_scan_age_filter(conn, s)
