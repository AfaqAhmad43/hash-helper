"""Builds a populated schema-version-2 database exactly as the previous release laid it out.

Test support only: used to prove that the 2 -> 3 migration keeps every record intact.
"""

import sqlite3

V2_SCHEMA = """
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
    origin     TEXT NOT NULL CHECK (origin = 'initial_registration')
);
CREATE UNIQUE INDEX baselines_one_initial_per_file ON baselines (file_id)
WHERE origin = 'initial_registration';
CREATE TRIGGER baselines_no_update BEFORE UPDATE ON baselines
BEGIN SELECT RAISE(ABORT, 'trusted baselines cannot be changed'); END;
CREATE TRIGGER baselines_no_delete BEFORE DELETE ON baselines
BEGIN SELECT RAISE(ABORT, 'trusted baselines cannot be deleted'); END;
CREATE TRIGGER registered_files_no_delete BEFORE DELETE ON registered_files
BEGIN SELECT RAISE(ABORT, 'registered-file records cannot be deleted'); END;
"""

ABC = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
HELLO = "2cf24dba5fb0a30e26e83b2ac5b9e29e1b161e5c1fa7425e73043362938b9824"

# (id, path, path_key, file_name, size_bytes, registered_at)
V2_FILES = [
    (1, r"C:\synthetic\a.bin", r"c:\synthetic\a.bin", "a.bin", 3, "2026-11-20T09:00:00+00:00"),
    (2, r"C:\synthetic\b.bin", r"c:\synthetic\b.bin", "b.bin", 5, "2026-11-21T10:30:00+00:00"),  # no baseline
    (3, r"C:\synthetic\c.bin", r"c:\synthetic\c.bin", "c.bin", 5, "2026-11-22T11:45:30+00:00"),
]
# (id, file_id, algorithm, sha256, size_bytes, created_at, origin)
V2_BASELINES = [
    (1, 1, "SHA-256", ABC, 3, "2026-11-20T09:00:00+00:00", "initial_registration"),
    (2, 3, "SHA-256", HELLO, 5, "2026-11-22T11:45:30+00:00", "initial_registration"),
]


def build_v2_database(path):
    conn = sqlite3.connect(path)
    conn.executescript(V2_SCHEMA)
    conn.executemany("INSERT INTO registered_files VALUES (?,?,?,?,?,?)", V2_FILES)
    conn.executemany("INSERT INTO baselines VALUES (?,?,?,?,?,?,?)", V2_BASELINES)
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    conn.close()


def logical_dump(path):
    """Everything that matters about a database: version, schema objects, and every row."""
    conn = sqlite3.connect(path)
    try:
        return {
            "version": conn.execute("PRAGMA user_version").fetchone()[0],
            "objects": sorted(conn.execute("SELECT type, name FROM sqlite_master")),
            "files": conn.execute("SELECT * FROM registered_files ORDER BY id").fetchall(),
            "baselines": conn.execute("SELECT * FROM baselines ORDER BY id").fetchall(),
        }
    finally:
        conn.close()
