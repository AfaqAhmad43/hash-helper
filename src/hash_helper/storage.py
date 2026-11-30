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

# Schema history:
#   1  unreleased development schema (one baseline row per file, no protection
#      index). Not supported: reported and left untouched, never migrated.
#   2  append-only baselines, the single origin value 'initial_registration'.
#      Migrated automatically to version 3 (see _migrate_2_to_3).
#   3  current: adds the baseline origin 'explicit_later_creation'.
# A database with any other version is reported and never modified.
SCHEMA_VERSION = 3

# Where a baseline came from (baselines.origin).
ORIGIN_INITIAL_REGISTRATION = "initial_registration"  # created as part of the original authorized registration
ORIGIN_EXPLICIT_LATER_CREATION = "explicit_later_creation"  # created later, via Create Baseline…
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

_SCHEMA = (
    _REGISTERED_FILES_TABLE,
    _BASELINES_TABLE.format(name="baselines"),
    *_BASELINE_PROTECTIONS,
    *_FILE_PROTECTIONS,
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


# Supported upgrades: old schema version -> the function that upgrades it by one version.
_MIGRATIONS = {2: _migrate_2_to_3}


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
            if version not in _MIGRATIONS:
                raise StorageError(
                    f"The database at {path} uses an older, unsupported schema (version {version}; "
                    f"this version of Hash-Helper needs {SCHEMA_VERSION}). It has not been modified, "
                    "and no automatic migration is available."
                )
            self._migrate(path, version)
        self._verify_schema(path)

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
                self._verify_schema(path)  # raises (and rolls back) if it is not the expected old schema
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
                # Built BEFORE the commit, so that nothing which could fail is left to run after it:
                # a failure here rolls everything back, and once COMMIT has succeeded only `return` remains.
                record = RegisteredFile(file_id, absolute, file_name, size_bytes, now, None, None, None)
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
        except sqlite3.IntegrityError as exc:
            if self.get_by_path(result.path) is not None:
                raise AlreadyRegisteredError(
                    "This file is already registered. Its existing record and baseline were not changed."
                ) from exc
            raise StorageError(f"The registration could not be saved (nothing was recorded): {exc}") from exc
        except sqlite3.Error as exc:
            raise StorageError(f"The registration could not be saved (nothing was recorded): {exc}") from exc
        return record


_SELECT = (
    "SELECT f.id, f.path, f.file_name, f.size_bytes, f.registered_at, b.sha256, b.created_at, b.size_bytes "
    "FROM registered_files f LEFT JOIN baselines b "
    "ON b.id = (SELECT MAX(id) FROM baselines WHERE file_id = f.id)"
)


def _to_record(row: tuple) -> RegisteredFile:
    return RegisteredFile(*row)

