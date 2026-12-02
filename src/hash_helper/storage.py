"""Local SQLite storage for registered files, their trusted baselines, verification history and the activity log.

Design rules (see docs/PROJECT_FOUNDATION.md):

* A registration and its initial baseline are written in ONE transaction, so a
  failure or interruption never leaves a file record with a partial or invalid
  baseline.
* Baselines are never replaced or updated, and records are never deleted: the
  database itself rejects UPDATE/DELETE on baselines and DELETE on files.
* Verification history is insert-only too: a verification attempt adds rows and
  never edits or deletes one (see the VERIFICATION HISTORY section below).
* The activity log is insert-only as well. Entries that state a committed fact (a registration, a baseline, a verification
  run's start or end) are inserted in the SAME transaction as that fact; other entries are written on their own, best effort.
* A database that cannot be opened or understood is reported, never silently
  repaired, recreated, or discarded.

Only standard-library ``sqlite3`` is used. The registered files themselves are
never touched here; only their path, size and digest are recorded.
"""

from __future__ import annotations

import os
import sqlite3
from contextlib import contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Iterator

from .activity import (
    CATEGORY_BACKUP,
    CATEGORY_RECOVERY,
    CATEGORY_BASELINE,
    CATEGORY_REGISTRATION,
    CATEGORY_VERIFICATION,
    CATEGORIES,
    CATEGORIES_V5,
    EV_BASELINE_CREATED,
    EV_REGISTRATION_ADDED,
    EV_REGISTRATION_ADDED_NO_BASELINE,
    EV_RUN_ABORTED,
    EV_RUN_CANCELLED,
    EV_RUN_COMPLETED,
    EV_RUN_STARTED,
    EV_SAFETY_COPY_CREATED,
    OUTCOME_ABORTED,
    OUTCOME_CANCELLED,
    OUTCOME_COMPLETED,
    OUTCOME_RECORDED,
    OUTCOME_STARTED,
    OUTCOMES,
    ActivityEntry,
    NewActivity,
    plural,
)
from . import backup
from .hashing import HashResult

# Schema history:
#   1  unreleased development schema (one baseline row per file, no protection
#      index). Not supported: reported and left untouched, never migrated.
#   2  append-only baselines, the single origin value 'initial_registration'.
#      Migrated automatically to version 3 (see _migrate_2_to_3).
#   3  adds the baseline origin 'explicit_later_creation'.
#      Migrated automatically to version 4 (see _migrate_3_to_4).
#   4  adds insert-only verification history (runs, targets, results, run ends).
#      Migrated automatically to version 5 (see _migrate_4_to_5).
#   5  adds the insert-only activity log (activity_log).
#      Migrated automatically to version 6 (see _migrate_5_to_6).
#   6  the activity log may also hold the categories backup, recovery and retention.
#      Migrated automatically to version 7 (see _migrate_6_to_7).
#   7  current: a unique index makes a recovery entry idempotent (at most one per event and request id).
# A database with any other version is reported and never modified. Before ANY migration step the database is copied
# (a validated safety copy in the pre-migration-backups folder beside it); without that copy no migration runs.
SCHEMA_VERSION = 7

# Where a baseline came from (baselines.origin).
ORIGIN_INITIAL_REGISTRATION = "initial_registration"  # created as part of the original authorized registration
ORIGIN_EXPLICIT_LATER_CREATION = "explicit_later_creation"  # created later, via Create Baseline…
_REQUIRED_OBJECTS_V3 = {  # the same names were present in version 2
    ("table", "registered_files"),
    ("table", "baselines"),
    ("index", "baselines_one_initial_per_file"),
    ("trigger", "baselines_no_update"),
    ("trigger", "baselines_no_delete"),
    ("trigger", "registered_files_no_delete"),
}
_VERIFICATION_TABLES = (
    "verification_runs",
    "verification_run_targets",
    "verification_results",
    "verification_run_ends",
)
_REQUIRED_OBJECTS_V4 = _REQUIRED_OBJECTS_V3 | {
    ("index", "baselines_id_file"),
    ("index", "verification_targets_by_file"),
    ("index", "verification_results_by_file"),
    *(("table", name) for name in _VERIFICATION_TABLES),
    *(("trigger", f"{name}_no_update") for name in _VERIFICATION_TABLES),
    *(("trigger", f"{name}_no_delete") for name in _VERIFICATION_TABLES),
    ("trigger", "verification_targets_closed_run"),
    ("trigger", "verification_results_closed_run"),
    ("trigger", "verification_results_consistent"),
    ("trigger", "verification_run_ends_completed_needs_results"),
    # REPLACE conflict resolution deletes a conflicting row WITHOUT firing delete triggers (recursive_triggers is
    # off by default), so the insert-only guarantee also needs a trigger on INSERT itself.
    *(("trigger", f"{name}_no_replace") for name in _VERIFICATION_TABLES),
    ("trigger", "baselines_no_replace"),
    ("trigger", "registered_files_no_replace"),
}
_REQUIRED_OBJECTS_V5 = _REQUIRED_OBJECTS_V4 | {
    ("table", "activity_log"),
    ("trigger", "activity_log_no_update"),
    ("trigger", "activity_log_no_delete"),
    ("trigger", "activity_log_no_replace"),
}
# What a database of each schema version must contain (checked before a migration step and after opening).
_REQUIRED_OBJECTS_V6 = _REQUIRED_OBJECTS_V5  # the same objects; only the categories the table permits grew
_REQUIRED_OBJECTS_V7 = _REQUIRED_OBJECTS_V6 | {("index", "activity_recovery_once")}
_REQUIRED_OBJECTS = {
    2: _REQUIRED_OBJECTS_V3, 3: _REQUIRED_OBJECTS_V3, 4: _REQUIRED_OBJECTS_V4, 5: _REQUIRED_OBJECTS_V5,
    6: _REQUIRED_OBJECTS_V6, 7: _REQUIRED_OBJECTS_V7,
}
SUPPORTED_SCHEMA_VERSIONS = frozenset(_REQUIRED_OBJECTS)  # every schema this application can recognise (and migrate from)


def schema_problems(conn: sqlite3.Connection, version: int) -> list[str]:
    """What is missing from the database on ``conn`` for it to be a sound Hash-Helper database OF SCHEMA ``version``.

    Used both when opening a database and to validate a backup against ITS OWN schema (an older backup is checked against
    the older structure and its protections, never the current one). Read-only. An empty list means it matches.
    """
    found = {(kind, name) for kind, name in conn.execute("SELECT type, name FROM sqlite_master")}
    problems = sorted(name for kind, name in _REQUIRED_OBJECTS[version] - found)
    if version >= 6 and ("table", "activity_log") in found:
        sql = conn.execute("SELECT sql FROM sqlite_master WHERE type = 'table' AND name = 'activity_log'").fetchone()[0] or ""
        if "'backup'" not in sql:
            problems.append("activity_log (the permitted categories)")
    return problems
DATA_DIR_ENV_VAR = "HASH_HELPER_DATA_DIR"
DATABASE_FILE_NAME = "hash_helper.db"

# Until verification exists (a later slice), a registered file has never been
# verified against its baseline, so its integrity status is UNVERIFIED.
STATUS_UNVERIFIED = "UNVERIFIED"

# Baselines are append-only: a row is never updated or deleted. A future,
# explicitly authorized replacement would add a NEW row (with its own origin,
# via a schema migration) and keep the old one as history; it would not need to
# mutate or delete anything, so these protections do not rule it out.
_REGISTERED_FILES_TABLE = """
CREATE TABLE registered_files (
    id            INTEGER PRIMARY KEY,
    path          TEXT NOT NULL,
    path_key      TEXT NOT NULL UNIQUE,
    file_name     TEXT NOT NULL,
    size_bytes    INTEGER NOT NULL CHECK (size_bytes >= 0),
    registered_at TEXT NOT NULL
)
"""

_BASELINES_TABLE = """
CREATE TABLE {name} (
    id         INTEGER PRIMARY KEY,
    file_id    INTEGER NOT NULL REFERENCES registered_files(id),
    algorithm  TEXT NOT NULL CHECK (algorithm = 'SHA-256'),
    sha256     TEXT NOT NULL
               CHECK (length(sha256) = 64 AND sha256 NOT GLOB '*[^0-9a-f]*'),
    size_bytes INTEGER NOT NULL CHECK (size_bytes >= 0),
    created_at TEXT NOT NULL,
    origin     TEXT NOT NULL
               CHECK (origin IN ('initial_registration', 'explicit_later_creation'))
)
"""

# Both origins are "the initial baseline": a file may have only one of them, so a
# later explicit creation can never become a second baseline next to an original.
_BASELINE_PROTECTIONS = (  # these belong to the baselines table: dropping it drops them
    """
CREATE UNIQUE INDEX baselines_one_initial_per_file ON baselines (file_id)
WHERE origin IN ('initial_registration', 'explicit_later_creation')
""",
    """
CREATE TRIGGER baselines_no_update BEFORE UPDATE ON baselines
BEGIN SELECT RAISE(ABORT, 'trusted baselines cannot be changed'); END
""",
    """
CREATE TRIGGER baselines_no_delete BEFORE DELETE ON baselines
BEGIN SELECT RAISE(ABORT, 'trusted baselines cannot be deleted'); END
""",
)

_FILE_PROTECTIONS = (  # these belong to registered_files, which the migration never touches
    """
CREATE TRIGGER registered_files_no_delete BEFORE DELETE ON registered_files
BEGIN SELECT RAISE(ABORT, 'registered-file records cannot be deleted'); END
""",
)


# -- VERIFICATION HISTORY (schema 4) ----------------------------------------------------------------
#
# Insert-only, like baselines: no row of any of these tables is ever updated or deleted.
#
#   verification_runs         one row per verification run (scope: one file now, several later)
#   verification_run_targets  the registered file(s) a run attempts to verify, and the baseline
#                             being checked, written BEFORE any hashing starts
#   verification_results      at most one result per target, with a composite foreign key to it, so a
#                             result always belongs to its run, its file and that file's baseline
#   verification_run_ends     written once, when the application knows how the run ended
#
# A run with targets and no end record is a VALID state (a crash, a kill, or another instance still
# working); it is reported as "no completion recorded" and is never treated as corruption.
# 'completed' means the application finished processing the run and recorded its outcome; it does not
# mean that every file received a definitive result (INCOMPLETE is a valid result in a completed run).
_BASELINE_ID_FILE_INDEX = """
CREATE UNIQUE INDEX baselines_id_file ON baselines (id, file_id)
"""  # lets child tables reference "this baseline AND the file it belongs to"

_VERIFICATION_RUNS_TABLE = """
CREATE TABLE verification_runs (
    id         INTEGER PRIMARY KEY,
    scope      TEXT NOT NULL CHECK (scope IN ('single_file', 'multi_file')),
    started_at TEXT NOT NULL
)
"""

_VERIFICATION_TARGETS_TABLE = """
CREATE TABLE verification_run_targets (
    run_id      INTEGER NOT NULL REFERENCES verification_runs(id),
    file_id     INTEGER NOT NULL REFERENCES registered_files(id),
    baseline_id INTEGER NOT NULL,
    PRIMARY KEY (run_id, file_id),
    UNIQUE (run_id, file_id, baseline_id),
    FOREIGN KEY (baseline_id, file_id) REFERENCES baselines(id, file_id)
)
"""

_VERIFICATION_RESULTS_TABLE = """
CREATE TABLE verification_results (
    id             INTEGER PRIMARY KEY,
    run_id         INTEGER NOT NULL,
    file_id        INTEGER NOT NULL,
    baseline_id    INTEGER NOT NULL,
    outcome        TEXT NOT NULL
                   CHECK (outcome IN ('MATCH', 'CHANGED', 'MISSING', 'INACCESSIBLE', 'INCOMPLETE')),
    current_sha256 TEXT,
    current_size   INTEGER,
    reason         TEXT,
    detail         TEXT,
    checked_at     TEXT NOT NULL,
    UNIQUE (run_id, file_id),
    FOREIGN KEY (run_id, file_id, baseline_id)
        REFERENCES verification_run_targets(run_id, file_id, baseline_id),
    CHECK (
        (outcome IN ('MATCH', 'CHANGED')
            AND current_sha256 IS NOT NULL AND length(current_sha256) = 64
            AND current_sha256 NOT GLOB '*[^0-9a-f]*'
            AND current_size IS NOT NULL AND current_size >= 0)
        OR (outcome NOT IN ('MATCH', 'CHANGED') AND current_sha256 IS NULL AND current_size IS NULL)
    )
)
"""

_VERIFICATION_RUN_ENDS_TABLE = """
CREATE TABLE verification_run_ends (
    run_id   INTEGER PRIMARY KEY REFERENCES verification_runs(id),
    state    TEXT NOT NULL CHECK (state IN ('completed', 'cancelled', 'aborted')),
    ended_at TEXT NOT NULL,
    reason   TEXT
)
"""

_VERIFICATION_PROTECTIONS = (
    *(
        statement
        for name in _VERIFICATION_TABLES
        for statement in (
            f"CREATE TRIGGER {name}_no_update BEFORE UPDATE ON {name} "
            f"BEGIN SELECT RAISE(ABORT, 'verification history cannot be changed'); END",
            f"CREATE TRIGGER {name}_no_delete BEFORE DELETE ON {name} "
            f"BEGIN SELECT RAISE(ABORT, 'verification history cannot be deleted'); END",
        )
    ),
    # INSERT OR REPLACE (and REPLACE INTO) would silently delete and re-create a conflicting row without firing
    # the delete triggers above, so every key that could conflict is refused explicitly, whatever the statement's
    # conflict clause says. A plain duplicate insert is refused by the same trigger.
    """
CREATE TRIGGER verification_runs_no_replace BEFORE INSERT ON verification_runs
WHEN EXISTS (SELECT 1 FROM verification_runs WHERE id = NEW.id)
BEGIN SELECT RAISE(ABORT, 'verification history cannot be replaced'); END
""",
    """
CREATE TRIGGER verification_run_targets_no_replace BEFORE INSERT ON verification_run_targets
WHEN EXISTS (SELECT 1 FROM verification_run_targets WHERE run_id = NEW.run_id AND file_id = NEW.file_id)
BEGIN SELECT RAISE(ABORT, 'verification history cannot be replaced'); END
""",
    """
CREATE TRIGGER verification_results_no_replace BEFORE INSERT ON verification_results
WHEN EXISTS (SELECT 1 FROM verification_results WHERE id = NEW.id)
  OR EXISTS (SELECT 1 FROM verification_results WHERE run_id = NEW.run_id AND file_id = NEW.file_id)
BEGIN SELECT RAISE(ABORT, 'verification history cannot be replaced'); END
""",
    """
CREATE TRIGGER verification_run_ends_no_replace BEFORE INSERT ON verification_run_ends
WHEN EXISTS (SELECT 1 FROM verification_run_ends WHERE run_id = NEW.run_id)
BEGIN SELECT RAISE(ABORT, 'verification history cannot be replaced'); END
""",
    # The same hole exists for baselines (their update/delete triggers are bypassed by REPLACE). This additive
    # trigger rides in the same 3 -> 4 step, needs no rebuild, and changes nothing for valid operations: a second
    # baseline for a file was already refused by the unique index, and is still refused (now also under REPLACE).
    """
CREATE TRIGGER baselines_no_replace BEFORE INSERT ON baselines
WHEN EXISTS (SELECT 1 FROM baselines WHERE id = NEW.id)
  OR EXISTS (SELECT 1 FROM baselines WHERE file_id = NEW.file_id
             AND NEW.origin IN ('initial_registration', 'explicit_later_creation'))
BEGIN SELECT RAISE(ABORT, 'trusted baselines cannot be replaced'); END
""",
    # Registrations: INSERT OR REPLACE over an existing id or path would silently delete and re-create the record
    # (bypassing registered_files_no_delete). This refuses ONLY a conflicting insert. It deliberately does not
    # forbid UPDATE: whether registration records must be fully immutable is a separate design decision.
    """
CREATE TRIGGER registered_files_no_replace BEFORE INSERT ON registered_files
WHEN EXISTS (SELECT 1 FROM registered_files WHERE id = NEW.id)
  OR EXISTS (SELECT 1 FROM registered_files WHERE path_key = NEW.path_key)
BEGIN SELECT RAISE(ABORT, 'registered-file records cannot be replaced'); END
""",
    # A run's end is final: nothing may be added to a run that has ended.
    """
CREATE TRIGGER verification_targets_closed_run BEFORE INSERT ON verification_run_targets
WHEN EXISTS (SELECT 1 FROM verification_run_ends WHERE run_id = NEW.run_id)
BEGIN SELECT RAISE(ABORT, 'this verification run has already ended'); END
""",
    """
CREATE TRIGGER verification_results_closed_run BEFORE INSERT ON verification_results
WHEN EXISTS (SELECT 1 FROM verification_run_ends WHERE run_id = NEW.run_id)
BEGIN SELECT RAISE(ABORT, 'this verification run has already ended'); END
""",
    # MATCH and CHANGED can only be recorded when they agree with the baseline that was checked.
    """
CREATE TRIGGER verification_results_consistent BEFORE INSERT ON verification_results
WHEN NEW.outcome IN ('MATCH', 'CHANGED')
 AND (NEW.outcome = 'MATCH') != (NEW.current_sha256 = (SELECT sha256 FROM baselines WHERE id = NEW.baseline_id))
BEGIN SELECT RAISE(ABORT, 'the result does not agree with the baseline that was checked'); END
""",
    # 'completed' needs at least one target, and a result for every target.
    """
CREATE TRIGGER verification_run_ends_completed_needs_results BEFORE INSERT ON verification_run_ends
WHEN NEW.state = 'completed' AND (
    NOT EXISTS (SELECT 1 FROM verification_run_targets WHERE run_id = NEW.run_id)
    OR EXISTS (
        SELECT 1 FROM verification_run_targets t
        WHERE t.run_id = NEW.run_id
          AND NOT EXISTS (SELECT 1 FROM verification_results r WHERE r.run_id = t.run_id AND r.file_id = t.file_id)
    )
)
BEGIN SELECT RAISE(ABORT, 'a completed run needs a result for every target'); END
""",
)

_VERIFICATION_SCHEMA = (
    _BASELINE_ID_FILE_INDEX,
    _VERIFICATION_RUNS_TABLE,
    _VERIFICATION_TARGETS_TABLE,
    _VERIFICATION_RESULTS_TABLE,
    _VERIFICATION_RUN_ENDS_TABLE,
    "CREATE INDEX verification_targets_by_file ON verification_run_targets (file_id, run_id DESC)",
    "CREATE INDEX verification_results_by_file ON verification_results (file_id, id DESC)",
    *_VERIFICATION_PROTECTIONS,
)

def _activity_table(name: str, categories) -> str:
    return f"""
CREATE TABLE {name} (
    id          INTEGER PRIMARY KEY,
    occurred_at TEXT NOT NULL,
    category    TEXT NOT NULL CHECK (category IN ({", ".join(repr(c) for c in categories)})),
    event       TEXT NOT NULL CHECK (length(event) > 0),
    outcome     TEXT NOT NULL CHECK (outcome IN ({", ".join(repr(o) for o in OUTCOMES)})),
    message     TEXT NOT NULL CHECK (length(message) > 0),
    file_id     INTEGER REFERENCES registered_files(id),
    run_id      INTEGER REFERENCES verification_runs(id),
    path        TEXT,
    detail      TEXT
)
"""


_ACTIVITY_TABLE = _activity_table("activity_log", CATEGORIES)  # schema 6 (a new database)
_ACTIVITY_TABLE_V5 = _activity_table("activity_log", CATEGORIES_V5)  # exactly what schema 5 had

# Insert-only, like the verification history: no update, no delete, and no REPLACE (which deletes a conflicting row without
# firing the delete trigger). No retention or cleanup exists; adding one would be its own approved migration.
_ACTIVITY_PROTECTIONS = (
    """
CREATE TRIGGER activity_log_no_update BEFORE UPDATE ON activity_log
BEGIN SELECT RAISE(ABORT, 'the activity log cannot be changed'); END
""",
    """
CREATE TRIGGER activity_log_no_delete BEFORE DELETE ON activity_log
BEGIN SELECT RAISE(ABORT, 'the activity log cannot be deleted'); END
""",
    """
CREATE TRIGGER activity_log_no_replace BEFORE INSERT ON activity_log
WHEN EXISTS (SELECT 1 FROM activity_log WHERE id = NEW.id)
BEGIN SELECT RAISE(ABORT, 'the activity log cannot be replaced'); END
""",
)
# At most one recovery entry per (event, request id): recording a restore event again (after a crash, or by a second instance)
# is a no-op. `detail` is the request id for these entries. (NULLs are distinct to SQLite, so recording requires a detail.)
_ACTIVITY_ONCE_INDEX = (
    "CREATE UNIQUE INDEX activity_recovery_once ON activity_log (event, detail) WHERE category = 'recovery'"
)
_ACTIVITY_SCHEMA = (_ACTIVITY_TABLE, *_ACTIVITY_PROTECTIONS, _ACTIVITY_ONCE_INDEX)  # a new database
_ACTIVITY_SCHEMA_V5 = (_ACTIVITY_TABLE_V5, *_ACTIVITY_PROTECTIONS)  # what the 4 -> 5 migration creates

_SCHEMA = (
    _REGISTERED_FILES_TABLE,
    _BASELINES_TABLE.format(name="baselines"),
    *_BASELINE_PROTECTIONS,
    *_FILE_PROTECTIONS,
    *_VERIFICATION_SCHEMA,
    *_ACTIVITY_SCHEMA,
)

_BASELINE_COLUMNS = "id, file_id, algorithm, sha256, size_bytes, created_at, origin"


def _migrate_2_to_3(conn: sqlite3.Connection) -> None:
    """Schema 2 -> 3: allow the baseline origin 'explicit_later_creation'.

    SQLite cannot change a CHECK constraint in place, so the baselines table is
    rebuilt: the rows are copied unchanged (same ids, hashes, timestamps and
    origins) into a table with the new constraint, the copy is verified, the old
    table is dropped, and the protections (index and triggers, which go with the
    old table) are recreated. The caller runs this inside one transaction, so
    any failure here leaves the database exactly as it was.
    """
    conn.execute(_BASELINES_TABLE.format(name="baselines_v3"))
    conn.execute(
        f"INSERT INTO baselines_v3 ({_BASELINE_COLUMNS}) "
        f"SELECT {_BASELINE_COLUMNS} FROM baselines ORDER BY id"
    )
    old_rows = conn.execute("SELECT count(*) FROM baselines").fetchone()[0]
    new_rows = conn.execute("SELECT count(*) FROM baselines_v3").fetchone()[0]
    differing = conn.execute(
        f"SELECT count(*) FROM (SELECT {_BASELINE_COLUMNS} FROM baselines "
        f"EXCEPT SELECT {_BASELINE_COLUMNS} FROM baselines_v3)"
    ).fetchone()[0]
    if old_rows != new_rows or differing:
        raise StorageError(
            "The database upgrade was cancelled because the copied baselines did not match "
            "the originals. The database has not been modified."
        )
    conn.execute("DROP TABLE baselines")  # also drops its index and triggers
    conn.execute("ALTER TABLE baselines_v3 RENAME TO baselines")
    for statement in _BASELINE_PROTECTIONS:
        conn.execute(statement)


def _migrate_3_to_4(conn: sqlite3.Connection) -> None:
    """Schema 3 -> 4: add insert-only verification history.

    Purely additive: four new tables with their indexes and protections, and one
    unique index on baselines (id, file_id). No existing table is rebuilt and no
    existing row is touched. The caller runs this inside one transaction, so any
    failure leaves the database exactly as it was.
    """
    for statement in _VERIFICATION_SCHEMA:
        conn.execute(statement)


def _migrate_4_to_5(conn: sqlite3.Connection) -> None:
    """Schema 4 -> 5: add the insert-only activity log.

    Purely additive: one new table with its protections. No existing table is rebuilt and no existing row is touched
    (no registration, baseline or history record, and nothing is written to the new table). The caller runs this inside
    one transaction, so any failure leaves the database exactly as it was.
    """
    for statement in _ACTIVITY_SCHEMA_V5:
        conn.execute(statement)


_ACTIVITY_COLUMNS = "id, occurred_at, category, event, outcome, message, file_id, run_id, path, detail"


def _migrate_5_to_6(conn: sqlite3.Connection) -> None:
    """Schema 5 -> 6: let the activity log hold the categories backup, recovery and retention.

    SQLite cannot change a CHECK constraint in place, so the one table is rebuilt (as in the 2 -> 3 step): every entry is
    copied unchanged (same id, time, text and links) into a table with the wider constraint, the copy is verified, the old
    table is dropped (its triggers go with it) and the insert-only protections are recreated. The caller runs this inside
    one transaction, so any failure leaves the database exactly as it was.
    """
    conn.execute(_activity_table("activity_log_v6", CATEGORIES))
    conn.execute(
        f"INSERT INTO activity_log_v6 ({_ACTIVITY_COLUMNS}) SELECT {_ACTIVITY_COLUMNS} FROM activity_log ORDER BY id"
    )
    old_rows = conn.execute("SELECT count(*) FROM activity_log").fetchone()[0]
    new_rows = conn.execute("SELECT count(*) FROM activity_log_v6").fetchone()[0]
    differing = conn.execute(
        f"SELECT count(*) FROM (SELECT {_ACTIVITY_COLUMNS} FROM activity_log "
        f"EXCEPT SELECT {_ACTIVITY_COLUMNS} FROM activity_log_v6)"
    ).fetchone()[0]
    if old_rows != new_rows or differing:
        raise StorageError(
            "The database upgrade was cancelled because the copied activity entries did not match the originals. "
            "The database has not been modified."
        )
    conn.execute("DROP TABLE activity_log")  # also drops its triggers
    conn.execute("ALTER TABLE activity_log_v6 RENAME TO activity_log")
    for statement in _ACTIVITY_PROTECTIONS:
        conn.execute(statement)


def _migrate_6_to_7(conn: sqlite3.Connection) -> None:
    """Schema 6 -> 7: add the unique index that makes recovery entries idempotent.

    Purely additive: one index, no table rebuilt and no row touched. (No recovery entry can exist in schema 6, so the index
    cannot meet a duplicate.) The caller runs this inside one transaction, so any failure leaves the database as it was.
    """
    conn.execute(_ACTIVITY_ONCE_INDEX)


# Supported upgrades: old schema version -> the function that upgrades it by one version.
_MIGRATIONS = {2: _migrate_2_to_3, 3: _migrate_3_to_4, 4: _migrate_4_to_5, 5: _migrate_5_to_6, 6: _migrate_6_to_7}


class StorageError(Exception):
    """Local storage could not be used safely. ``str(error)`` is user-readable."""


class AlreadyRegisteredError(StorageError):
    """The file is already registered; its record and baseline were left alone."""


class NotRegisteredError(StorageError):
    """No such registration exists, so nothing was written."""


class BaselineExistsError(StorageError):
    """The registration already has a baseline; it was left unchanged."""


@dataclass(frozen=True)
class RegisteredFile:
    id: int
    path: str
    file_name: str
    size_bytes: int
    registered_at: str  # UTC, ISO 8601
    baseline_sha256: str | None
    baseline_created_at: str | None
    baseline_size_bytes: int | None = None  # size of the file when the baseline was created

    @property
    def status(self) -> str:
        return STATUS_UNVERIFIED


# Verification outcomes (verification_results.outcome). The first four are DEFINITIVE findings; INCOMPLETE
# is a valid result that records an attempt which could not produce a finding.
OUTCOME_MATCH = "MATCH"
OUTCOME_CHANGED = "CHANGED"
OUTCOME_MISSING = "MISSING"
OUTCOME_INACCESSIBLE = "INACCESSIBLE"
OUTCOME_INCOMPLETE = "INCOMPLETE"
DEFINITIVE_OUTCOMES = (OUTCOME_MATCH, OUTCOME_CHANGED, OUTCOME_MISSING, OUTCOME_INACCESSIBLE)

# How a run ended (verification_run_ends.state), written only when the application knows.
END_COMPLETED = "completed"  # finished processing and recorded the outcome (not "everything verified")
END_CANCELLED = "cancelled"  # the user cancelled, or the window was closed
END_ABORTED = "aborted"  # this application knew the run stopped without completing (e.g. result not saved)

# The state of an ATTEMPT that has no result: derived when read, never stored for "no completion recorded".
ATTEMPT_CANCELLED = "CANCELLED"
ATTEMPT_ABORTED = "ABORTED"
ATTEMPT_NO_COMPLETION = "NO COMPLETION RECORDED"  # unclassified: it may be running elsewhere, or have crashed

SCOPE_SINGLE_FILE = "single_file"
SCOPE_MULTI_FILE = "multi_file"  # reserved for bulk verification (a later slice)

REASON_RESULT_NOT_SAVED = "result_not_saved"
REASON_RESULT_UNCONFIRMED = "result_save_unconfirmed"  # the save failed and the database could not be read back

# Why a registration was left out of a multi-file run (decided inside the start transaction).
SKIP_NOT_REGISTERED = "no longer registered"
SKIP_NO_BASELINE = "no trusted baseline"


class NoBaselineError(StorageError):
    """The registration has no trusted baseline, so it cannot be verified."""


@dataclass(frozen=True)
class VerificationRun:
    """A started run that attempts to verify one registered file against one baseline."""

    run_id: int
    file_id: int
    baseline_id: int
    started_at: str  # UTC, ISO 8601


@dataclass(frozen=True)
class RunTarget:
    """One file a run will verify: its run/baseline reference and the registration as re-read at start."""

    run: VerificationRun
    record: RegisteredFile


@dataclass(frozen=True)
class SkippedTarget:
    file_id: int
    path: str | None  # None when the registration no longer exists
    reason: str  # SKIP_NOT_REGISTERED or SKIP_NO_BASELINE


@dataclass(frozen=True)
class MultiRunStart:
    """What a multi-file run started with. ``run_id`` is None when nothing was eligible (nothing was recorded)."""

    run_id: int | None
    targets: tuple[RunTarget, ...]
    skipped: tuple[SkippedTarget, ...]


@dataclass(frozen=True)
class StoredResult:
    id: int
    run_id: int
    file_id: int
    baseline_id: int
    outcome: str
    current_sha256: str | None
    current_size: int | None
    reason: str | None
    detail: str | None
    checked_at: str  # UTC, ISO 8601

    @property
    def definitive(self) -> bool:
        return self.outcome in DEFINITIVE_OUTCOMES


@dataclass(frozen=True)
class FileHistory:
    """What the database holds about one file's verification attempts.

    * latest ATTEMPT: the newest run that targeted the file, whatever became of it
    * latest RECORDED RESULT: the newest result row of any outcome (including INCOMPLETE)
    * latest DEFINITIVE verification: the newest MATCH / CHANGED / MISSING / INACCESSIBLE result

    An older definitive result never stands in for a newer attempt: use
    ``definitive_is_latest_attempt`` before presenting it as the latest.
    """

    file_id: int
    attempt_run_id: int
    attempt_state: str  # an outcome, or ATTEMPT_CANCELLED / ATTEMPT_ABORTED / ATTEMPT_NO_COMPLETION
    attempt_at: str  # the result's checked_at, or else when the run started
    attempt_reason: str | None
    latest_result: StoredResult | None
    definitive: StoredResult | None

    @property
    def definitive_is_latest_attempt(self) -> bool:
        return self.definitive is not None and self.definitive.run_id == self.attempt_run_id


@dataclass(frozen=True)
class RunOverview:
    """One verification run as the history viewer lists it (read-only; counts are of SAVED results)."""

    run_id: int
    scope: str  # SCOPE_SINGLE_FILE or SCOPE_MULTI_FILE
    started_at: str
    state: str | None  # END_COMPLETED / END_CANCELLED / END_ABORTED, or None: no end record
    end_reason: str | None
    ended_at: str | None
    targets: int
    counts: dict  # outcome -> number of saved results

    @property
    def saved(self) -> int:
        return sum(self.counts.values())

    @property
    def without_result(self) -> int:
        return self.targets - self.saved


@dataclass(frozen=True)
class RunDetailRow:
    """One target of a run, with the baseline it checked and its saved result (None: no result was saved)."""

    file_id: int
    file_name: str
    path: str  # the CURRENT registration's path (history stores only the file id)
    baseline_id: int
    baseline_sha256: str
    baseline_size: int
    baseline_created_at: str
    baseline_origin: str
    result: StoredResult | None


_RESULT_COLUMNS = "id, run_id, file_id, baseline_id, outcome, current_sha256, current_size, reason, detail, checked_at"


def default_data_dir() -> Path:
    """Per-user data folder (outside the repository and any registered files)."""
    override = os.environ.get(DATA_DIR_ENV_VAR)
    if override:
        return Path(override)
    base = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData" / "Local")
    return Path(base) / "Hash-Helper"


def default_database_path() -> Path:
    return default_data_dir() / DATABASE_FILE_NAME


def path_key(path: str | os.PathLike[str]) -> str:
    """Identity key for a path: absolute, normalised, case-folded on Windows.

    Symbolic links and junctions are deliberately not resolved.
    """
    return os.path.normcase(os.path.normpath(os.path.abspath(path)))


def _utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


class Store:
    """A single-threaded handle to the Hash-Helper database."""

    def __init__(self, connection: sqlite3.Connection) -> None:
        self._conn = connection
        self.migrated_from: int | None = None  # set when this open upgraded an older schema
        self.safety_copy = None  # the BackupResult of the safety copy made before that upgrade, if there was one
        self._require_foreign_keys()  # every construction path: no handle exists without enforcement

    def _require_foreign_keys(self) -> None:
        """Turn foreign-key enforcement on and PROVE it is on; the history relies on it.

        The pragma is silently ignored inside a transaction or by a SQLite build without foreign-key
        support, so its effect is read back. If it cannot be enabled, nothing is opened or written.
        """
        try:
            self._conn.execute("PRAGMA foreign_keys = ON")
            enabled = self._conn.execute("PRAGMA foreign_keys").fetchone()
        except sqlite3.Error as exc:
            raise StorageError(f"Foreign-key enforcement could not be enabled: {exc}") from exc
        if not enabled or enabled[0] != 1:
            raise StorageError(
                "Hash-Helper could not enable foreign-key enforcement in SQLite, which its records depend on, "
                "so the database was not opened and nothing was changed."
            )

    @classmethod
    def open(cls, database_path: str | os.PathLike[str]) -> "Store":
        """Open (creating if new) the database at ``database_path``."""
        path = Path(database_path)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(path, isolation_level=None)  # explicit transactions
        except (OSError, sqlite3.Error) as exc:
            raise StorageError(f"Could not open the Hash-Helper database at {path}: {exc}") from exc
        try:
            store = cls(conn)
        except StorageError:
            conn.close()
            raise
        try:
            store._prepare(path)
        except StorageError:
            conn.close()
            raise
        except sqlite3.Error as exc:
            conn.close()
            raise StorageError(f"The Hash-Helper database at {path} could not be read: {exc}") from exc
        return store

    def close(self) -> None:
        self._conn.close()

    # -- schema ------------------------------------------------------------

    def _prepare(self, path: Path) -> None:
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise StorageError(
                f"The database at {path} was created by a newer version of Hash-Helper "
                f"(schema {version}); it has not been modified."
            )
        if version == 0:
            self._initialize_schema(path)
        elif version < SCHEMA_VERSION:
            if version not in _MIGRATIONS:
                raise StorageError(
                    f"The database at {path} uses an older, unsupported schema (version {version}; "
                    f"this version of Hash-Helper needs {SCHEMA_VERSION}). It has not been modified, "
                    "and no automatic migration is available."
                )
            # The mandatory safety copy comes first. Without a validated copy no migration step runs, and the database is
            # left exactly as it is (this is the one write startup is allowed to make before an upgrade: new files only).
            copy = self._make_safety_copy(path, version)
            self._migrate(path, version)
            self.safety_copy = copy
            self._verify_schema(path)
            self._record_safety_copy(copy, version)  # after the upgrade, best effort; it can never change the outcome
            return
        self._verify_schema(path)

    def _make_safety_copy(self, path: Path, version: int):
        """Copy the database (still at its OLD schema) into ``pre-migration-backups`` beside it and validate the copy against
        that schema. Raises StorageError, before anything is migrated, if that cannot be done."""
        self._verify_schema(path, version)  # a database that is not the expected old schema is refused as before, uncopied
        result = backup.make_safety_copy(self._conn, path.parent / backup.SAFETY_FOLDER_NAME)
        if result.state != backup.STATE_CREATED:
            raise StorageError(
                f"The database at {path} was not upgraded and has not been modified, because the mandatory safety copy "
                f"could not be created and validated: {result.reason}"
            )
        return result

    def _record_safety_copy(self, copy, from_version: int) -> None:
        """Record that the safety copy was made. The copy is already complete and the upgrade already committed: a failure
        here is swallowed and changes nothing. (It describes the copy only, not the upgrade's outcome.)"""
        try:
            self.record_activity(NewActivity(
                CATEGORY_BACKUP, EV_SAFETY_COPY_CREATED, OUTCOME_COMPLETED,
                f"Created and validated a safety copy of the database (schema version {from_version}) before a schema "
                f"upgrade: {Path(copy.path).name}.",
                path=copy.path, detail=Path(copy.path).name,
            ))
        except Exception:  # noqa: BLE001
            try:
                if self._conn.in_transaction:
                    self._conn.execute("ROLLBACK")
            except Exception:  # noqa: BLE001
                pass

    def _migrate(self, path: Path, version: int) -> None:
        """Upgrade a supported older schema, one step at a time.

        Every step runs in ONE transaction: it either completes (new structure,
        all data intact, new version number) or leaves the database exactly as it
        was. The old structure is checked first, and the data is verified before
        the old table is dropped, so a database that does not look right is
        rejected without being touched.
        """
        original = version
        while version < SCHEMA_VERSION:
            with self._transaction():
                if self._conn.execute("PRAGMA user_version").fetchone()[0] != version:
                    return  # another process migrated it just now
                self._verify_schema(path, version)  # raises (and rolls back) if it is not the expected old schema
                _MIGRATIONS[version](self._conn)
                violations = self._conn.execute("PRAGMA foreign_key_check").fetchall()
                if violations:
                    raise StorageError(
                        f"The upgrade of the database at {path} was cancelled because it found "
                        "inconsistent records. The database has not been modified."
                    )
                self._conn.execute(f"PRAGMA user_version = {version + 1}")
            version += 1
        self.migrated_from = original

    def _verify_schema(self, path: Path, version: int = SCHEMA_VERSION) -> None:
        """Refuse a database whose structure or protections differ from the expected schema."""
        missing = schema_problems(self._conn, version)
        if missing:
            raise StorageError(
                f"The database at {path} does not match the expected Hash-Helper schema "
                f"(missing: {', '.join(missing)}). It has not been modified."
            )

    def _initialize_schema(self, path: Path) -> None:
        """Create the schema in an empty database, in one transaction.

        The checks are repeated inside the transaction so that a second
        process initialising the same new database at the same moment cannot
        cause a duplicate-schema failure.
        """
        with self._transaction():
            if self._conn.execute("PRAGMA user_version").fetchone()[0] != 0:
                return  # someone else just initialised it
            if self._conn.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]:
                raise StorageError(
                    f"The file at {path} is not a recognised Hash-Helper database; "
                    "it has not been modified."
                )
            for statement in _SCHEMA:
                self._conn.execute(statement)
            self._conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")

    @contextmanager
    def _transaction(self) -> Iterator[None]:
        self._conn.execute("BEGIN IMMEDIATE")
        try:
            yield
        except BaseException:
            if self._conn.in_transaction:  # SQLite may already have rolled back
                self._conn.execute("ROLLBACK")
            raise
        else:
            try:
                self._conn.execute("COMMIT")
            except BaseException:
                if self._conn.in_transaction:  # a failed COMMIT must not leave the transaction open
                    self._conn.execute("ROLLBACK")
                raise

    # -- operations ----------------------------------------------------------

    def get_by_path(self, path: str | os.PathLike[str]) -> RegisteredFile | None:
        try:
            row = self._conn.execute(_SELECT + " WHERE f.path_key = ?", (path_key(path),)).fetchone()
        except sqlite3.Error as exc:
            raise StorageError(f"Could not read the Hash-Helper database: {exc}") from exc
        return _to_record(row) if row else None

    def list_registered(self) -> list[RegisteredFile]:
        """All registered files, oldest registration first. Read-only."""
        try:
            rows = self._conn.execute(_SELECT_ALL + " ORDER BY f.id").fetchall()
        except sqlite3.Error as exc:
            raise StorageError(f"Could not read the Hash-Helper database: {exc}") from exc
        return [_to_record(row) for row in rows]

    def add_registration_without_baseline(
        self, path: str | os.PathLike[str], size_bytes: int
    ) -> RegisteredFile:
        """Record a file WITHOUT a trusted baseline (an intentional, valid mode).

        The file's contents are not read here: ``size_bytes`` comes from file
        metadata supplied by the caller. No baseline row is ever created, so the
        file stays UNVERIFIED until a baseline is explicitly authorized. If the
        path is already registered nothing is written (AlreadyRegisteredError);
        on any other failure the transaction is rolled back and nothing remains.
        """
        key = path_key(path)
        absolute = os.path.abspath(path)
        file_name = Path(path).name
        now = _utc_now()
        try:
            with self._transaction():
                file_id = self._conn.execute(
                    "INSERT INTO registered_files (path, path_key, file_name, size_bytes, registered_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (absolute, key, file_name, size_bytes, now),
                ).lastrowid
                # Built BEFORE the commit, so that nothing which could fail is left to run after it:
                # a failure here rolls everything back, and once COMMIT has succeeded only `return` remains.
                record = RegisteredFile(file_id, absolute, file_name, size_bytes, now, None, None, None)
                self._log(
                    now, CATEGORY_REGISTRATION, EV_REGISTRATION_ADDED_NO_BASELINE, OUTCOME_RECORDED,
                    f"Registered {file_name} without a baseline.", file_id=file_id, path=absolute,
                )
        except sqlite3.IntegrityError as exc:
            if self.get_by_path(path) is not None:
                raise AlreadyRegisteredError(
                    "This file is already registered. Its existing record was not changed."
                ) from exc
            raise StorageError(f"The registration could not be saved (nothing was recorded): {exc}") from exc
        except sqlite3.Error as exc:
            raise StorageError(f"The registration could not be saved (nothing was recorded): {exc}") from exc
        return record

    def add_initial_baseline(self, file_id: int, result: HashResult) -> RegisteredFile:
        """Create the initial baseline for an EXISTING registration that has none.

        ``result`` must come from a completed, reliable hash of the registered
        file. In one transaction this confirms that the registration exists,
        that ``result`` is for the registered path (never a different file), and
        that no baseline exists yet, and then inserts the baseline. The
        registration record itself is not touched. An existing baseline is never
        replaced, updated or deleted: BaselineExistsError is raised instead, and
        on any failure the transaction is rolled back and nothing remains.
        """
        now = _utc_now()
        try:
            with self._transaction():
                row = self._conn.execute(
                    "SELECT id, path, path_key, file_name, size_bytes, registered_at "
                    "FROM registered_files WHERE id = ?",
                    (file_id,),
                ).fetchone()
                if row is None:
                    raise NotRegisteredError(
                        "This file is not registered, so no baseline was created."
                    )
                _id, path, registered_key, file_name, registered_size, registered_at = row
                if registered_key != path_key(result.path):
                    raise StorageError(
                        "The hashed file is not the registered file, so no baseline was created."
                    )
                if self._conn.execute(
                    "SELECT 1 FROM baselines WHERE file_id = ?", (file_id,)
                ).fetchone():
                    raise BaselineExistsError(
                        "This registration already has a baseline. It was not changed."
                    )
                self._conn.execute(
                    "INSERT INTO baselines (file_id, algorithm, sha256, size_bytes, created_at, origin) "
                    "VALUES (?, 'SHA-256', ?, ?, ?, ?)",
                    (file_id, result.sha256, result.size, now, ORIGIN_EXPLICIT_LATER_CREATION),
                )
                self._log(
                    now, CATEGORY_BASELINE, EV_BASELINE_CREATED, OUTCOME_RECORDED,
                    f"Created the baseline for {file_name}.", file_id=file_id, path=path,
                )
        except StorageError:
            raise
        except sqlite3.IntegrityError as exc:
            # The unique index rejected a second initial baseline (e.g. another instance won).
            raise BaselineExistsError(
                "This registration already has a baseline, or the baseline is invalid. "
                "Nothing was recorded."
            ) from exc
        except sqlite3.Error as exc:
            raise StorageError(f"The baseline could not be saved (nothing was recorded): {exc}") from exc
        return RegisteredFile(
            file_id, path, file_name, registered_size, registered_at, result.sha256, now, result.size
        )

    def add_registration(self, result: HashResult) -> RegisteredFile:
        """Record the file AND its initial baseline atomically.

        ``result`` must come from a completed, reliable hash of the file. If the
        path is already registered nothing is written (AlreadyRegisteredError).
        On any other failure the transaction is rolled back and nothing remains.
        """
        key = path_key(result.path)
        absolute = os.path.abspath(result.path)
        file_name = Path(result.path).name
        now = _utc_now()
        try:
            with self._transaction():
                file_id = self._conn.execute(
                    "INSERT INTO registered_files (path, path_key, file_name, size_bytes, registered_at) "
                    "VALUES (?, ?, ?, ?, ?)",
                    (absolute, key, file_name, result.size, now),
                ).lastrowid
                self._conn.execute(
                    "INSERT INTO baselines (file_id, algorithm, sha256, size_bytes, created_at, origin) "
                    "VALUES (?, 'SHA-256', ?, ?, ?, ?)",
                    (file_id, result.sha256, result.size, now, ORIGIN_INITIAL_REGISTRATION),
                )
                # Built BEFORE the commit (see add_registration_without_baseline): nothing that can
                # fail is left to run once the transaction has committed.
                record = RegisteredFile(file_id, absolute, file_name, result.size, now, result.sha256, now, result.size)
                self._log(
                    now, CATEGORY_REGISTRATION, EV_REGISTRATION_ADDED, OUTCOME_RECORDED,
                    f"Registered {file_name} and created its initial baseline.", file_id=file_id, path=absolute,
                )
        except sqlite3.IntegrityError as exc:
            if self.get_by_path(result.path) is not None:
                raise AlreadyRegisteredError(
                    "This file is already registered. Its existing record and baseline were not changed."
                ) from exc
            raise StorageError(f"The registration could not be saved (nothing was recorded): {exc}") from exc
        except sqlite3.Error as exc:
            raise StorageError(f"The registration could not be saved (nothing was recorded): {exc}") from exc
        return record

    # -- verification history ------------------------------------------------

    def begin_verification(self, file_id: int, expected_baseline_sha256: str) -> VerificationRun:
        """Record that a verification of one registered file is about to start (BEFORE any hashing).

        In ONE transaction this re-reads the file's baseline, checks that it is the one the caller
        loaded, and inserts the run and its target. If anything fails nothing is recorded and the
        caller must not hash the file. A run that is started and never ended is a valid state.
        """
        now = _utc_now()
        run_id: int | None = None
        try:
            with self._transaction():
                row = self._conn.execute(
                    "SELECT b.id, b.sha256 FROM registered_files f "
                    "LEFT JOIN baselines b ON b.file_id = f.id WHERE f.id = ? ORDER BY b.id DESC LIMIT 1",
                    (file_id,),
                ).fetchone()
                if row is None:
                    raise NotRegisteredError("This file is not registered, so verification was not started.")
                baseline_id, baseline_sha256 = row
                if baseline_id is None:
                    raise NoBaselineError("This registration has no trusted baseline, so it cannot be verified.")
                if baseline_sha256 != expected_baseline_sha256:
                    raise StorageError(
                        "The stored baseline is not the one this verification was prepared with, "
                        "so verification was not started."
                    )
                run_id = self._conn.execute(
                    "INSERT INTO verification_runs (scope, started_at) VALUES (?, ?)", (SCOPE_SINGLE_FILE, now)
                ).lastrowid
                self._conn.execute(
                    "INSERT INTO verification_run_targets (run_id, file_id, baseline_id) VALUES (?, ?, ?)",
                    (run_id, file_id, baseline_id),
                )
                run = VerificationRun(run_id, file_id, baseline_id, now)  # built before the commit
                name, location = self._conn.execute(
                    "SELECT file_name, path FROM registered_files WHERE id = ?", (file_id,)
                ).fetchone()
                self._log(
                    now, CATEGORY_VERIFICATION, EV_RUN_STARTED, OUTCOME_STARTED,
                    f"Verification of {name} started (run #{run_id}).", file_id=file_id, run_id=run_id, path=location,
                )
        except StorageError:
            raise
        except sqlite3.Error as exc:
            note = ""
            if run_id is not None:
                try:
                    if self._conn.execute("SELECT 1 FROM verification_runs WHERE id = ?", (run_id,)).fetchone():
                        note = " A record of this attempt may exist; it shows as “No completion recorded”."
                except sqlite3.Error:
                    note = " Whether a record of this attempt exists could not be checked."
            raise StorageError(
                f"Verification could not be started and the file was not read: {exc}.{note}"
            ) from exc
        return run

    def record_verification_result(
        self,
        run: VerificationRun,
        outcome: str,
        *,
        current_sha256: str | None = None,
        current_size: int | None = None,
        reason: str | None = None,
        detail: str | None = None,
        complete_run: bool = True,
    ) -> StoredResult:
        """Save the run's result AND (by default) mark the run completed, in ONE transaction.

        A multi-file run passes ``complete_run=False`` for every target but the last, so each result is
        committed on its own and survives a later cancellation or failure; the last target's result is
        committed together with the run's ``completed`` end.

        "Completed" means the application finished processing the run and recorded its outcome;
        the outcome itself (which may be INCOMPLETE) says whether the file was definitively verified.
        On any failure nothing is saved. Use ``find_result`` to learn what the database holds after a failure.
        """
        now = _utc_now()
        try:
            with self._transaction():
                result_id = self._conn.execute(
                    "INSERT INTO verification_results (run_id, file_id, baseline_id, outcome, current_sha256, "
                    "current_size, reason, detail, checked_at) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (run.run_id, run.file_id, run.baseline_id, outcome, current_sha256, current_size, reason, detail, now),
                ).lastrowid
                if complete_run:
                    self._conn.execute(
                        "INSERT INTO verification_run_ends (run_id, state, ended_at, reason) VALUES (?, ?, ?, NULL)",
                        (run.run_id, END_COMPLETED, now),
                    )
                    self._log_run_end(now, run.run_id, END_COMPLETED, None)
                saved = StoredResult(
                    result_id, run.run_id, run.file_id, run.baseline_id, outcome,
                    current_sha256, current_size, reason, detail, now,
                )  # built before the commit: nothing that can fail runs after it
        except sqlite3.Error as exc:
            raise StorageError(f"The verification result could not be saved: {exc}") from exc
        return saved

    def begin_multi_verification(self, file_ids) -> MultiRunStart:
        """Start ONE ``multi_file`` run for the eligible files among ``file_ids`` (BEFORE any hashing).

        In a single transaction every registration and baseline is RE-READ (nothing the caller or the
        window remembered is trusted), files that are not registered or have no trusted baseline are
        set aside with their reason, and the run plus every eligible target is inserted. If nothing is
        eligible nothing is written and ``run_id`` is None. If anything fails nothing is recorded and
        the caller must not hash any file. Baselines are never created or changed here.
        """
        ids = list(dict.fromkeys(file_ids))  # each file once, in the order given
        now = _utc_now()
        run_id: int | None = None
        try:
            with self._transaction():
                eligible: list[tuple[RegisteredFile, int]] = []
                skipped: list[SkippedTarget] = []
                for file_id in ids:
                    row = self._conn.execute(_SELECT_WITH_BASELINE_ID + " WHERE f.id = ?", (file_id,)).fetchone()
                    if row is None:
                        skipped.append(SkippedTarget(file_id, None, SKIP_NOT_REGISTERED))
                        continue
                    record, baseline_id = _to_record(row[:-1]), row[-1]
                    if baseline_id is None:
                        skipped.append(SkippedTarget(file_id, record.path, SKIP_NO_BASELINE))
                    else:
                        eligible.append((record, baseline_id))
                if not eligible:
                    return MultiRunStart(None, (), tuple(skipped))
                run_id = self._conn.execute(
                    "INSERT INTO verification_runs (scope, started_at) VALUES (?, ?)", (SCOPE_MULTI_FILE, now)
                ).lastrowid
                targets = []
                for record, baseline_id in eligible:
                    self._conn.execute(
                        "INSERT INTO verification_run_targets (run_id, file_id, baseline_id) VALUES (?, ?, ?)",
                        (run_id, record.id, baseline_id),
                    )
                    targets.append(RunTarget(VerificationRun(run_id, record.id, baseline_id, now), record))
                started = MultiRunStart(run_id, tuple(targets), tuple(skipped))  # built before the commit
                left_out = f"; {plural(len(skipped), 'file')} left out (not registered or no trusted baseline)" if skipped else ""
                self._log(
                    now, CATEGORY_VERIFICATION, EV_RUN_STARTED, OUTCOME_STARTED,
                    f"Verification run #{run_id} started for {plural(len(targets), 'file')}{left_out}.", run_id=run_id,
                )
        except StorageError:
            raise
        except sqlite3.Error as exc:
            note = ""
            if run_id is not None:
                try:
                    if self._conn.execute("SELECT 1 FROM verification_runs WHERE id = ?", (run_id,)).fetchone():
                        note = " A record of this run may exist; it shows as “No completion recorded”."
                except sqlite3.Error:
                    note = " Whether a record of this run exists could not be checked."
            raise StorageError(
                f"The verification run could not be started and no file was read: {exc}.{note}"
            ) from exc
        return started

    def end_verification(self, run: VerificationRun, state: str, reason: str | None = None) -> None:
        """Record that a run ended WITHOUT completing: cancelled, or aborted (this application knew)."""
        if state not in (END_CANCELLED, END_ABORTED):
            raise ValueError("only a cancelled or aborted end can be recorded without a result")
        now = _utc_now()
        try:
            with self._transaction():
                self._conn.execute(
                    "INSERT INTO verification_run_ends (run_id, state, ended_at, reason) VALUES (?, ?, ?, ?)",
                    (run.run_id, state, now, reason),
                )
                self._log_run_end(now, run.run_id, state, reason)
        except sqlite3.Error as exc:
            raise StorageError(f"The end of the verification run could not be recorded: {exc}") from exc

    # -- the activity log -----------------------------------------------------

    def _log(
        self, now: str, category: str, event: str, outcome: str, message: str, *,
        file_id: int | None = None, run_id: int | None = None, path: str | None = None, detail: str | None = None,
    ) -> None:
        """Insert an entry INSIDE the caller's transaction: it commits or rolls back together with the fact it describes."""
        self._conn.execute(
            "INSERT INTO activity_log (occurred_at, category, event, outcome, message, file_id, run_id, path, detail) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (now, category, event, outcome, message, file_id, run_id, path, detail),
        )

    def _log_run_end(self, now: str, run_id: int, state: str, reason: str | None) -> None:
        """The entry for a run's end, written in the same transaction as the end record (so it is never ahead of it).

        It summarises what the history holds for the run (counts by outcome); the per-file results stay in the history.
        """
        targets = self._conn.execute(
            "SELECT count(*) FROM verification_run_targets WHERE run_id = ?", (run_id,)
        ).fetchone()[0]
        counts = dict(self._conn.execute(
            "SELECT outcome, count(*) FROM verification_results WHERE run_id = ? GROUP BY outcome", (run_id,)
        ).fetchall())
        saved = sum(counts.values())
        words = (("MATCH", "matched"), ("CHANGED", "changed"), ("MISSING", "missing"), ("INACCESSIBLE", "inaccessible"),
                 ("INCOMPLETE", "incomplete"))
        parts = ", ".join(f"{counts[key]} {word}" for key, word in words if counts.get(key))
        tail = f" ({parts})" if parts else ""
        if state == END_COMPLETED:
            event, outcome = EV_RUN_COMPLETED, OUTCOME_COMPLETED
            message = f"Verification run #{run_id} completed: {plural(saved, 'result')} recorded{tail}."
        else:
            event, outcome = (EV_RUN_CANCELLED, OUTCOME_CANCELLED) if state == END_CANCELLED else (EV_RUN_ABORTED, OUTCOME_ABORTED)
            word = "cancelled" if state == END_CANCELLED else "aborted"
            message = f"Verification run #{run_id} was {word} after {saved} of {plural(targets, 'result')} had been saved{tail}."
        self._log(now, CATEGORY_VERIFICATION, event, outcome, message, run_id=run_id, detail=reason)

    def record_activity(self, entry: NewActivity) -> int:
        """Record an entry that has no committed fact behind it (best effort). Returns its id.

        It writes only the activity log: no registration, baseline or history row is read or changed. A failure raises
        StorageError and leaves nothing behind.
        """
        try:
            with self._transaction():
                self._log(
                    _utc_now(), entry.category, entry.event, entry.outcome, entry.message,
                    file_id=entry.file_id, run_id=entry.run_id, path=entry.path, detail=entry.detail,
                )
                return self._conn.execute("SELECT last_insert_rowid()").fetchone()[0]
        except sqlite3.Error as exc:
            raise StorageError(f"The activity could not be recorded: {exc}") from exc

    def record_activity_once(self, entry: NewActivity) -> bool:
        """Record a recovery entry AT MOST ONCE per (event, request id). Returns True if it was inserted, False if it was
        already there. Atomic (one statement under the unique index), so two instances racing cannot both insert it.

        The entry's ``detail`` must be its request id. Writes only the activity log.
        """
        if entry.category != CATEGORY_RECOVERY or not entry.detail:
            raise StorageError("An idempotent entry must be a recovery entry with its request id as the detail.")
        try:
            with self._transaction():
                cursor = self._conn.execute(
                    "INSERT OR IGNORE INTO activity_log (occurred_at, category, event, outcome, message, file_id, run_id, "
                    "path, detail) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)",
                    (_utc_now(), entry.category, entry.event, entry.outcome, entry.message, entry.file_id, entry.run_id,
                     entry.path, entry.detail),
                )
                return cursor.rowcount == 1
        except sqlite3.Error as exc:
            raise StorageError(f"The activity could not be recorded: {exc}") from exc

    def list_activity(self, limit: int = 200, before_id: int | None = None) -> list[ActivityEntry]:
        """Newest first, ``limit`` entries, optionally only those older than ``before_id``. Read-only."""
        sql = "SELECT id, occurred_at, category, event, outcome, message, file_id, run_id, path, detail FROM activity_log"
        params: tuple = ()
        if before_id is not None:
            sql += " WHERE id < ?"
            params = (before_id,)
        try:
            rows = self._conn.execute(sql + " ORDER BY id DESC LIMIT ?", (*params, limit)).fetchall()
        except sqlite3.Error as exc:
            raise StorageError(f"Could not read the activity log: {exc}") from exc
        return [ActivityEntry(*row) for row in rows]

    def find_result(self, run: VerificationRun) -> StoredResult | None:
        """The result the database holds for this run's file, or None. Read-only.

        Raises StorageError when the database cannot be read (the answer is then unknown).
        """
        try:
            row = self._conn.execute(
                f"SELECT {_RESULT_COLUMNS} FROM verification_results WHERE run_id = ? AND file_id = ?",
                (run.run_id, run.file_id),
            ).fetchone()
        except sqlite3.Error as exc:
            raise StorageError(f"Could not read the Hash-Helper database: {exc}") from exc
        return StoredResult(*row) if row else None

    def verification_overview(self, file_ids=None) -> dict[int, FileHistory]:
        """Per file, the latest attempt, latest recorded result and latest definitive result. Read-only.

        ``file_ids`` limits the answer to those files (a cheap refresh of single rows or of one run's
        files), asked in batches so that a large run never falls back to scanning the whole history;
        None means all files.
        """
        if file_ids is None:
            return self._overview("", "", ())
        wanted = sorted(set(file_ids))
        overview: dict[int, FileHistory] = {}
        for start in range(0, len(wanted), 500):  # well under SQLite's variable limit
            batch = tuple(wanted[start : start + 500])
            marks = ",".join("?" * len(batch))
            overview.update(self._overview(f" AND t.file_id IN ({marks})", f" AND file_id IN ({marks})", batch))
        return overview

    def list_verification_runs(self, limit: int = 200, before_id: int | None = None) -> list[RunOverview]:
        """Runs, NEWEST FIRST (by run id, never by timestamp), at most ``limit`` of those older than ``before_id``.

        Read-only. Counts are of results that are actually saved; a target without a result is simply not counted.
        Raises StorageError when the database cannot be read.
        """
        limit = max(1, min(int(limit), 1000))
        try:
            runs = self._conn.execute(
                "SELECT r.id, r.scope, r.started_at, e.state, e.reason, e.ended_at "
                "FROM verification_runs r LEFT JOIN verification_run_ends e ON e.run_id = r.id "
                + ("WHERE r.id < ? " if before_id is not None else "")
                + "ORDER BY r.id DESC LIMIT ?",
                ((before_id, limit) if before_id is not None else (limit,)),
            ).fetchall()
            ids = [row[0] for row in runs]
            marks = ",".join("?" * len(ids))
            targets = dict(
                self._conn.execute(
                    f"SELECT run_id, count(*) FROM verification_run_targets WHERE run_id IN ({marks}) GROUP BY run_id",
                    ids,
                ).fetchall()
            ) if ids else {}
            counts: dict[int, dict] = {}
            if ids:
                for run_id, outcome, n in self._conn.execute(
                    f"SELECT run_id, outcome, count(*) FROM verification_results WHERE run_id IN ({marks}) "
                    "GROUP BY run_id, outcome",
                    ids,
                ):
                    counts.setdefault(run_id, {})[outcome] = n
        except sqlite3.Error as exc:
            raise StorageError(f"Could not read the Hash-Helper database: {exc}") from exc
        return [
            RunOverview(rid, scope, started, state, reason, ended, targets.get(rid, 0), counts.get(rid, {}))
            for rid, scope, started, state, reason, ended in runs
        ]

    def verification_run_detail(self, run_id: int) -> list[RunDetailRow]:
        """Every target of one run, in the order the run processed them, with its saved result if it has one.

        Read-only. The baseline shown is the one the run recorded (``baseline_id``), never a newer one, and
        nothing is recalculated. Raises StorageError when the database cannot be read.
        """
        try:
            found = self._conn.execute(
                "SELECT t.file_id, f.file_name, f.path, t.baseline_id, b.sha256, b.size_bytes, b.created_at, b.origin, "
                "res.id, res.run_id, res.file_id, res.baseline_id, res.outcome, res.current_sha256, res.current_size, "
                "res.reason, res.detail, res.checked_at "
                "FROM verification_run_targets t "
                "JOIN registered_files f ON f.id = t.file_id "
                "JOIN baselines b ON b.id = t.baseline_id "
                "LEFT JOIN verification_results res ON res.run_id = t.run_id AND res.file_id = t.file_id "
                "WHERE t.run_id = ? ORDER BY t.rowid",
                (run_id,),
            ).fetchall()
        except sqlite3.Error as exc:
            raise StorageError(f"Could not read the Hash-Helper database: {exc}") from exc
        return [
            RunDetailRow(*row[:8], StoredResult(*row[8:]) if row[8] is not None else None) for row in found
        ]

    def _overview(self, attempt_filter: str, result_filter: str, params: tuple) -> dict[int, FileHistory]:
        try:
            attempts = self._conn.execute(
                "SELECT t.file_id, t.run_id, r.started_at, e.state, e.reason, "
                "res.id, res.run_id, res.file_id, res.baseline_id, res.outcome, res.current_sha256, "
                "res.current_size, res.reason, res.detail, res.checked_at "
                "FROM verification_run_targets t "
                "JOIN verification_runs r ON r.id = t.run_id "
                "LEFT JOIN verification_results res ON res.run_id = t.run_id AND res.file_id = t.file_id "
                "LEFT JOIN verification_run_ends e ON e.run_id = t.run_id "
                "WHERE t.run_id = (SELECT MAX(run_id) FROM verification_run_targets WHERE file_id = t.file_id)"
                + attempt_filter,
                params,
            ).fetchall()
            latest = self._conn.execute(
                f"SELECT {_RESULT_COLUMNS} FROM verification_results "
                f"WHERE id IN (SELECT MAX(id) FROM verification_results WHERE 1 = 1{result_filter} GROUP BY file_id)",
                params,
            ).fetchall()
            definitive = self._conn.execute(
                f"SELECT {_RESULT_COLUMNS} FROM verification_results WHERE id IN "
                f"(SELECT MAX(id) FROM verification_results WHERE outcome <> 'INCOMPLETE'{result_filter} GROUP BY file_id)",
                params,
            ).fetchall()
        except sqlite3.Error as exc:
            raise StorageError(f"Could not read the Hash-Helper database: {exc}") from exc
        # A file's latest attempt, latest result and latest definitive result are very often the SAME stored row.
        # StoredResult is immutable, so each distinct row is built once and shared (identical values; far fewer
        # objects to create and keep when a library has been verified many times).
        built: dict[int, StoredResult] = {}

        def stored(row) -> StoredResult:
            result = built.get(row[0])
            if result is None:
                result = built[row[0]] = StoredResult(*row)
            return result

        latest_by_file = {row[2]: stored(row) for row in latest}
        definitive_by_file = {row[2]: stored(row) for row in definitive}
        overview: dict[int, FileHistory] = {}
        for file_id, run_id, started_at, end_state, end_reason, *result in attempts:
            if result[0] is not None:  # the attempt has a result: its outcome IS the attempt's state
                attempt = stored(result)
                state, at, reason = attempt.outcome, attempt.checked_at, attempt.reason
            else:
                state = {END_CANCELLED: ATTEMPT_CANCELLED, END_ABORTED: ATTEMPT_ABORTED}.get(
                    end_state, ATTEMPT_NO_COMPLETION
                )
                at, reason = started_at, end_reason
            overview[file_id] = FileHistory(
                file_id, run_id, state, at, reason, latest_by_file.get(file_id), definitive_by_file.get(file_id)
            )
        return overview


_SELECT_WITH_BASELINE_ID = (
    "SELECT f.id, f.path, f.file_name, f.size_bytes, f.registered_at, b.sha256, b.created_at, b.size_bytes, b.id "
    "FROM registered_files f LEFT JOIN baselines b "
    "ON b.id = (SELECT MAX(id) FROM baselines WHERE file_id = f.id)"
)

_SELECT = (
    "SELECT f.id, f.path, f.file_name, f.size_bytes, f.registered_at, b.sha256, b.created_at, b.size_bytes "
    "FROM registered_files f LEFT JOIN baselines b "
    "ON b.id = (SELECT MAX(id) FROM baselines WHERE file_id = f.id)"
)


# The same rows as _SELECT, for listing EVERY registration. _SELECT looks the newest baseline up once per file, and
# the partial unique index on baselines(file_id) cannot serve that lookup, so SQLite scans the whole baselines
# table for each file: the time grows with the square of the library (20,000 files took 11 s, this takes 0.09 s).
# Grouping once and joining gives identical rows. Single-file lookups keep using _SELECT, which is the cheaper
# shape for one file.
_SELECT_ALL = (
    "SELECT f.id, f.path, f.file_name, f.size_bytes, f.registered_at, b.sha256, b.created_at, b.size_bytes "
    "FROM registered_files f "
    "LEFT JOIN (SELECT file_id, MAX(id) AS baseline_id FROM baselines GROUP BY file_id) m ON m.file_id = f.id "
    "LEFT JOIN baselines b ON b.id = m.baseline_id"
)


def _to_record(row: tuple) -> RegisteredFile:
    return RegisteredFile(*row)

