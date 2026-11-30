"""Local SQLite storage for registered files and their trusted baselines.

Design rules (see docs/PROJECT_FOUNDATION.md):

* A registration and its initial baseline are written in ONE transaction, so a
  failure or interruption never leaves a file record with a partial or invalid
  baseline.
* Baselines are never replaced or updated, and records are never deleted: the
  database itself rejects UPDATE/DELETE on baselines and DELETE on files.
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

from .hashing import HashResult

# Version 1 was an unreleased development schema (one baseline row per file, no
# protection index). Version 2 is the current, append-only baseline schema. A
# database with any other version is reported and never modified or migrated.
SCHEMA_VERSION = 2
_REQUIRED_OBJECTS = {
    ("table", "registered_files"),
    ("table", "baselines"),
    ("index", "baselines_one_initial_per_file"),
    ("trigger", "baselines_no_update"),
    ("trigger", "baselines_no_delete"),
    ("trigger", "registered_files_no_delete"),
}
DATA_DIR_ENV_VAR = "HASH_HELPER_DATA_DIR"
DATABASE_FILE_NAME = "hash_helper.db"

# Until verification exists (a later slice), a registered file has never been
# verified against its baseline, so its integrity status is UNVERIFIED.
STATUS_UNVERIFIED = "UNVERIFIED"

# Baselines are append-only: a row is never updated or deleted. A future,
# explicitly authorized replacement would add a NEW row (with its own origin,
# via a schema migration) and keep the old one as history; it would not need to
# mutate or delete anything, so these protections do not rule it out.
_SCHEMA = """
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


class StorageError(Exception):
    """Local storage could not be used safely. ``str(error)`` is user-readable."""


class AlreadyRegisteredError(StorageError):
    """The file is already registered; its record and baseline were left alone."""


@dataclass(frozen=True)
class RegisteredFile:
    id: int
    path: str
    file_name: str
    size_bytes: int
    registered_at: str  # UTC, ISO 8601
    baseline_sha256: str | None
    baseline_created_at: str | None

    @property
    def status(self) -> str:
        return STATUS_UNVERIFIED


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

    @classmethod
    def open(cls, database_path: str | os.PathLike[str]) -> "Store":
        """Open (creating if new) the database at ``database_path``."""
        path = Path(database_path)
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            conn = sqlite3.connect(path, isolation_level=None)  # explicit transactions
        except (OSError, sqlite3.Error) as exc:
            raise StorageError(f"Could not open the Hash-Helper database at {path}: {exc}") from exc
        store = cls(conn)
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
        self._conn.execute("PRAGMA foreign_keys = ON")
        version = self._conn.execute("PRAGMA user_version").fetchone()[0]
        if version > SCHEMA_VERSION:
            raise StorageError(
                f"The database at {path} was created by a newer version of Hash-Helper "
                f"(schema {version}); it has not been modified."
            )
        if version == 0:
            self._initialize_schema(path)
        elif version < SCHEMA_VERSION:
            raise StorageError(
                f"The database at {path} uses an older, unsupported schema (version {version}; "
                f"this version of Hash-Helper needs {SCHEMA_VERSION}). It has not been modified, "
                "and no automatic migration is available."
            )
        self._verify_schema(path)

    def _verify_schema(self, path: Path) -> None:
        """Refuse a database whose structure or protections differ from the expected schema."""
        found = {
            (kind, name)
            for kind, name in self._conn.execute("SELECT type, name FROM sqlite_master")
        }
        missing = sorted(name for kind, name in _REQUIRED_OBJECTS - found)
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
            for statement in _SCHEMA.split("\n\n"):  # one statement per blank-line-separated block
                if statement.strip():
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
            rows = self._conn.execute(_SELECT + " ORDER BY f.id").fetchall()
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
        except sqlite3.IntegrityError as exc:
            if self.get_by_path(path) is not None:
                raise AlreadyRegisteredError(
                    "This file is already registered. Its existing record was not changed."
                ) from exc
            raise StorageError(f"The registration could not be saved (nothing was recorded): {exc}") from exc
        except sqlite3.Error as exc:
            raise StorageError(f"The registration could not be saved (nothing was recorded): {exc}") from exc
        return RegisteredFile(file_id, absolute, file_name, size_bytes, now, None, None)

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
                    "VALUES (?, 'SHA-256', ?, ?, ?, 'initial_registration')",
                    (file_id, result.sha256, result.size, now),
                )
        except sqlite3.IntegrityError as exc:
            if self.get_by_path(result.path) is not None:
                raise AlreadyRegisteredError(
                    "This file is already registered. Its existing record and baseline were not changed."
                ) from exc
            raise StorageError(f"The registration could not be saved (nothing was recorded): {exc}") from exc
        except sqlite3.Error as exc:
            raise StorageError(f"The registration could not be saved (nothing was recorded): {exc}") from exc
        # Built from what was just committed, so a read failure cannot make a
        # successful registration look like a failed one.
        return RegisteredFile(file_id, absolute, file_name, result.size, now, result.sha256, now)


_SELECT = (
    "SELECT f.id, f.path, f.file_name, f.size_bytes, f.registered_at, b.sha256, b.created_at "
    "FROM registered_files f LEFT JOIN baselines b "
    "ON b.id = (SELECT MAX(id) FROM baselines WHERE file_id = f.id)"
)


def _to_record(row: tuple) -> RegisteredFile:
    return RegisteredFile(*row)

