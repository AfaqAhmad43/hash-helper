"""Database backups: a plain SQLite copy plus a sidecar manifest; creation, validation and discovery. No Qt.

* A backup is the database copied with SQLite's backup API (stepwise, cancellable) into a uniquely named file, validated, and
  only then published: the backup file is renamed into place, and the manifest is published LAST. A backup file without a
  valid completed manifest is never recognised as a backup.
* Nothing existing is ever overwritten: partial files are created exclusively and the final names are published with a rename
  that fails if the target exists. Only files this operation created are ever removed, and only when it fails or is cancelled.
* Validation is against the backup's OWN schema version (an older backup is checked against the older structure and its
  protections), read-only, and never changes the backup or its manifest. It shows a backup is intact and internally
  consistent. It is NOT proof of authenticity: a digest and a manifest do not stop someone who can write to the folder.
* A manifest is untrusted data: strictly parsed, naming only a plain file name, and never followed anywhere.
* Discovery and validation only read. Only files that follow this module's naming are ever listed.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import sqlite3
import stat
import threading
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable

from . import __version__, storage

_connect = sqlite3.connect  # kept at import time, so a test that wraps sqlite3.connect for the database under test does not reach backups

FORMAT_ID = "hash-helper-backup"
MANIFEST_VERSION = 1
MAX_MANIFEST_BYTES = 64 * 1024  # a manifest is a few hundred bytes; anything bigger is not one of ours
SAFETY_FOLDER_NAME = "pre-migration-backups"  # beside the database; never the configured destination
PRE_RESTORE_FOLDER_NAME = "pre-restore-backups"  # likewise: the mandatory copy made before a restore replaces the database
STEP_PAGES = 256  # pages copied per backup step: a cancellation is noticed between steps

KIND_MANUAL = "manual"
KIND_PRE_MIGRATION = "pre-migration"
KIND_PRE_RESTORE = "pre-restore"
KIND_AUTOMATIC = "automatic"  # made by the application at start-up when due (a normal, fully validated backup)
KINDS = (KIND_MANUAL, KIND_AUTOMATIC, KIND_PRE_MIGRATION, KIND_PRE_RESTORE)
DESTINATION_KINDS = (KIND_MANUAL, KIND_AUTOMATIC)  # the kinds that live in the configured destination folder
_KIND_TOKEN = {
    KIND_MANUAL: "manual", KIND_AUTOMATIC: "automatic", KIND_PRE_MIGRATION: "premigration", KIND_PRE_RESTORE: "prerestore"}
_TOKEN_KIND = {token: kind for kind, token in _KIND_TOKEN.items()}

STATE_CREATED = "created"
STATE_CANCELLED = "cancelled"
STATE_FAILED = "failed"

COUNTED_TABLES = (
    "registered_files", "baselines", "verification_runs", "verification_run_targets", "verification_results",
    "verification_run_ends", "activity_log",
)

_NAME_TIME = r"\d{8}T\d{6}Z"
BACKUP_NAME = re.compile(rf"^HashHelper-backup-(manual|automatic|premigration|prerestore)-{_NAME_TIME}-[0-9a-f]{{8}}\.sqlite$")
_SHA256 = re.compile(r"^[0-9a-f]{64}$")
_SUFFIX_MANIFEST = ".manifest.json"
_SUFFIX_PARTIAL = ".partial"
_REPARSE_POINT = 0x400  # Windows FILE_ATTRIBUTE_REPARSE_POINT (junctions, symlinks and the like)


class BackupCancelled(Exception):
    """The cancellation signal was set. Nothing was published."""


class BackupFailed(Exception):
    """A backup, validation or manifest problem, with the sentence to show (never text taken from a manifest)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class ManifestError(BackupFailed):
    """The manifest is malformed, unsupported or inconsistent: it is not recognised."""


@dataclass(frozen=True)
class Manifest:
    file: str
    size: int
    sha256: str
    created_at: str
    app_version: str
    schema_version: int
    kind: str
    counts: dict
    source_changed: bool

    def to_json_bytes(self) -> bytes:
        document = {
            "format": FORMAT_ID, "manifest_version": MANIFEST_VERSION, "file": self.file, "size": self.size,
            "sha256": self.sha256, "created_at": self.created_at, "app_version": self.app_version,
            "schema_version": self.schema_version, "kind": self.kind, "counts": self.counts,
            "source_changed": self.source_changed,
        }
        return (json.dumps(document, indent=2) + "\n").encode("utf-8")


@dataclass(frozen=True)
class BackupResult:
    """The outcome of ``create_backup`` (expected failures are results, never exceptions)."""

    state: str  # STATE_CREATED / STATE_CANCELLED / STATE_FAILED
    path: str | None = None
    manifest_path: str | None = None
    size: int = 0
    sha256: str | None = None
    schema_version: int | None = None
    created_at: str | None = None
    reason: str | None = None


@dataclass(frozen=True)
class ValidationResult:
    valid: bool
    reason: str | None = None  # the first problem found
    schema_version: int | None = None
    compatibility: str | None = None  # COMPAT_*, set whenever the schema version could be read


COMPAT_CURRENT = "current"  # valid, and usable as it is by this version
COMPAT_OLDER = "older"  # valid for its own older schema; the normal migration would upgrade it when it is used
COMPAT_NEWER = "newer"  # made by a newer Hash-Helper: rejected
COMPAT_UNSUPPORTED = "unsupported"  # a schema this version does not recognise: rejected


def compatibility(version: int | None) -> str | None:
    if version is None:
        return None
    if version > storage.SCHEMA_VERSION:
        return COMPAT_NEWER
    if version == storage.SCHEMA_VERSION:
        return COMPAT_CURRENT
    return COMPAT_OLDER if version in storage.SUPPORTED_SCHEMA_VERSIONS else COMPAT_UNSUPPORTED


# -- files ---------------------------------------------------------------------------------------------------------------------


def is_plain_file(path: Path) -> bool:
    """A regular file that is not a symlink, junction or other reparse point (nothing here ever follows one)."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    if stat.S_ISLNK(info.st_mode) or not stat.S_ISREG(info.st_mode):
        return False
    return not (getattr(info, "st_file_attributes", 0) & _REPARSE_POINT)


def _check_cancel(cancel: threading.Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise BackupCancelled()


def file_sha256(path: Path, cancel: threading.Event | None = None) -> tuple[str, int]:
    digest, size = hashlib.sha256(), 0
    with open(path, "rb") as handle:
        while True:
            _check_cancel(cancel)
            chunk = handle.read(1024 * 1024)
            if not chunk:
                break
            digest.update(chunk)
            size += len(chunk)
    return digest.hexdigest(), size


def backup_name(created_at: str, kind: str) -> str:
    """``HashHelper-backup-<kind>-<UTC time>-<random>.sqlite`` (the random part makes a clash practically impossible)."""
    stamp = re.sub(r"\D", "", created_at)[:14]
    stamp = f"{stamp[:8]}T{stamp[8:14]}Z"
    return f"HashHelper-backup-{_KIND_TOKEN[kind]}-{stamp}-{secrets.token_hex(4)}.sqlite"


def kind_of_name(name: str) -> str | None:
    match = BACKUP_NAME.match(name)
    return _TOKEN_KIND[match.group(1)] if match else None


def manifest_name(name: str) -> str:
    return name + _SUFFIX_MANIFEST


# -- the manifest (untrusted data) -----------------------------------------------------------------------------------------------


def _no_duplicates(pairs):
    keys = [k for k, _ in pairs]
    if len(keys) != len(set(keys)):
        raise ManifestError("the manifest repeats a field")
    return dict(pairs)


def _reject_constant(name):
    raise ManifestError("the manifest contains a value that is not valid JSON")


def _is_int(value, low=0, high=2**62) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


_MANIFEST_KEYS = {
    "format", "manifest_version", "file", "size", "sha256", "created_at", "app_version", "schema_version", "kind",
    "counts", "source_changed",
}


def parse_manifest(data: bytes) -> Manifest:
    """Strictly parse a manifest. Raises ManifestError (with a fixed sentence) for anything that is not exactly a manifest
    this version understands: malformed JSON, an unsupported version, missing, unexpected, repeated or mistyped fields, a
    name that is not a plain backup file name."""
    if len(data) > MAX_MANIFEST_BYTES:
        raise ManifestError("the manifest is too large to be one of ours")
    try:
        text = data.decode("utf-8")
        document = json.loads(text, object_pairs_hook=_no_duplicates, parse_constant=_reject_constant)
    except ManifestError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise ManifestError("the manifest is not valid UTF-8 JSON") from None
    if not isinstance(document, dict):
        raise ManifestError("the manifest is not a JSON object")
    if document.get("format") != FORMAT_ID:
        raise ManifestError("the manifest is not a Hash-Helper backup manifest")
    version = document.get("manifest_version")
    if not _is_int(version, 1, 10**6):
        raise ManifestError("the manifest has no valid version")
    if version != MANIFEST_VERSION:
        raise ManifestError("the manifest version is not supported by this version of Hash-Helper")
    keys = set(document)
    if keys != _MANIFEST_KEYS:
        raise ManifestError("the manifest has missing or unexpected fields")
    name = document["file"]
    if not isinstance(name, str) or not BACKUP_NAME.match(name):
        raise ManifestError("the manifest does not name a plain backup file")
    if not _is_int(document["size"]):
        raise ManifestError("the manifest's size is not valid")
    if not isinstance(document["sha256"], str) or not _SHA256.match(document["sha256"]):
        raise ManifestError("the manifest's SHA-256 is not valid")
    created = document["created_at"]
    if not isinstance(created, str) or not created.endswith("+00:00") or storage_time(created) is None:
        raise ManifestError("the manifest's creation time is not valid")
    if not isinstance(document["app_version"], str) or not 0 < len(document["app_version"]) <= 64:
        raise ManifestError("the manifest's application version is not valid")
    if not _is_int(document["schema_version"], 1, 1000):
        raise ManifestError("the manifest's schema version is not valid")
    if document["kind"] not in KINDS:
        raise ManifestError("the manifest's kind is not recognised")
    counts = document["counts"]
    if not isinstance(counts, dict) or any(k not in COUNTED_TABLES or not _is_int(v) for k, v in counts.items()):
        raise ManifestError("the manifest's counts are not valid")
    if not isinstance(document["source_changed"], bool):
        raise ManifestError("the manifest's source flag is not valid")
    return Manifest(
        name, document["size"], document["sha256"], created, document["app_version"], document["schema_version"],
        document["kind"], dict(counts), document["source_changed"],
    )


def storage_time(iso: str):
    from datetime import datetime

    try:
        return datetime.fromisoformat(iso)
    except ValueError:
        return None


def read_manifest(path: Path) -> Manifest:
    """Read and strictly parse the manifest at ``path`` (a plain file only; never followed if it is anything else)."""
    if not is_plain_file(path):
        raise ManifestError("the manifest is not a plain file")
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_MANIFEST_BYTES + 1)
    except OSError:
        raise ManifestError("the manifest could not be read") from None
    return parse_manifest(data)


# -- inspecting a database file (read-only) -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class DatabaseFacts:
    schema_version: int
    counts: dict


def table_counts(conn: sqlite3.Connection) -> dict:
    present = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    return {t: conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in COUNTED_TABLES if t in present}


_SQLITE_MAGIC = b"SQLite format 3\x00"
_HEADER_BYTES = 100  # the size of a SQLite database file header


def check_header(path: Path) -> None:
    """Read the SQLite header straight from the file, BEFORE SQLite is allowed to open it. Raises BackupFailed.

    Bytes 18 and 19 are the file's write and read format versions: 1, 1 is rollback-journal mode (what every Hash-Helper
    database and backup uses) and 2, 2 is WAL mode. SQLite creates ``-wal`` and ``-shm`` files beside a WAL-mode database even
    when it is opened read-only, which would modify the folder the candidate is in; so a WAL-mode (or any other unexpected)
    candidate is refused here, without a connection ever being made. Nothing is written.
    """
    try:
        with open(path, "rb") as handle:
            header = handle.read(_HEADER_BYTES)
    except OSError:
        raise BackupFailed("the file could not be read") from None
    if len(header) < _HEADER_BYTES:
        raise BackupFailed("it is too short to have a SQLite database header")
    if header[:16] != _SQLITE_MAGIC:
        raise BackupFailed("it is not a SQLite database (its header is not one)")
    if header[18] == 2 and header[19] == 2:
        raise BackupFailed("it is a WAL-mode database; Hash-Helper backups are not, and opening it could create extra files")
    if header[18] != 1 or header[19] != 1:
        raise BackupFailed("its journal format is not the rollback-journal format Hash-Helper backups use")


def inspect_database(path: Path, cancel: threading.Event | None = None) -> DatabaseFacts:
    """Open ``path`` READ-ONLY and check it against its OWN schema version. Raises BackupFailed or BackupCancelled.

    Checks the schema version (supported, not newer), the objects and protections that version requires, SQLite's own
    integrity check and the foreign keys, and counts the records. Nothing is written, not even a journal. The file's header
    is checked first (``check_header``), so a WAL-mode candidate is never opened.
    """
    check_header(path)
    try:
        conn = _connect(path.resolve().as_uri() + "?mode=ro", uri=True)
    except sqlite3.Error:
        raise BackupFailed("the file could not be opened as a SQLite database") from None
    try:
        conn.execute("PRAGMA query_only = ON")
        if cancel is not None:
            conn.set_progress_handler(lambda: 1 if cancel.is_set() else 0, 1000)  # lets even one long check stop
        try:
            version = conn.execute("PRAGMA user_version").fetchone()[0]
            if version == 0:
                raise BackupFailed("it is not a Hash-Helper database (it has no schema version)")
            if version > storage.SCHEMA_VERSION:
                raise BackupFailed(
                    f"it was made by a newer version of Hash-Helper (schema version {version}; this version supports up to "
                    f"{storage.SCHEMA_VERSION})")
            if version not in storage.SUPPORTED_SCHEMA_VERSIONS:
                raise BackupFailed(f"its schema version ({version}) is not supported")
            problems = storage.schema_problems(conn, version)
            if problems:
                raise BackupFailed(f"it does not match the expected structure for schema version {version} (missing: {', '.join(problems)})")
            result = conn.execute("PRAGMA integrity_check").fetchall()
            if result != [("ok",)]:
                raise BackupFailed("SQLite's integrity check reported a problem")
            if conn.execute("PRAGMA foreign_key_check").fetchall():
                raise BackupFailed("it has records that refer to records that do not exist")
            return DatabaseFacts(version, table_counts(conn))
        except sqlite3.OperationalError as exc:
            if cancel is not None and cancel.is_set():
                raise BackupCancelled() from exc
            raise BackupFailed("the file could not be read as a Hash-Helper database") from None
        except sqlite3.DatabaseError:
            raise BackupFailed("the file is not a readable SQLite database") from None
    finally:
        conn.close()


# -- creating a backup --------------------------------------------------------------------------------------------------------------


def create_backup(
    source: sqlite3.Connection,
    folder: Path,
    kind: str,
    *,
    cancel: threading.Event | None = None,
    progress: Callable[[int, int], None] | None = None,
) -> BackupResult:
    """Copy the database on ``source`` into ``folder``, validate the copy and publish it. Never raises for an expected failure.

    Sequence: exclusive partial file; stepwise SQLite backup (cancellation and progress between steps); flush; validate the
    copy against its own schema; SHA-256; manifest written to its own partial file; last cancellation check; then publish
    (backup file first, manifest LAST). After that last check the publication is not cancellable and completes. Only files
    this call created are removed, and only on failure or cancellation. Every SQLite error from the copy is contained here:
    a bad destination can never fail the caller's connection.
    """
    created: list[Path] = []
    try:
        return _create(source, Path(folder), kind, cancel, progress, created)
    except BackupCancelled:
        _remove_own(created)
        return BackupResult(STATE_CANCELLED, reason="The backup was cancelled before it was published; no backup was kept.")
    except BackupFailed as exc:
        _remove_own(created)
        return BackupResult(STATE_FAILED, reason=exc.reason)
    except OSError as exc:
        _remove_own(created)
        return BackupResult(STATE_FAILED, reason=f"A file operation failed: {exc.strerror or exc}")
    except Exception as exc:  # noqa: BLE001 - nothing unexpected may escape into the caller's command
        _remove_own(created)
        return BackupResult(STATE_FAILED, reason=f"Unexpected error: {exc}")


def _remove_own(paths: list[Path]) -> None:
    for path in reversed(paths):
        try:
            os.remove(path)
        except OSError:
            pass
    paths.clear()


def _reserve(folder: Path, created_at: str, kind: str, created: list[Path]):
    """An exclusive partial file under a fresh unique name (never an existing file's name)."""
    for _ in range(8):
        name = backup_name(created_at, kind)
        final, manifest = folder / name, folder / manifest_name(name)
        partial = folder / (name + _SUFFIX_PARTIAL)
        manifest_partial = folder / (manifest_name(name) + _SUFFIX_PARTIAL)
        if any(os.path.lexists(p) for p in (final, manifest, partial, manifest_partial)):
            continue
        try:
            with open(partial, "xb"):
                pass
        except FileExistsError:
            continue
        created.append(partial)
        return name, final, manifest, partial, manifest_partial
    raise BackupFailed("a free file name could not be found in the destination")


def _fsync(path: Path) -> None:
    with open(path, "ab") as handle:
        handle.flush()
        os.fsync(handle.fileno())


def _create(source, folder: Path, kind: str, cancel, progress, created: list[Path]) -> BackupResult:
    if kind not in KINDS:
        raise BackupFailed("unknown backup kind")
    if not folder.is_dir():
        raise BackupFailed("the destination folder is not available")
    _check_cancel(cancel)
    pages = source.execute("PRAGMA page_count").fetchone()[0] * source.execute("PRAGMA page_size").fetchone()[0]
    try:
        if shutil.disk_usage(folder).free < pages:
            raise BackupFailed("the destination does not have enough free space for the database")
    except OSError:
        pass  # the free space cannot be read (some network locations): the write itself will report a real shortage
    source_version = source.execute("PRAGMA user_version").fetchone()[0]
    source_counts = table_counts(source)
    data_version = source.execute("PRAGMA data_version").fetchone()[0]
    created_at = storage._utc_now()
    name, final, manifest_final, partial, manifest_partial = _reserve(folder, created_at, kind, created)

    destination = _connect(partial)
    try:
        def step(status, remaining, total):
            if cancel is not None and cancel.is_set():
                raise BackupCancelled()
            if progress is not None:
                progress(total - remaining, total)

        try:
            source.backup(destination, pages=STEP_PAGES, progress=step)
        except BackupCancelled:
            raise
        except sqlite3.Error as exc:
            raise BackupFailed(f"SQLite could not write the copy ({exc})") from None
    finally:
        destination.close()
    _fsync(partial)
    _check_cancel(cancel)

    facts = inspect_database(partial, cancel)
    if facts.schema_version != source_version:
        raise BackupFailed("the copy's schema version differs from the database's")
    changed = source.execute("PRAGMA data_version").fetchone()[0] != data_version
    if not changed and facts.counts != source_counts:
        raise BackupFailed("the copy's record counts differ from the database's")
    digest, size = file_sha256(partial, cancel)
    manifest = Manifest(name, size, digest, created_at, __version__, facts.schema_version, kind, facts.counts, changed)
    with open(manifest_partial, "xb") as handle:
        created.append(manifest_partial)
        handle.write(manifest.to_json_bytes())
        handle.flush()
        os.fsync(handle.fileno())

    _check_cancel(cancel)  # the LAST cancellation check: from here publication completes
    os.rename(partial, final)  # fails if the name exists (Windows); never an overwrite
    created.remove(partial)
    created.append(final)
    try:
        os.rename(manifest_partial, manifest_final)
    except OSError as exc:
        raise BackupFailed(f"the manifest could not be published ({exc.strerror or exc})") from None
    created.clear()  # published: nothing to clean up, and a cancellation can no longer undo it
    return BackupResult(
        STATE_CREATED, str(final), str(manifest_final), size, digest, facts.schema_version, created_at,
    )


def make_safety_copy(conn: sqlite3.Connection, folder: Path) -> BackupResult:
    """The mandatory copy made before a schema upgrade: into ``folder`` (created if needed), validated against the
    database's own (older) schema. Independent of the configured destination and of every setting."""
    try:
        Path(folder).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return BackupResult(STATE_FAILED, reason=f"the safety-copy folder could not be created ({exc.strerror or exc})")
    return create_backup(conn, Path(folder), KIND_PRE_MIGRATION)


# -- validating a backup ------------------------------------------------------------------------------------------------------------


def _kinds(expected: str | tuple[str, ...]) -> tuple[str, ...]:
    return (expected,) if isinstance(expected, str) else tuple(expected)


def validate_backup(backup_path: Path, expected_kind: str | tuple[str, ...], cancel: threading.Event | None = None) -> ValidationResult:
    """Validate the backup at ``backup_path`` (its manifest sits beside it) against its own schema. Read-only; never changes
    the backup or the manifest. Raises BackupCancelled if cancelled; every other outcome is a result."""
    backup_path = Path(backup_path)
    name = backup_path.name
    version = None
    try:
        if kind_of_name(name) is None:
            raise BackupFailed("it is not named like a Hash-Helper backup")
        manifest = read_manifest(backup_path.with_name(manifest_name(name)))
        version = manifest.schema_version
        if manifest.file != name:
            raise BackupFailed("its manifest names a different file")
        if manifest.kind != kind_of_name(name) or manifest.kind not in _kinds(expected_kind):
            raise BackupFailed("its kind does not match where it is stored")
        if not is_plain_file(backup_path):
            raise BackupFailed("the backup file is missing or is not a plain file")
        digest, size = file_sha256(backup_path, cancel)
        if size != manifest.size:
            raise BackupFailed("its size differs from its manifest")
        if digest != manifest.sha256:
            raise BackupFailed("its SHA-256 differs from its manifest")
        facts = inspect_database(backup_path, cancel)
        version = facts.schema_version
        if facts.schema_version != manifest.schema_version:
            raise BackupFailed("its schema version differs from its manifest")
        if facts.counts != manifest.counts:
            raise BackupFailed("its record counts differ from its manifest")
    except BackupFailed as exc:
        return ValidationResult(False, exc.reason, version, compatibility(version))
    except OSError as exc:
        return ValidationResult(False, f"it could not be read ({exc.strerror or exc})", version, compatibility(version))
    return ValidationResult(True, None, version, compatibility(version))


# -- discovery ----------------------------------------------------------------------------------------------------------------------

STATE_BACKUP = "backup"  # a file with a strictly valid manifest in agreement with its name and folder (not yet validated)
STATE_INCOMPLETE = "incomplete"  # a backup file with no completed manifest, or an unfinished (partial) file
STATE_ORPHAN_MANIFEST = "orphan_manifest"  # a manifest whose backup file is missing
STATE_UNRECOGNISED = "unrecognised"  # a manifest that is malformed, unsupported or inconsistent

FOLDER_OK = "ok"
FOLDER_MISSING = "missing"
FOLDER_UNAVAILABLE = "unavailable"


@dataclass(frozen=True)
class BackupEntry:
    state: str
    name: str  # the file name on disk (shown as plain text)
    kind: str  # the kind this folder holds
    reason: str | None = None  # why it is not a backup (a fixed sentence)
    size: int | None = None
    created_at: str | None = None
    schema_version: int | None = None
    app_version: str | None = None

    @property
    def path_name(self) -> str:
        return self.name


@dataclass
class ScanResult:
    folder: str
    status: str = FOLDER_OK
    message: str | None = None
    entries: list[BackupEntry] = field(default_factory=list)

    @property
    def backups(self) -> list[BackupEntry]:
        return [e for e in self.entries if e.state == STATE_BACKUP]

    @property
    def others(self) -> list[BackupEntry]:
        return [e for e in self.entries if e.state != STATE_BACKUP]


_PARTIAL_BACKUP = re.compile(r"^(HashHelper-backup-(?:manual|automatic|premigration|prerestore)-" + _NAME_TIME + r"-[0-9a-f]{8}\.sqlite)\.partial$")
_MANIFEST_FILE = re.compile(r"^(HashHelper-backup-(?:manual|automatic|premigration|prerestore)-" + _NAME_TIME + r"-[0-9a-f]{8}\.sqlite)\.manifest\.json$")
_PARTIAL_MANIFEST = re.compile(
    r"^(HashHelper-backup-(?:manual|automatic|premigration|prerestore)-" + _NAME_TIME + r"-[0-9a-f]{8}\.sqlite)\.manifest\.json\.partial$"
)


def scan_folder(folder: Path, expected_kind: str | tuple[str, ...]) -> ScanResult:
    """List the backup material in ``folder`` (flat, nothing followed, nothing written). Never raises.

    Only names that follow this module's naming are considered; everything else in the folder is ignored. A recognised backup
    needs a plain file, a strictly valid manifest, and agreement between the file name, the manifest and the folder's kind.
    """
    folder = Path(folder)
    allowed = _kinds(expected_kind)

    def own(name: str) -> str:  # the kind a file's own name says (a folder can hold several kinds)
        match = re.match(r"^HashHelper-backup-([a-z]+)-", name)
        return _TOKEN_KIND.get(match.group(1), allowed[0]) if match else allowed[0]

    result = ScanResult(str(folder))
    try:
        listing = list(os.scandir(folder))
    except FileNotFoundError:
        result.status, result.message = FOLDER_MISSING, "it does not exist or cannot be reached"
        return result
    except OSError as exc:
        result.status, result.message = FOLDER_UNAVAILABLE, f"it could not be read ({exc.strerror or exc})"
        return result
    names = {entry.name for entry in listing}
    backups = sorted(n for n in names if BACKUP_NAME.match(n))
    entries: list[BackupEntry] = []
    for name in backups:
        path = folder / name
        manifest_file = manifest_name(name)
        if manifest_file not in names:
            entries.append(BackupEntry(STATE_INCOMPLETE, name, own(name), "No completed manifest: not a valid backup."))
            continue
        if not is_plain_file(path):
            entries.append(BackupEntry(STATE_UNRECOGNISED, name, own(name), "The backup file is not a plain file."))
            continue
        try:
            manifest = read_manifest(folder / manifest_file)
        except BackupFailed as exc:
            entries.append(BackupEntry(STATE_UNRECOGNISED, name, own(name), f"Unrecognised manifest: {exc.reason}."))
            continue
        if manifest.file != name:
            entries.append(BackupEntry(STATE_UNRECOGNISED, name, own(name), "Unrecognised manifest: it names a different file."))
        elif manifest.kind != kind_of_name(name) or manifest.kind not in allowed:
            entries.append(BackupEntry(
                STATE_UNRECOGNISED, name, own(name), "Unrecognised manifest: its kind does not match this folder."))
        else:
            entries.append(BackupEntry(
                STATE_BACKUP, name, own(name), None, manifest.size, manifest.created_at, manifest.schema_version,
                manifest.app_version,
            ))
    for name in sorted(names):
        match = _PARTIAL_BACKUP.match(name)
        if match:
            entries.append(BackupEntry(STATE_INCOMPLETE, name, own(name), "An unfinished backup file: not a valid backup."))
            continue
        if _PARTIAL_MANIFEST.match(name):
            entries.append(BackupEntry(STATE_INCOMPLETE, name, own(name), "An unfinished manifest: not a valid backup."))
            continue
        match = _MANIFEST_FILE.match(name)
        if match and match.group(1) not in names:
            entries.append(BackupEntry(STATE_ORPHAN_MANIFEST, name, own(name), "A manifest without its backup file."))
    recognised = sorted((e for e in entries if e.state == STATE_BACKUP), key=lambda e: (e.created_at or "", e.name), reverse=True)
    others = sorted((e for e in entries if e.state != STATE_BACKUP), key=lambda e: e.name)
    result.entries = recognised + others
    return result


def make_pre_restore_backup(
    conn: sqlite3.Connection, folder: Path, cancel: threading.Event | None = None,
) -> BackupResult:
    """The mandatory copy made before a restore replaces the database: into ``folder`` (created if needed), validated against
    the live database's own schema. Independent of the configured destination."""
    try:
        Path(folder).mkdir(parents=True, exist_ok=True)
    except OSError as exc:
        return BackupResult(STATE_FAILED, reason=f"the pre-restore folder could not be created ({exc.strerror or exc})")
    return create_backup(conn, Path(folder), KIND_PRE_RESTORE, cancel=cancel)


# Header fields SQLite itself changes when it copies a database (the backup API bumps them): the file change counter (24-27),
# the schema cookie (40-43) and the version-valid-for number (92-95). Every other byte of every page is copied unchanged.
_HEADER_COUNTERS = tuple(range(24, 28)) + tuple(range(40, 44)) + tuple(range(92, 96))


def pages_equal(first: Path, second: Path, cancel: threading.Event | None = None) -> bool:
    """Are the two database files the same page for page, ignoring only the header counters SQLite changes when it copies?

    This is what "the safety backup represents the database that is about to be replaced" means, checked on the bytes. Both
    files are only read.
    """
    try:
        if os.path.getsize(first) != os.path.getsize(second):
            return False
        with open(first, "rb") as a, open(second, "rb") as b:
            offset = 0
            while True:
                _check_cancel(cancel)
                x, y = a.read(1024 * 1024), b.read(1024 * 1024)
                if len(x) != len(y):
                    return False
                if not x:
                    return True
                if x != y:
                    x, y = bytearray(x), bytearray(y)
                    for position in _HEADER_COUNTERS:
                        if offset <= position < offset + len(x):
                            x[position - offset] = y[position - offset] = 0
                    if x != y:
                        return False
                offset += len(x)
    except OSError:
        return False


def record_summary(conn: sqlite3.Connection) -> dict:
    """The counts and the newest dates of a database, for the restore preview. Read-only; tolerates older schemas."""
    present = {name for (name,) in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    summary = {"counts": table_counts(conn), "newest_run": None, "newest_activity": None}
    if "verification_runs" in present:
        summary["newest_run"] = conn.execute("SELECT max(started_at) FROM verification_runs").fetchone()[0]
    if "activity_log" in present:
        summary["newest_activity"] = conn.execute("SELECT max(occurred_at) FROM activity_log").fetchone()[0]
    return summary


def summarize_backup(path: Path) -> dict:
    """``record_summary`` of a backup file, opened read-only after the header check (so no extra file is ever created)."""
    check_header(path)
    conn = _connect(Path(path).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        conn.execute("PRAGMA query_only = ON")
        return record_summary(conn)
    except sqlite3.Error:
        raise BackupFailed("the backup could not be read for the preview") from None
    finally:
        conn.close()


def same_volume(first: str | os.PathLike, second: str | os.PathLike) -> bool | None:
    """Are the two folders on the same drive/volume? None when that cannot be told."""
    try:
        return os.stat(first).st_dev == os.stat(second).st_dev
    except OSError:
        return None
