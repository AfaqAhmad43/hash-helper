"""Restoring the database from a backup: a pending request, applied at the next start, crash-safe at every step. No Qt.

A restore is REQUESTED in the running application (a validated backup, a preview, explicit confirmation) by writing a small
marker file, ``pending-restore.json``. It is APPLIED at the next start, before any window and before the database is opened:

  S1  re-validate the marker and the backup from scratch (nothing in the marker is trusted)
  S2  recover the live database through raw SQLite (a hot journal is rolled back), probe that no one else is using it, and
      require that no -journal, -wal or -shm file is beside it
  S3  make the MANDATORY pre-restore backup, validated against the live database's own schema; hash the live file before and
      after, and require the backup to be the same pages as that exact state (so it represents what is about to be replaced)
  S4  stage a verified byte copy of the backup beside the database (same volume, so the swap is atomic) and validate it
  S5  re-check everything just before the swap (the last point at which cancelling is possible)
  S6  ``os.replace`` (no SQLite connection is open: they were closed at the end of S3)
  S7  verify the live file is byte-identical to the backup, then record ``applied`` BEFORE the database is opened

Whether the swap happened is decided by the SHA-256 of the live file against the one recorded for the old database and the one
of the backup, never by a flag. Four outcomes (apart from "nothing pending"): APPLIED_NOW, ALREADY_APPLIED (an earlier
interrupted run had completed it), NOT_APPLIED (the live database is provably unchanged) and UNCERTAIN (the evidence does not
decide it: the database is then not opened at all). There is no automatic retry: a failed request waits for a new one.

Every Hash-Helper instance takes part in the lock protocol of ``locking`` before it opens the database (``startup``). The apply
steps run only while this instance holds the gate and presence locks exclusively.

Files this module may delete: its own marker and partial marker, and this request's own staged copy. A backup is never deleted,
and no registered file or backup is ever written.
"""

from __future__ import annotations

import json
import os
import re
import secrets
import shutil
import sqlite3
import threading
import time
from dataclasses import dataclass, replace
from datetime import datetime, timezone
from pathlib import Path
from typing import Callable

from . import backup, winfile
from .activity import (
    CATEGORY_RECOVERY,
    EV_REQUEST_CANCELLED,
    EV_RESTORE_APPLIED,
    EV_RESTORE_NOT_APPLIED,
    EV_RESTORE_REQUESTED,
    EV_RESTORE_UNCERTAIN,
    OUTCOME_CANCELLED,
    OUTCOME_COMPLETED,
    OUTCOME_FAILED,
    OUTCOME_NOT_CONFIRMED,
    OUTCOME_STARTED,
    NewActivity,
)
from .locking import StartupLocks, Wait

MARKER_NAME = "pending-restore.json"
MARKER_FORMAT = "hash-helper-pending-restore"
MARKER_VERSION = 1
MAX_MARKER_BYTES = 64 * 1024

REQUESTED, SAFETY_DONE, STAGED, APPLIED, NOT_APPLIED, UNCERTAIN = (
    "requested", "safety_done", "staged", "applied", "not_applied", "uncertain")
STATES = (REQUESTED, SAFETY_DONE, STAGED, APPLIED, NOT_APPLIED, UNCERTAIN)
APPLICABLE = (REQUESTED, SAFETY_DONE, STAGED)  # states in which an apply attempt is made

# What a start found or did, as far as the live database is concerned.
OUT_NONE = "none"  # nothing pending (or a marker that cannot be read: see code)
OUT_APPLIED_NOW = "applied_now"
OUT_ALREADY_APPLIED = "already_applied"
OUT_NOT_APPLIED = "not_applied"
OUT_UNCERTAIN = "uncertain"
OUT_DEFERRED = "deferred"  # other instances are running: the request stays pending (this is not a failure)

# Reason codes (fixed; the sentences are here, never taken from a file).
REASONS = {
    "cancelled": "the restore was cancelled before the database was replaced",
    "another_instance": "another Hash-Helper window or process is using the database",
    "sidecar_present": "a journal or write-ahead-log file is beside the database or the backup",
    "safety_backup_failed": "the mandatory backup of the current database could not be made and validated",
    "safety_backup_mismatch": "the backup of the current database did not match the database it was made from",
    "safety_backup_invalid": "the backup of the current database is missing or no longer valid",
    "live_changed": "the database was changed by something else while the restore was being prepared",
    "live_missing": "there is no database to replace",
    "live_unreadable": "the current database could not be opened",
    "live_not_delete_mode": "the current database is not in the journal mode Hash-Helper uses",
    "backup_invalid": "the backup is missing, damaged, or no longer matches what was confirmed",
    "disk_space": "there is not enough free space to prepare the restore",
    "external_writer": "another program had the database open for writing, so it could not be held still for the replacement",
    "replace_denied": "Windows would not let the database file be replaced (another program has it open)",
    "replace_unsupported": "this version of Windows or this file system cannot replace the database file safely (Windows 10 version 1709 or later on NTFS is required)",
    "replace_failed": "the database file could not be replaced",
    "unexpected_error": "an unexpected error stopped the restore before the database was replaced",
    "live_matches_neither": "the database matches neither the old database nor the backup",
    "live_unreadable_after": "the database could not be read to check whether it was replaced",
    "live_mismatch_after_swap": "after the replacement the database is not identical to the backup",
    "sidecar_after_swap": "a journal or write-ahead-log file appeared beside the database after the replacement",
    "marker_invalid": "the pending-restore file is damaged or not in a format this version understands",
}


class RestoreError(Exception):
    """A request could not be made (or withdrawn); ``reason`` is a sentence for the user."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason


class HardStop(BaseException):
    """A test-only stand-in for a crash: not an Exception, so nothing in this module catches it or cleans up."""


# -- the marker (untrusted data) ----------------------------------------------------------------------------------------------------

_HEX16 = re.compile(r"^[0-9a-f]{16}$")
_HEX64 = re.compile(r"^[0-9a-f]{64}$")


@dataclass(frozen=True)
class Marker:
    request_id: str
    requested_at: str
    state: str
    state_at: str
    backup_dir: str
    backup_file: str
    kind: str
    sha256: str
    size: int
    schema_version: int
    manifest_sha256: str
    safety_file: str | None = None
    safety_sha256: str | None = None
    old_live_sha256: str | None = None
    old_live_size: int | None = None
    outcome_code: str | None = None

    def to_json_bytes(self) -> bytes:
        document = {
            "format": MARKER_FORMAT, "marker_version": MARKER_VERSION, "request_id": self.request_id,
            "requested_at": self.requested_at, "state": self.state, "state_at": self.state_at,
            "backup_dir": self.backup_dir, "backup_file": self.backup_file, "kind": self.kind, "sha256": self.sha256,
            "size": self.size, "schema_version": self.schema_version, "manifest_sha256": self.manifest_sha256,
            "safety_file": self.safety_file, "safety_sha256": self.safety_sha256, "old_live_sha256": self.old_live_sha256,
            "old_live_size": self.old_live_size, "outcome_code": self.outcome_code,
        }
        return (json.dumps(document, indent=2) + "\n").encode("utf-8")


_MARKER_KEYS = {
    "format", "marker_version", "request_id", "requested_at", "state", "state_at", "backup_dir", "backup_file", "kind", "sha256",
    "size", "schema_version", "manifest_sha256", "safety_file", "safety_sha256", "old_live_sha256", "old_live_size",
    "outcome_code",
}


def _is_time(value) -> bool:
    return isinstance(value, str) and value.endswith("+00:00") and backup.storage_time(value) is not None


def parse_marker(data: bytes) -> Marker:
    """Strictly parse a marker. Raises backup.ManifestError (a fixed sentence) for anything that is not exactly a marker this
    version understands. Nothing in it is trusted for anything beyond naming the request."""
    if len(data) > MAX_MARKER_BYTES:
        raise backup.ManifestError("too large")
    try:
        document = json.loads(data.decode("utf-8"), object_pairs_hook=backup._no_duplicates, parse_constant=backup._reject_constant)
    except backup.ManifestError:
        raise
    except (UnicodeDecodeError, ValueError, RecursionError):
        raise backup.ManifestError("not valid UTF-8 JSON") from None
    if not isinstance(document, dict) or document.get("format") != MARKER_FORMAT:
        raise backup.ManifestError("not a pending-restore file")
    version = document.get("marker_version")
    if not backup._is_int(version, 1, 10**6) or version != MARKER_VERSION:
        raise backup.ManifestError("unsupported version")
    if set(document) != _MARKER_KEYS:
        raise backup.ManifestError("missing or unexpected fields")
    d = document
    checks = (
        isinstance(d["request_id"], str) and _HEX16.match(d["request_id"]),
        _is_time(d["requested_at"]) and _is_time(d["state_at"]),
        d["state"] in STATES,
        isinstance(d["backup_dir"], str) and 0 < len(d["backup_dir"]) <= 1024 and "\x00" not in d["backup_dir"],
        isinstance(d["backup_file"], str) and backup.BACKUP_NAME.match(d["backup_file"]),
        d["kind"] in backup.KINDS and backup.kind_of_name(d["backup_file"] if isinstance(d["backup_file"], str) else "") == d["kind"],
        isinstance(d["sha256"], str) and _HEX64.match(d["sha256"]),
        backup._is_int(d["size"]),
        backup._is_int(d["schema_version"], 1, 1000),
        isinstance(d["manifest_sha256"], str) and _HEX64.match(d["manifest_sha256"]),
        d["safety_file"] is None or (isinstance(d["safety_file"], str) and backup.kind_of_name(d["safety_file"]) == backup.KIND_PRE_RESTORE),
        d["safety_sha256"] is None or (isinstance(d["safety_sha256"], str) and _HEX64.match(d["safety_sha256"])),
        d["old_live_sha256"] is None or (isinstance(d["old_live_sha256"], str) and _HEX64.match(d["old_live_sha256"])),
        d["old_live_size"] is None or backup._is_int(d["old_live_size"]),
        d["outcome_code"] is None or d["outcome_code"] in REASONS,
    )
    if not all(checks):
        raise backup.ManifestError("a field is not valid")
    marker = Marker(**{k: d[k] for k in _MARKER_KEYS if k not in ("format", "marker_version")})
    needs_safety = marker.state in (SAFETY_DONE, STAGED, APPLIED)
    has_safety = None not in (marker.safety_file, marker.safety_sha256, marker.old_live_sha256, marker.old_live_size)
    if needs_safety and not has_safety:
        raise backup.ManifestError("the safety-backup fields are missing for this state")
    if marker.state in (NOT_APPLIED, UNCERTAIN) and marker.outcome_code is None:
        raise backup.ManifestError("no outcome for this state")
    return marker


@dataclass(frozen=True)
class MarkerRead:
    status: str  # "none" | "ok" | "invalid"
    marker: Marker | None = None
    reason: str | None = None


def marker_path(data_dir: str | os.PathLike[str]) -> Path:
    return Path(data_dir) / MARKER_NAME


def read_marker(data_dir: str | os.PathLike[str]) -> MarkerRead:
    path = marker_path(data_dir)
    if not os.path.lexists(path):
        return MarkerRead("none")
    if not backup.is_plain_file(path):
        return MarkerRead("invalid", reason="not a plain file")
    try:
        with open(path, "rb") as handle:
            data = handle.read(MAX_MARKER_BYTES + 1)
        return MarkerRead("ok", parse_marker(data))
    except backup.ManifestError as exc:
        return MarkerRead("invalid", reason=exc.reason)
    except OSError:
        return MarkerRead("invalid", reason="it could not be read")


def write_marker(data_dir: str | os.PathLike[str], marker: Marker) -> None:
    """Write the marker atomically: its own partial file (a stale one from a crash is this module's own and is replaced),
    flushed to disk, then renamed over the marker."""
    path = marker_path(data_dir)
    partial = path.with_name(path.name + ".partial")
    if os.path.lexists(partial):
        os.remove(partial)
    with open(partial, "xb") as handle:
        handle.write(marker.to_json_bytes())
        handle.flush()
        os.fsync(handle.fileno())
    os.replace(partial, path)


def remove_marker(data_dir: str | os.PathLike[str]) -> None:
    """Remove the marker (this module's own file). Used for an acknowledgement or a withdrawn request."""
    try:
        os.remove(marker_path(data_dir))
    except FileNotFoundError:
        pass


def _now() -> str:
    from . import storage

    return storage._utc_now()


def sidecars_of(path: Path) -> list[Path]:
    """The SQLite side files that must not exist beside a database before it is replaced, validated or restored from."""
    return [p for p in (path.with_name(path.name + suffix) for suffix in ("-journal", "-wal", "-shm")) if os.path.lexists(p)]


def _norm(path) -> str:
    return os.path.normcase(os.path.abspath(path))


def kind_folder_ok(data_dir: Path, folder: Path, kind: str) -> bool:
    """A backup of each kind is only acceptable from where that kind lives."""
    safety, pre_restore = _norm(data_dir / backup.SAFETY_FOLDER_NAME), _norm(data_dir / backup.PRE_RESTORE_FOLDER_NAME)
    here = _norm(folder)
    if kind == backup.KIND_PRE_MIGRATION:
        return here == safety
    if kind == backup.KIND_PRE_RESTORE:
        return here == pre_restore
    return here not in (safety, pre_restore)


# -- requesting ---------------------------------------------------------------------------------------------------------------------


def request_restore(data_dir: str | os.PathLike[str], backup_path: str | os.PathLike[str], kind: str) -> Marker:
    """Validate the backup NOW and write a pending-restore marker for it (state ``requested``). Raises RestoreError.

    A new request always gets a fresh request id (the id is the idempotency key of its Activity Log entries, so it is never
    reused). Only an absent marker, or one that did not apply (``not_applied``), can be superseded.
    """
    data = Path(data_dir)
    path = Path(backup_path)
    existing = read_marker(data)
    if existing.status == "invalid":
        raise RestoreError("A damaged pending-restore file is present. It is not replaced automatically.")
    if existing.status == "ok" and existing.marker.state != NOT_APPLIED:
        raise RestoreError("A restore request is already pending or has not been acknowledged yet.")
    if not kind_folder_ok(data, path.parent, kind):
        raise RestoreError("That backup is not in the folder its kind belongs in.")
    if sidecars_of(path):
        raise RestoreError("A journal or write-ahead-log file is beside that backup, so it is not used.")
    try:
        result = backup.validate_backup(path, kind)
    except backup.BackupCancelled:
        raise RestoreError("The check was cancelled.") from None
    if not result.valid:
        raise RestoreError(f"That backup is not valid: {result.reason}.")
    manifest_path = path.with_name(backup.manifest_name(path.name))
    try:
        manifest = backup.read_manifest(manifest_path)
        manifest_sha, _ = backup.file_sha256(manifest_path)
    except (backup.BackupFailed, OSError):
        raise RestoreError("That backup's manifest could not be read.") from None
    try:
        if shutil.disk_usage(data).free < 2 * manifest.size:
            raise RestoreError("There is not enough free space to prepare a restore.")
    except OSError:
        pass
    now = _now()
    marker = Marker(
        secrets.token_hex(8), now, REQUESTED, now, str(path.parent.resolve()), path.name, kind, manifest.sha256, manifest.size,
        manifest.schema_version, manifest_sha,
    )
    write_marker(data, marker)
    return marker


def cancel_request(data_dir: str | os.PathLike[str]) -> Marker:
    """Withdraw a request that has not started to be applied. Raises RestoreError otherwise."""
    read = read_marker(data_dir)
    if read.status != "ok" or read.marker.state != REQUESTED:
        raise RestoreError("There is no restore request that can be withdrawn.")
    remove_marker(data_dir)
    return read.marker


def acknowledge(data_dir: str | os.PathLike[str], *, confirmed_uncertain: bool = False) -> Marker | None:
    """Acknowledge a finished marker (applied or not applied), removing it. An uncertain one needs an explicit confirmation."""
    read = read_marker(data_dir)
    if read.status == "none":
        return None
    if read.status == "invalid":
        remove_marker(data_dir)
        return None
    marker = read.marker
    if marker.state in APPLICABLE:
        raise RestoreError("That restore request is still pending.")
    if marker.state == UNCERTAIN and not confirmed_uncertain:
        raise RestoreError("An uncertain restore needs an explicit confirmation.")
    remove_marker(data_dir)
    return marker


# -- applying -----------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class RestoreOutcome:
    kind: str
    code: str | None = None
    request_id: str | None = None
    backup_name: str | None = None
    safety_name: str | None = None

    @property
    def reason(self) -> str | None:
        return REASONS.get(self.code) if self.code else None

    @property
    def blocks_database(self) -> bool:
        return self.kind == OUT_UNCERTAIN


class _Stop(Exception):
    def __init__(self, outcome: RestoreOutcome) -> None:
        super().__init__(outcome.kind)
        self.outcome = outcome


Faults = Callable[[str], None]
Progress = Callable[[str, int, int], None]  # (stage, done, total)


def apply_pending(
    data_dir: str | os.PathLike[str],
    db_path: str | os.PathLike[str],
    *,
    cancel: threading.Event | None = None,
    progress: Progress | None = None,
    faults: Faults | None = None,
) -> RestoreOutcome:
    """Apply the pending restore. The caller must hold the gate and presence locks EXCLUSIVELY (see ``startup``).

    Never raises for a stop condition: every one is an outcome, recorded in the marker. ``faults(point)`` is a test seam called
    at every step boundary; a test makes it raise ``HardStop`` to simulate a crash there.
    """
    data, live = Path(data_dir), Path(db_path)
    read = read_marker(data)
    if read.status != "ok" or read.marker.state not in APPLICABLE:
        return RestoreOutcome(OUT_NONE, "marker_invalid" if read.status == "invalid" else None)
    marker = read.marker

    def fault(point: str) -> None:
        if faults is not None:
            faults(point)

    def check_cancel() -> None:
        if cancel is not None and cancel.is_set():
            raise _Stop(_finish(marker, NOT_APPLIED, "cancelled"))

    def _finish(m: Marker, state: str, code: str, kind: str | None = None) -> RestoreOutcome:
        """Record a stop (marker state not_applied or uncertain) and remove only this request's own staged files."""
        for suffix in (".staged", ".partial"):
            own = live.with_name(f"{live.name}.restore-{m.request_id}{suffix}")
            try:
                os.remove(own)
            except OSError:
                pass
        final = replace(m, state=state, state_at=_now(), outcome_code=code)
        write_marker(data, final)
        return RestoreOutcome(
            kind or (OUT_UNCERTAIN if state == UNCERTAIN else OUT_NOT_APPLIED), code, m.request_id, m.backup_file, m.safety_file)

    try:
        if marker.state == STAGED:  # the swap may have happened: decide by the hashes, before anything else
            outcome = _classify_staged(marker, live, data, cancel, fault)
            if outcome is not None:
                return outcome
        backup_path = _validate_source(marker, data, live, cancel, _finish)
        if marker.state in (REQUESTED, SAFETY_DONE):
            progress and progress("Making the safety backup", 0, 1)
            marker = _make_safety_backup(marker, data, live, cancel, fault, _finish)
        progress and progress("Preparing the restore", 0, 1)
        marker = _stage(marker, data, live, backup_path, cancel, progress, fault, _finish)
        fault("S5:before_checks")
        check_cancel()  # the last point at which cancelling is possible
        progress and progress("Replacing the database", 0, 1)
        stop = _replace_under_handles(marker, data, live, fault)
        if stop is not None:
            return _finish(marker, stop[0], stop[1])
        return RestoreOutcome(OUT_APPLIED_NOW, None, marker.request_id, marker.backup_file, marker.safety_file)
    except _Stop as stop:
        return stop.outcome
    except backup.BackupCancelled:
        return _finish(marker, NOT_APPLIED, "cancelled")
    except Exception:  # noqa: BLE001 - an unexpected error is classified by evidence, never guessed
        return _classify_failure(marker, data, live, _finish)


def _hash(path: Path, cancel=None) -> tuple[str, int]:
    return backup.file_sha256(path, cancel)


def _classify_staged(marker: Marker, live: Path, data: Path, cancel, fault) -> RestoreOutcome | None:
    """State ``staged``: the swap may or may not have happened. Returns an outcome if it is decided, else None (continue)."""
    try:
        sha, size = _hash(live, cancel)
    except backup.BackupCancelled:
        raise
    except OSError:
        return _record(marker, data, live, UNCERTAIN, "live_unreadable_after")
    if sha == marker.sha256 and size == marker.size:  # the backup's bytes are the live database: an earlier run swapped it
        if sidecars_of(live):
            return _record(marker, data, live, UNCERTAIN, "sidecar_after_swap")
        fault("S7:before_marker_already")
        for suffix in (".staged", ".partial"):
            try:
                os.remove(live.with_name(f"{live.name}.restore-{marker.request_id}{suffix}"))
            except OSError:
                pass
        write_marker(data, replace(marker, state=APPLIED, state_at=_now(), outcome_code=None))
        return RestoreOutcome(OUT_ALREADY_APPLIED, None, marker.request_id, marker.backup_file, marker.safety_file)
    if sha == marker.old_live_sha256 and size == marker.old_live_size:
        return None  # not swapped yet: continue
    return _record(marker, data, live, UNCERTAIN, "live_matches_neither")


def _record(marker: Marker, data: Path, live: Path, state: str, code: str) -> RestoreOutcome:
    write_marker(data, replace(marker, state=state, state_at=_now(), outcome_code=code))
    return RestoreOutcome(
        OUT_UNCERTAIN if state == UNCERTAIN else OUT_NOT_APPLIED, code, marker.request_id, marker.backup_file, marker.safety_file)


def _classify_failure(marker: Marker, data: Path, live: Path, finish) -> RestoreOutcome:
    """An unexpected error. Before the staged copy is recorded the swap cannot have happened; after it, decide by hashes."""
    try:
        current = read_marker(data).marker or marker
    except Exception:  # noqa: BLE001
        current = marker
    if current.state != STAGED:
        return finish(current, NOT_APPLIED, "unexpected_error")
    try:
        sha, size = _hash(live)
    except OSError:
        return finish(current, UNCERTAIN, "live_unreadable_after")
    if sha == current.sha256 and size == current.size:  # the swap had happened
        if sidecars_of(live):
            return _record(current, data, live, UNCERTAIN, "sidecar_after_swap")
        write_marker(data, replace(current, state=APPLIED, state_at=_now(), outcome_code=None))
        return RestoreOutcome(OUT_ALREADY_APPLIED, None, current.request_id, current.backup_file, current.safety_file)
    if sha == current.old_live_sha256 and size == current.old_live_size:
        return finish(current, NOT_APPLIED, "unexpected_error")
    return finish(current, UNCERTAIN, "live_matches_neither")


def _validate_source(marker: Marker, data: Path, live: Path, cancel, finish) -> Path:
    """S1: nothing in the marker is trusted. The backup, its manifest and its folder are checked again from scratch."""
    path = Path(marker.backup_dir) / marker.backup_file
    if not kind_folder_ok(data, path.parent, marker.kind) or not backup.is_plain_file(path):
        raise _Stop(finish(marker, NOT_APPLIED, "backup_invalid"))
    if sidecars_of(path):
        raise _Stop(finish(marker, NOT_APPLIED, "sidecar_present"))
    manifest_path = path.with_name(backup.manifest_name(path.name))
    try:
        manifest = backup.read_manifest(manifest_path)
        manifest_sha, _ = backup.file_sha256(manifest_path)
    except (backup.BackupFailed, OSError):
        raise _Stop(finish(marker, NOT_APPLIED, "backup_invalid")) from None
    if (manifest_sha != marker.manifest_sha256 or manifest.sha256 != marker.sha256 or manifest.size != marker.size
            or manifest.schema_version != marker.schema_version):
        raise _Stop(finish(marker, NOT_APPLIED, "backup_invalid"))
    result = backup.validate_backup(path, marker.kind, cancel)
    if not result.valid:
        raise _Stop(finish(marker, NOT_APPLIED, "backup_invalid"))
    try:
        if shutil.disk_usage(data).free < 2 * marker.size:
            raise _Stop(finish(marker, NOT_APPLIED, "disk_space"))
    except OSError:
        pass
    return path


def _make_safety_backup(marker: Marker, data: Path, live: Path, cancel, fault, finish) -> Marker:
    """S2 and S3. Everything here is read-only for the live database apart from SQLite's own recovery of a hot journal.

    The mandatory pre-restore backup must represent the database that will be replaced. So: the live file is hashed, the
    backup is made from a connection to it, the live file is hashed again (it must not have changed), the backup must be the
    same pages as the live file, and after the connection is closed the live file is hashed a third time. Any difference
    means something else wrote to the database, and the restore does not go on.
    """
    if not live.is_file():
        raise _Stop(finish(marker, NOT_APPLIED, "live_missing"))
    conn = None
    try:
        try:
            conn = backup._connect(str(live), isolation_level=None, timeout=0.2)  # busy means someone else has it: do not wait
            conn.execute("BEGIN EXCLUSIVE")  # recovers a hot journal; fails if another connection is using the database
            conn.execute("ROLLBACK")
        except sqlite3.OperationalError as exc:
            busy = "locked" in str(exc).lower() or "busy" in str(exc).lower()
            raise _Stop(finish(marker, NOT_APPLIED, "another_instance" if busy else "live_unreadable")) from None
        except sqlite3.Error:
            raise _Stop(finish(marker, NOT_APPLIED, "live_unreadable")) from None
        fault("S2:locked")
        try:
            backup.check_header(live)
        except backup.BackupFailed:
            raise _Stop(finish(marker, NOT_APPLIED, "live_not_delete_mode")) from None
        if sidecars_of(live):
            raise _Stop(finish(marker, NOT_APPLIED, "sidecar_present"))
        first_sha, first_size = _hash(live, cancel)
        fault("S3:before_backup")
        result = backup.make_pre_restore_backup(conn, data / backup.PRE_RESTORE_FOLDER_NAME, cancel)
        fault("S3:after_backup")
        if result.state == backup.STATE_CANCELLED:
            raise _Stop(finish(marker, NOT_APPLIED, "cancelled"))
        if result.state != backup.STATE_CREATED:
            raise _Stop(finish(marker, NOT_APPLIED, "safety_backup_failed"))
        safety = Path(result.path)
        if _hash(live, cancel) != (first_sha, first_size):
            raise _Stop(finish(marker, NOT_APPLIED, "live_changed"))
        if not backup.pages_equal(live, safety, cancel):
            raise _Stop(finish(marker, NOT_APPLIED, "safety_backup_mismatch"))
        fault("S3:after_checks")
    finally:
        if conn is not None:
            conn.close()  # no SQLite connection is open from here on (so nothing stands in the way of the replacement)
    if _hash(live, cancel) != (first_sha, first_size):
        raise _Stop(finish(marker, NOT_APPLIED, "live_changed"))
    fault("S3:before_marker")
    marker = replace(
        marker, state=SAFETY_DONE, state_at=_now(), safety_file=safety.name, safety_sha256=result.sha256,
        old_live_sha256=first_sha, old_live_size=first_size)
    write_marker(data, marker)
    fault("S3:after_marker")
    return marker


def _stage(marker: Marker, data: Path, live: Path, backup_path: Path, cancel, progress, fault, finish) -> Marker:
    """S4: a verified byte copy of the backup beside the live database (same volume), validated against its own schema."""
    staged = live.with_name(f"{live.name}.restore-{marker.request_id}.staged")
    partial = live.with_name(f"{live.name}.restore-{marker.request_id}.partial")
    for own in (partial, staged):  # this request's own artifacts from an interrupted attempt
        try:
            os.remove(own)
        except FileNotFoundError:
            pass
    fault("S4:before_copy")
    import hashlib

    digest, copied, cancelled = hashlib.sha256(), 0, False
    try:
        with open(backup_path, "rb") as source, open(partial, "xb") as target:
            while True:
                if cancel is not None and cancel.is_set():
                    cancelled = True  # leave the loop so the file is closed before it is removed
                    break
                chunk = source.read(1024 * 1024)
                if not chunk:
                    break
                target.write(chunk)
                digest.update(chunk)
                copied += len(chunk)
                if progress is not None:
                    progress("Copying the backup", copied, marker.size)
                fault("S4:mid_copy")
            target.flush()
            os.fsync(target.fileno())
        if cancelled:
            raise _Stop(finish(marker, NOT_APPLIED, "cancelled"))
    except OSError:
        raise _Stop(finish(marker, NOT_APPLIED, "disk_space" if shutil.disk_usage(data).free < marker.size else "backup_invalid")) from None
    if digest.hexdigest() != marker.sha256 or copied != marker.size:
        raise _Stop(finish(marker, NOT_APPLIED, "backup_invalid"))
    os.rename(partial, staged)
    fault("S4:after_stage_rename")
    if sidecars_of(staged):  # never open a candidate that has side files beside it
        raise _Stop(finish(marker, NOT_APPLIED, "sidecar_present"))
    try:
        facts = backup.inspect_database(staged, cancel)
        manifest = backup.read_manifest(backup_path.with_name(backup.manifest_name(backup_path.name)))
    except backup.BackupFailed:
        raise _Stop(finish(marker, NOT_APPLIED, "backup_invalid")) from None
    if facts.schema_version != marker.schema_version or facts.counts != manifest.counts:
        raise _Stop(finish(marker, NOT_APPLIED, "backup_invalid"))
    if sidecars_of(staged):
        raise _Stop(finish(marker, NOT_APPLIED, "sidecar_present"))
    fault("S4:after_validate")
    marker = replace(marker, state=STAGED, state_at=_now())
    write_marker(data, marker)
    fault("S4:after_marker")
    return marker


# How long the replacement waits for another program that has the live database open for writing (a writer that is only
# finishing a transaction). Tests make it small.
HANDLE_WAIT_SECONDS = 3.0
HANDLE_POLL_SECONDS = 0.005


def _acquire_deny_write(live: Path) -> int:
    """The deny-write handle on the live database. Raises SharingViolation if it stays open for writing elsewhere."""
    deadline = time.monotonic() + HANDLE_WAIT_SECONDS
    while True:
        try:
            return winfile.open_deny_write(live)
        except winfile.SharingViolation:
            if time.monotonic() >= deadline:
                raise
            time.sleep(HANDLE_POLL_SECONDS)


def _replace_under_handles(marker: Marker, data: Path, live: Path, fault) -> tuple[str, str] | None:
    """S5, S6 and S7 with two native handles held CONTINUOUSLY from the first check to the verification.

    * The deny-write handle on the live file: from the moment it is held, no other process can open the file for writing, so
      nothing can be committed to it between the final checks and the replacement (and an existing writer stops us).
    * The staged handle (read and DELETE access): the replacement is ``rename_over`` through it, in one operation. There is
      NO fallback: if Windows or the file system does not support it, nothing is replaced.

    Returns None when the restore was applied (the ``applied`` marker is written before the handles are closed), else
    ``(state, code)`` for the caller to record. Both handles are closed before the caller records anything. A simulated crash
    (``HardStop``) passes through; the operating system closes the handles with the process and the next start decides by hash.
    """
    safety = data / backup.PRE_RESTORE_FOLDER_NAME / (marker.safety_file or "")
    staged = live.with_name(f"{live.name}.restore-{marker.request_id}.staged")
    live_handle = staged_handle = None
    try:
        try:
            live_handle = _acquire_deny_write(live)
        except winfile.SharingViolation:
            return NOT_APPLIED, "external_writer"  # nothing was changed: we never got to write anything
        except OSError:
            return NOT_APPLIED, "live_unreadable"
        fault("S5:handle_held")
        # everything below is checked while nobody else can write to the live file
        try:
            valid = backup.validate_backup(safety, backup.KIND_PRE_RESTORE).valid
            safety_ok = valid and _hash(safety)[0] == marker.safety_sha256
        except OSError:
            safety_ok = False
        if not safety_ok:
            return NOT_APPLIED, "safety_backup_invalid"
        try:
            if _hash(live) != (marker.old_live_sha256, marker.old_live_size):
                return NOT_APPLIED, "live_changed"
        except OSError:
            return NOT_APPLIED, "live_unreadable"
        if not backup.pages_equal(live, safety):
            return NOT_APPLIED, "safety_backup_mismatch"
        if sidecars_of(live):
            return NOT_APPLIED, "sidecar_present"
        try:  # hashed BEFORE the staged handle (which has DELETE access) is opened: an ordinary read cannot open it after
            if _hash(staged)[0] != marker.sha256:
                return NOT_APPLIED, "backup_invalid"
            staged_handle = winfile.open_for_rename(staged)
        except OSError:
            return NOT_APPLIED, "backup_invalid"
        fault("S5:after_checks")
        fault("S6:before_replace")
        try:
            winfile.rename_over(staged_handle, live)
        except OSError as exc:
            try:
                unchanged = _hash(live) == (marker.old_live_sha256, marker.old_live_size)
            except OSError:
                unchanged = False
            if not unchanged:
                return UNCERTAIN, "live_matches_neither"
            if isinstance(exc, winfile.RenameUnsupported):
                return NOT_APPLIED, "replace_unsupported"
            if isinstance(exc, winfile.RenameRefused):
                return NOT_APPLIED, "replace_denied"
            return NOT_APPLIED, "replace_failed"
        fault("S6:after_replace")
        fault("S7:before_verify")
        try:  # a native read handle: an ordinary open of the live name fails while the staged handle is held
            if winfile.hash_path(live) != (marker.sha256, marker.size):
                return UNCERTAIN, "live_mismatch_after_swap"
        except OSError:
            return UNCERTAIN, "live_unreadable_after"
        if sidecars_of(live):
            return UNCERTAIN, "sidecar_after_swap"
        fault("S7:after_verify")
        write_marker(data, replace(marker, state=APPLIED, state_at=_now(), outcome_code=None))  # BEFORE the database is opened
        fault("S7:after_marker")
        return None
    finally:
        winfile.close(staged_handle)
        winfile.close(live_handle)


# -- the startup protocol -----------------------------------------------------------------------------------------------------------


@dataclass
class StartupResult:
    locks: StartupLocks | None
    outcome: RestoreOutcome
    exit_requested: bool = False  # the user chose to stop waiting for another instance

    @property
    def block_database(self) -> bool:
        return self.outcome.blocks_database

    def release_gate(self) -> None:
        """Called once the database has been opened (or deliberately not): the gate is no longer needed."""
        if self.locks is not None:
            self.locks.release_gate()

    def close(self) -> None:
        if self.locks is not None:
            self.locks.close()
            self.locks = None


def classify_without_applying(read: MarkerRead) -> RestoreOutcome:
    """What a marker that is not to be applied means for this start (no locks needed beyond the shared ones)."""
    if read.status == "none":
        return RestoreOutcome(OUT_NONE)
    if read.status == "invalid":
        return RestoreOutcome(OUT_NONE, "marker_invalid")
    marker = read.marker
    if marker.state == APPLIED:
        return RestoreOutcome(OUT_ALREADY_APPLIED, None, marker.request_id, marker.backup_file, marker.safety_file)
    if marker.state == NOT_APPLIED:
        return RestoreOutcome(OUT_NOT_APPLIED, marker.outcome_code, marker.request_id, marker.backup_file, marker.safety_file)
    if marker.state == UNCERTAIN:
        return RestoreOutcome(OUT_UNCERTAIN, marker.outcome_code, marker.request_id, marker.backup_file, marker.safety_file)
    return RestoreOutcome(OUT_NONE)


def startup(
    db_path: str | os.PathLike[str],
    *,
    wait: Wait | None = None,
    cancel: threading.Event | None = None,
    progress: Progress | None = None,
    faults: Faults | None = None,
) -> StartupResult:
    """The lock sequence every instance follows BEFORE it opens the database, and the restore decision.

      1. take the gate shared (waiting while an applier holds it);
      2. inspect the marker (no presence, no SQLite);
      3. nothing to apply: take presence shared, and return (the caller opens the database, then releases the gate);
      4. something to apply: release the shared gate and take it EXCLUSIVELY;
      5. take presence exclusively (impossible while any other instance is alive: then the request is DEFERRED and this
         instance starts normally), and re-read the marker;
      6. apply only while both are held; then presence is downgraded to shared with the gate still exclusive.

    Between 4's release and its acquisition another instance may slip into startup. That is harmless: the safety does not rest
    on the gate being continuous but on exclusive presence, which no live instance allows.
    """
    data = Path(db_path).parent
    locks = StartupLocks(data)
    try:
        if not locks.gate_shared(wait):
            return StartupResult(locks, RestoreOutcome(OUT_NONE), exit_requested=True)
        read = read_marker(data)
        if not (read.status == "ok" and read.marker.state in APPLICABLE):
            if not locks.presence_shared():
                raise RuntimeError("presence could not be taken shared while the gate was held shared")
            return StartupResult(locks, classify_without_applying(read))
        locks.release_gate()
        if not locks.gate_exclusive(wait):
            return StartupResult(locks, RestoreOutcome(OUT_NONE), exit_requested=True)
        if not locks.presence_exclusive():  # other instances are running: the request stays pending
            locks.release_gate()
            if not locks.gate_shared(wait):
                return StartupResult(locks, RestoreOutcome(OUT_NONE), exit_requested=True)
            if not locks.presence_shared():
                raise RuntimeError("presence could not be taken shared while the gate was held shared")
            pending = read_marker(data)  # it may have been applied by another instance meanwhile
            if pending.status == "ok" and pending.marker.state in APPLICABLE:
                marker = pending.marker
                return StartupResult(locks, RestoreOutcome(OUT_DEFERRED, None, marker.request_id, marker.backup_file))
            return StartupResult(locks, classify_without_applying(pending))
        read = read_marker(data)  # re-read under the exclusive locks: another instance may have finished it meanwhile
        if read.status == "ok" and read.marker.state in APPLICABLE:
            outcome = apply_pending(data, db_path, cancel=cancel, progress=progress, faults=faults)
        else:
            outcome = classify_without_applying(read)
        locks.downgrade_presence()  # the gate stays exclusive until the caller has opened the database
        return StartupResult(locks, outcome)
    except BaseException:
        locks.close()
        raise


def run_startup(
    db_path: str | os.PathLike[str],
    open_database: Callable[[], object],
    *,
    wait: Wait | None = None,
    cancel: threading.Event | None = None,
    progress: Progress | None = None,
    faults: Faults | None = None,
):
    """The whole startup: the lock protocol, the restore decision, and (only if the locks and the decision allow it) opening
    the database. ``open_database()`` is never called before the locks are held, never called when the user chose to stop
    waiting, and never called when the outcome is UNCERTAIN. Returns ``(StartupResult, whatever open_database returned or
    None)``. The gate is released after the open."""
    result = startup(db_path, wait=wait, cancel=cancel, progress=progress, faults=faults)
    opened = None
    try:
        if not result.exit_requested and not result.block_database:
            opened = open_database()
    finally:
        result.release_gate()
    return result, opened


# -- Activity Log entries (idempotent: the request id is each entry's detail) -----------------------------------------------------------


def request_entry(marker: Marker) -> NewActivity:
    return NewActivity(
        CATEGORY_RECOVERY, EV_RESTORE_REQUESTED, OUTCOME_STARTED,
        f"A restore from {marker.backup_file} was requested. It is applied when Hash-Helper next starts. This entry is in the "
        "current database, which a successful restore replaces, so it will not appear after the restore.",
        path=str(Path(marker.backup_dir) / marker.backup_file), detail=marker.request_id)


def cancelled_entry(marker: Marker) -> NewActivity:
    return NewActivity(
        CATEGORY_RECOVERY, EV_REQUEST_CANCELLED, OUTCOME_CANCELLED,
        f"The request to restore from {marker.backup_file} was withdrawn before it was applied.", detail=marker.request_id)


def outcome_entry(outcome: RestoreOutcome) -> NewActivity | None:
    """The entry for a restore outcome, or None when nothing is to be recorded (nothing pending, or deferred)."""
    if outcome.request_id is None or outcome.kind in (OUT_NONE, OUT_DEFERRED):
        return None
    name = outcome.backup_name or "a backup"
    if outcome.kind in (OUT_APPLIED_NOW, OUT_ALREADY_APPLIED):
        found = " It was found already applied after an interruption." if outcome.kind == OUT_ALREADY_APPLIED else ""
        safety = f" The database it replaced is kept in the pre-restore backup {outcome.safety_name}." if outcome.safety_name else ""
        return NewActivity(
            CATEGORY_RECOVERY, EV_RESTORE_APPLIED, OUTCOME_COMPLETED,
            f"The database was restored from {name}.{found}{safety}", detail=outcome.request_id)
    if outcome.kind == OUT_NOT_APPLIED:
        return NewActivity(
            CATEGORY_RECOVERY, EV_RESTORE_NOT_APPLIED, OUTCOME_FAILED,
            f"The restore from {name} was not applied, and the database is unchanged: {outcome.reason}.", detail=outcome.request_id)
    return NewActivity(
        CATEGORY_RECOVERY, EV_RESTORE_UNCERTAIN, OUTCOME_NOT_CONFIRMED,
        f"It could not be established whether the restore from {name} was applied: {outcome.reason}.", detail=outcome.request_id)
