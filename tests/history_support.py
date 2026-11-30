"""Support for the verification-history tests (synthetic files and disposable databases only)."""

import sqlite3

HISTORY_TABLES = ("verification_runs", "verification_run_targets", "verification_results", "verification_run_ends")

ABC = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
HELLO = "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"

# A frozen copy of the schema-3 layout (the release before verification history), independent of the
# current storage code, so the 3 -> 4 migration is tested against what a real v3 database looked like.
V3_SCHEMA = """
CREATE TABLE registered_files (
    id            INTEGER PRIMARY KEY,
    path          TEXT NOT NULL,
    path_key      TEXT NOT NULL UNIQUE,
    file_name     TEXT NOT NULL,
    size_bytes    INTEGER NOT NULL CHECK (size_bytes >= 0),
    registered_at TEXT NOT NULL
);
CREATE TABLE baselines (
    id         INTEGER PRIMARY KEY,
    file_id    INTEGER NOT NULL REFERENCES registered_files(id),
    algorithm  TEXT NOT NULL CHECK (algorithm = 'SHA-256'),
    sha256     TEXT NOT NULL
               CHECK (length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    created_at TEXT NOT NULL,
    origin     TEXT NOT NULL
               CHECK (origin IN ('initial_registration', 'explicit_later_creation'))
);
CREATE UNIQUE INDEX baselines_one_initial_per_file ON baselines (file_id)
WHERE origin IN ('initial_registration', 'explicit_later_creation');
CREATE TRIGGER baselines_no_update BEFORE UPDATE ON baselines
BEGIN SELECT RAISE(ABORT, 'trusted baselines cannot be changed'); END;
CREATE TRIGGER baselines_no_delete BEFORE DELETE ON baselines
BEGIN SELECT RAISE(ABORT, 'trusted baselines cannot be deleted'); END;
CREATE TRIGGER registered_files_no_delete BEFORE DELETE ON registered_files
BEGIN SELECT RAISE(ABORT, 'registered-file records cannot be deleted'); END;
"""

V3_FILES = [
    (1, r"C:\synthetic\a.bin", r"c:\synthetic\a.bin", "a.bin", 3, "2026-11-20T09:00:00+00:00"),
    (2, r"C:\synthetic\b.bin", r"c:\synthetic\b.bin", "b.bin", 5, "2026-11-21T10:30:00+00:00"),  # no baseline
    (3, r"C:\synthetic\c.bin", r"c:\synthetic\c.bin", "c.bin", 5, "2026-11-22T11:45:30+00:00"),
    (4, r"C:\synthetic\d.bin", r"c:\synthetic\d.bin", "d.bin", 3, "2026-11-23T08:00:00+00:00"),
]
V3_BASELINES = [
    (1, 1, "SHA-256", ABC, 3, "2026-11-20T09:00:00+00:00", "initial_registration"),
    (2, 3, "SHA-256", HELLO, 5, "2026-11-22T11:45:30+00:00", "initial_registration"),
    (3, 4, "SHA-256", ABC, 3, "2026-11-24T12:00:00+00:00", "explicit_later_creation"),
]


def build_v3_database(path):
    conn = sqlite3.connect(path)
    conn.executescript(V3_SCHEMA)
    conn.executemany("INSERT INTO registered_files VALUES (?,?,?,?,?,?)", V3_FILES)
    conn.executemany("INSERT INTO baselines VALUES (?,?,?,?,?,?,?)", V3_BASELINES)
    conn.execute("PRAGMA user_version = 3")
    conn.commit()
    conn.close()


def full_dump(path, tables=None):
    """Version, every schema object (with its SQL) and every row of every table."""
    conn = sqlite3.connect(path)
    try:
        objects = conn.execute("SELECT type, name, sql FROM sqlite_master ORDER BY type, name").fetchall()
        names = tables or [n for t, n, _ in objects if t == "table" and not n.startswith("sqlite_")]
        return {
            "version": conn.execute("PRAGMA user_version").fetchone()[0],
            "objects": objects,
            "rows": {n: conn.execute(f"SELECT * FROM {n} ORDER BY rowid").fetchall() for n in names},
        }
    finally:
        conn.close()


def rows(path, sql, params=()):
    conn = sqlite3.connect(path)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def history_counts(path):
    return tuple(rows(path, f"SELECT count(*) FROM {t}")[0][0] for t in HISTORY_TABLES)


def open_runs(path):
    """Runs that have targets and no end record: a VALID, recoverable state (a crash, or another instance)."""
    return [r[0] for r in rows(
        path, "SELECT id FROM verification_runs WHERE id NOT IN (SELECT run_id FROM verification_run_ends) ORDER BY id"
    )]


def check_history_rules(path):
    """The rules a verification history must always satisfy.

    Called by ``batch_support.check_integrity`` (the one public integrity entry point), never on its own.
    Unfinished, cancelled and aborted runs are all VALID and are not rejected.
    """
    conn = sqlite3.connect(path)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == [], "foreign-key orphan"
        no_targets = conn.execute(
            "SELECT id FROM verification_runs WHERE id NOT IN (SELECT run_id FROM verification_run_targets)"
        ).fetchall()
        assert no_targets == [], f"a run without targets: {no_targets}"
        wrong_baseline = conn.execute(
            "SELECT t.run_id FROM verification_run_targets t JOIN baselines b ON b.id = t.baseline_id "
            "WHERE b.file_id <> t.file_id"
        ).fetchall()
        assert wrong_baseline == [], "a target checks another file's baseline"
        unfinished_completed = conn.execute(
            "SELECT e.run_id FROM verification_run_ends e WHERE e.state = 'completed' AND EXISTS ("
            " SELECT 1 FROM verification_run_targets t WHERE t.run_id = e.run_id AND NOT EXISTS ("
            "  SELECT 1 FROM verification_results r WHERE r.run_id = t.run_id AND r.file_id = t.file_id))"
        ).fetchall()
        assert unfinished_completed == [], "a completed run with a target that has no result"
        inconsistent = conn.execute(
            "SELECT r.id FROM verification_results r JOIN baselines b ON b.id = r.baseline_id "
            "WHERE (r.outcome = 'MATCH' AND r.current_sha256 <> b.sha256) "
            "OR (r.outcome = 'CHANGED' AND r.current_sha256 = b.sha256)"
        ).fetchall()
        assert inconsistent == [], "a MATCH/CHANGED result that disagrees with its baseline"
    finally:
        conn.close()
