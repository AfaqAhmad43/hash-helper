"""Retention: a previewed, explicitly confirmed, PERMANENT cleanup of old backups. No Qt.

What may be deleted (PROJECT_FOUNDATION 10.4), exactly. A backup is eligible only if ALL of these hold:

* it is a manual or automatic backup in the configured destination that passes full validation right now;
* it is strictly older than ``keep_days`` (a backup dated in the future counts as young);
* it is not among the newest ``keep_count`` valid backups (manual and automatic are ranked together by creation time, ties by
  name; the newest valid backup is therefore always kept, and every valid backup younger than ``keep_days`` is kept even if
  that is more than ``keep_count``);
* no pending, finished or uncertain restore request refers to it.

Invalid, incomplete, orphaned or unrecognised files are never deleted and never take a slot. Nothing outside the destination
(the safety folders included) is ever touched, nothing is searched recursively, and no link is ever followed.

How a deletion is made safe (Windows, ``ctypes`` only; see ``winfile.py``):

* The cleanup runs as the ONLY Hash-Helper instance: it holds the application-wide gate and presence locks exclusively (the
  same protocol the restore uses), so no other instance can start, request a restore or change the backup set while it runs.
* Every candidate's manifest AND backup are pinned (read access, others may only read) BEFORE anything is validated or ranked,
  and the pins of the protected set are held until the end, so what decides validity and rank cannot change underneath.
* The deletion list is fixed once, from that pinned snapshot. Execution never ranks again and never adds to the list, so a
  backup that appears afterwards (the folder cannot be sealed against new files) cannot change what is protected. If one is
  noticed before a deletion, the cleanup stops.
* Each deletion re-opens the two files with DELETE access, checks them against the plan (file identity, size, link count, not a
  link, real path, SHA-256 read through the handle), then deletes the MANIFEST through its handle and the backup through its
  handle. A crash between the two leaves an inert file that no scan recognises as a backup. There is no path-based fallback.
* Any error stops the run and reports exactly what was and was not deleted.

Limits: a program working below the sharing checks (an administrator tool, a driver) is not stopped; network shares and
non-NTFS volumes are untested; a deleted backup does not go to the Recycle Bin.
"""

from __future__ import annotations

import hashlib
import ntpath
import os
import threading
import time
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Callable

from . import backup, restore, winfile
from .locking import StartupLocks

MAX_CANDIDATES = 5000  # two handles are held per candidate for the whole run; more than this is refused, not attempted
PIN_ATTEMPTS = 5  # a sharing violation is retried briefly (another program may be reading the file for a moment)...
PIN_WAIT_SECONDS = 0.05  # ...then the run stops
LINGER_SECONDS = 1.0  # how long to wait for a deleted name to disappear (a scanner may hold it open: that is reported)

# Outcomes of a cleanup.
OUT_COMPLETED = "completed"
OUT_CANCELLED = "cancelled"
OUT_STOPPED = "stopped"  # an error stopped it part-way (or before the first deletion)
OUT_REFUSED = "refused"  # it did not start

# Why a valid backup is kept (shown in the preview).
KEPT_NEWEST = "newest"
KEPT_COUNT = "count"
KEPT_YOUNG = "young"
KEPT_FUTURE = "future"
KEPT_REFERENCED = "referenced"
KEPT_INVALID = "invalid"
KEPT_REASONS = {
    KEPT_NEWEST: "The newest valid backup is always kept.",
    KEPT_COUNT: "One of the newest valid backups.",
    KEPT_YOUNG: "Not older than the age limit.",
    KEPT_FUTURE: "Dated in the future, so it counts as recent.",
    KEPT_REFERENCED: "A restore request refers to it.",
    KEPT_INVALID: "Not valid, so it is never deleted and takes no slot.",
}

# Reason codes. The sentences are fixed here; nothing is ever taken from a file name or a manifest.
REASONS = {
    "no_destination": "no backup destination has been chosen",
    "destination_unavailable": "the backup destination is not available",
    "restore_pending": "a restore is pending or has not been resolved",
    "restore_uncertain": "the last restore is uncertain",
    "marker_unreadable": "the pending-restore file could not be read, so a restore cannot be ruled out",
    "no_locks": "this window cannot take the application-wide lock that a cleanup needs",
    "another_starting": "another Hash-Helper is starting",
    "another_running": "another Hash-Helper window or process is running. Close it and try again",
    "lock_failed": "the application-wide lock could not be taken safely",
    "too_many": f"there are more than {MAX_CANDIDATES:,} backup files in the destination",
    "destination_changed": "the backup folder is not the one that was checked",
    "in_use": "another program has a backup file open",
    "missing": "a backup file disappeared",
    "not_ordinary": "a backup file is not an ordinary single file (a link, or one with more than one name)",
    "changed": "a backup file is not the one that was checked",
    "candidate_added": "a new backup file appeared in the folder after the cleanup was planned",
    "delete_refused": "Windows would not delete the file (another program has it open, or it is read-only)",
    "delete_failed": "the file could not be deleted",
    "cancelled": "the cleanup was cancelled",
    "unexpected_error": "an unexpected error stopped the cleanup",
}


class Refused(Exception):
    """The cleanup cannot start (nothing was changed). ``code`` is a key of REASONS."""

    def __init__(self, code: str) -> None:
        super().__init__(code)
        self.code = code


class _Stop(Exception):
    """The run stops here (``name`` is the file concerned, if any)."""

    def __init__(self, code: str, name: str | None = None) -> None:
        super().__init__(code)
        self.code, self.name = code, name


# -- the plan ------------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class PlannedBackup:
    """A backup the plan would delete. The identity fields are filled only by the pinned (authoritative) plan."""

    name: str
    kind: str
    created_at: str
    size: int
    age_days: int
    backup_identity: tuple | None = None
    manifest_identity: tuple | None = None
    manifest_size: int = 0
    backup_sha256: str | None = None
    manifest_sha256: str | None = None


@dataclass(frozen=True)
class KeptBackup:
    name: str
    kind: str
    reason: str  # a KEPT_* code
    created_at: str | None = None
    size: int | None = None
    detail: str | None = None  # for an invalid backup: why (a fixed sentence from validation)


@dataclass
class Plan:
    destination: str
    keep_count: int
    keep_days: int
    now: datetime
    eligible: list[PlannedBackup] = field(default_factory=list)  # oldest first: the order they would be deleted in
    kept: list[KeptBackup] = field(default_factory=list)  # newest first
    watch: frozenset = frozenset()  # every backup and manifest name seen at planning (to notice anything new)
    refusal: str | None = None  # a REASONS key: the cleanup would not run
    skipped: int = 0  # backup-like names that are not ordinary files and were left alone

    @property
    def valid_count(self) -> int:
        return sum(1 for k in self.kept if k.reason != KEPT_INVALID) + len(self.eligible)

    @property
    def eligible_bytes(self) -> int:
        return sum(item.size for item in self.eligible)


@dataclass(frozen=True)
class MarkerCheck:
    refusal: str | None  # a REASONS key
    referenced: frozenset  # backup names a restore request (in any state) refers to


def inspect_marker(data_dir: str | os.PathLike[str] | None) -> MarkerCheck:
    """What the restore marker says about a cleanup. A pending, deferred, uncertain or unreadable one refuses it entirely."""
    if data_dir is None:
        return MarkerCheck(None, frozenset())
    read = restore.read_marker(data_dir)
    if read.status == "none":
        return MarkerCheck(None, frozenset())
    if read.status == "invalid":
        return MarkerCheck("marker_unreadable", frozenset())
    marker = read.marker
    referenced = frozenset({marker.backup_file})
    if marker.state in restore.APPLICABLE:
        return MarkerCheck("restore_pending", referenced)
    if marker.state == restore.UNCERTAIN:
        return MarkerCheck("restore_uncertain", referenced)
    return MarkerCheck(None, referenced)  # applied / not applied: finished, but the backup it names stays


def _moment(iso: str | None) -> datetime | None:
    moment = backup.storage_time(iso) if iso else None
    if moment is None:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def _scan_names(folder: Path) -> tuple[list[str], frozenset, int]:
    """``(candidate names, every backup/manifest name, skipped)``. A candidate is a manual or automatic backup file with a manifest
    of the matching name, both plain files. Flat; nothing is followed."""
    names = {entry.name for entry in os.scandir(folder)}
    watch = frozenset(n for n in names if backup.BACKUP_NAME.match(n) or backup._MANIFEST_FILE.match(n))
    candidates, skipped = [], 0
    for name in sorted(n for n in names if backup.BACKUP_NAME.match(n)):
        if backup.kind_of_name(name) not in backup.DESTINATION_KINDS or backup.manifest_name(name) not in names:
            continue
        if not (backup.is_plain_file(folder / name) and backup.is_plain_file(folder / backup.manifest_name(name))):
            skipped += 1
            continue
        candidates.append(name)
    return candidates, watch, skipped


@dataclass
class _Pinned:
    """The two planning pins of one candidate (read access, share read) and what they say."""

    manifest: int | None
    backup: int | None
    manifest_info: winfile.HandleInfo
    backup_info: winfile.HandleInfo

    def close(self) -> None:
        winfile.close(self.manifest)
        winfile.close(self.backup)
        self.manifest = self.backup = None


def _same_path(first: str, second: str) -> bool:
    return ntpath.normcase(first) == ntpath.normcase(second)


def _open_pin(path: Path, name: str, *, delete: bool = False, directory: bool = False) -> int:
    """Open a pin, retrying a sharing violation briefly. Raises _Stop (nothing was changed)."""
    for attempt in range(PIN_ATTEMPTS):
        try:
            return winfile.open_pin(path, delete=delete, directory=directory)
        except winfile.SharingViolation:
            if attempt + 1 < PIN_ATTEMPTS:
                time.sleep(PIN_WAIT_SECONDS)
        except FileNotFoundError:
            raise _Stop("missing", name) from None
        except OSError:
            raise _Stop("in_use", name) from None
    raise _Stop("in_use", name)


def _check_ordinary(handle: int, expected_path: str, name: str) -> winfile.HandleInfo:
    """The same identity checks for every pinned file: an ordinary single file, not a link, at exactly the expected real path."""
    try:
        info = winfile.handle_info(handle)
        real = winfile.final_path(handle)
    except OSError:
        raise _Stop("changed", name) from None
    if info.is_reparse or info.is_directory or info.links != 1:
        raise _Stop("not_ordinary", name)
    if not _same_path(real, expected_path):
        raise _Stop("changed", name)
    return info


def _pin_pair(folder: Path, real_destination: str, name: str) -> _Pinned:
    manifest_file = backup.manifest_name(name)
    manifest = _open_pin(folder / manifest_file, manifest_file)
    try:
        backup_handle = _open_pin(folder / name, name)
    except BaseException:
        winfile.close(manifest)
        raise
    try:
        manifest_info = _check_ordinary(manifest, ntpath.join(real_destination, manifest_file), manifest_file)
        backup_info = _check_ordinary(backup_handle, ntpath.join(real_destination, name), name)
    except BaseException:
        winfile.close(manifest)
        winfile.close(backup_handle)
        raise
    return _Pinned(manifest, backup_handle, manifest_info, backup_info)


Progress = Callable[[str, int, int], None]
Hook = Callable[[str], None]


def _build(
    folder: Path, keep_count: int, keep_days: int, now: datetime, referenced: frozenset, *, pinned: dict | None,
    real_destination: str | None, cancel: threading.Event | None, progress: Progress | None,
) -> Plan:
    """The plan. ``pinned`` is None for the advisory preview (nothing is pinned, nothing is recorded for execution); otherwise
    every candidate is pinned, manifest and backup, BEFORE it is validated, and the pins are left in ``pinned`` for the caller."""
    plan = Plan(str(folder), keep_count, keep_days, now)
    try:
        candidates, plan.watch, plan.skipped = _scan_names(folder)
    except FileNotFoundError:
        raise Refused("destination_unavailable") from None
    except OSError:
        raise Refused("destination_unavailable") from None
    if len(candidates) > MAX_CANDIDATES:
        raise Refused("too_many")
    total = len(candidates)
    report = progress or (lambda *_: None)
    if pinned is not None:
        for index, name in enumerate(candidates):
            if cancel is not None and cancel.is_set():
                raise backup.BackupCancelled()
            report("Pinning backup files", index, total)
            pinned[name] = _pin_pair(folder, real_destination, name)
    valid: list[tuple[datetime, str, backup.Manifest]] = []
    invalid: list[KeptBackup] = []
    for index, name in enumerate(candidates):
        report("Checking backups", index, total)
        kind = backup.kind_of_name(name)
        result = backup.validate_backup(folder / name, kind, cancel)
        manifest = None
        if result.valid:
            try:
                manifest = backup.read_manifest(folder / backup.manifest_name(name))
            except (backup.BackupFailed, OSError):
                manifest = None
        created = _moment(manifest.created_at) if manifest is not None else None
        if not result.valid or manifest is None or created is None:
            invalid.append(KeptBackup(name, kind, KEPT_INVALID, detail=result.reason or "its manifest could not be read"))
            continue
        valid.append((created, name, manifest))
    valid.sort(key=lambda item: (item[0], item[1]), reverse=True)  # newest first, ties by name
    limit = timedelta(days=keep_days)
    for rank, (created, name, manifest) in enumerate(valid):
        kind = backup.kind_of_name(name)
        reason = None
        if rank == 0:
            reason = KEPT_NEWEST
        elif rank < keep_count:
            reason = KEPT_COUNT
        elif name in referenced:
            reason = KEPT_REFERENCED
        elif created > now:
            reason = KEPT_FUTURE
        elif now - created <= limit:
            reason = KEPT_YOUNG
        if reason is not None:
            plan.kept.append(KeptBackup(name, kind, reason, manifest.created_at, manifest.size))
            continue
        plan.eligible.append(PlannedBackup(name, kind, manifest.created_at, manifest.size, (now - created).days))
    plan.eligible.sort(key=lambda item: (_moment(item.created_at), item.name))  # oldest first
    plan.kept.extend(sorted(invalid, key=lambda item: item.name))  # the valid ones are already newest first
    if pinned is not None:
        plan.eligible = [_with_identity(item, pinned[item.name], folder, cancel, report, index, len(plan.eligible))
                         for index, item in enumerate(plan.eligible)]
    return plan


def _with_identity(item: PlannedBackup, pins: _Pinned, folder: Path, cancel, report, index: int, total: int) -> PlannedBackup:
    """Record, through the pins, what execution must find again: identities, sizes and both SHA-256 values."""
    report("Recording what will be deleted", index, total)
    try:
        manifest_bytes = winfile.read_handle(pins.manifest, backup.MAX_MANIFEST_BYTES)
        backup_sha, backup_size = winfile.hash_handle(pins.backup, cancel)
        manifest = backup.parse_manifest(manifest_bytes)
    except backup.BackupFailed:
        raise _Stop("changed", item.name) from None
    except OSError:
        raise _Stop("in_use", item.name) from None
    manifest_sha = hashlib.sha256(manifest_bytes).hexdigest()
    if backup_sha != manifest.sha256 or backup_size != manifest.size or manifest.file != item.name:
        raise _Stop("changed", item.name)
    return PlannedBackup(
        item.name, item.kind, item.created_at, item.size, item.age_days, pins.backup_info.identity, pins.manifest_info.identity,
        len(manifest_bytes), backup_sha, manifest_sha)


def preview(
    destination: str | os.PathLike[str] | None, keep_count: int, keep_days: int, *, data_dir: str | os.PathLike[str] | None = None,
    now: datetime | None = None, cancel: threading.Event | None = None, progress: Progress | None = None,
) -> Plan:
    """The advisory plan: read-only, no locks, nothing pinned. It shows what a cleanup would delete right now. The cleanup
    itself plans again, from scratch, under the locks and the pins, and only that plan is ever acted on."""
    now = now or datetime.now(timezone.utc)
    plan = Plan(str(destination or ""), keep_count, keep_days, now)
    if not destination:
        plan.refusal = "no_destination"
        return plan
    check = inspect_marker(data_dir)
    try:
        built = _build(Path(destination), keep_count, keep_days, now, check.referenced, pinned=None, real_destination=None,
                       cancel=cancel, progress=progress)
    except Refused as exc:
        plan.refusal = exc.code
        return plan
    built.refusal = check.refusal
    return built


# -- the locks -----------------------------------------------------------------------------------------------------------------------


@contextmanager
def sole_instance(locks: StartupLocks | None):
    """Be the only Hash-Helper instance for the duration: the gate and presence locks, both exclusive (the restore's protocol).

    Raises Refused (nothing was changed, and this instance's own shared presence is back) when another instance is starting or
    running. Whatever happens inside, presence goes back to shared BEFORE the gate is released."""
    if locks is None or locks.holds() != {"gate": None, "presence": "shared"}:
        raise Refused("no_locks")
    try:
        got_gate = locks.gate_exclusive()
    except OSError:
        raise Refused("lock_failed") from None
    if not got_gate:
        raise Refused("another_starting")
    try:
        got = False
        try:
            locks.release_presence()
            got = locks.presence_exclusive()
        except OSError:
            raise Refused("lock_failed") from None
        finally:
            # Not the only instance (or anything went wrong): put this instance's own shared presence back FIRST, while the
            # gate is still held, so nobody can have slipped in between.
            if not got and locks.holds()["presence"] is None and not locks.presence_shared():
                raise RuntimeError("this instance's presence lock could not be re-taken")
        if not got:
            raise Refused("another_running")
        try:
            yield
        finally:
            locks.downgrade_presence()  # presence back to shared, still under the gate
    finally:
        locks.release_gate()


# -- the cleanup ---------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class DeletedBackup:
    name: str
    kind: str
    created_at: str
    size: int
    method: str  # "posix" or "classic": the kind of deletion Windows accepted
    lingering: bool = False  # another program still holds a name open; it disappears when that program lets go


@dataclass
class CleanupResult:
    outcome: str
    code: str | None = None  # a REASONS key when the outcome is stopped, refused or cancelled
    name: str | None = None  # the file concerned
    planned: int = 0  # how many the confirmed list held after re-checking
    deleted: list[DeletedBackup] = field(default_factory=list)
    not_deleted: list[str] = field(default_factory=list)  # confirmed names still in place
    orphan: str | None = None  # a backup whose manifest was deleted but which could not be deleted itself
    dropped: int = 0  # confirmed in the preview but no longer eligible (so left alone)

    @property
    def reason_text(self) -> str:
        return REASONS.get(self.code or "", "") if self.code else ""

    @property
    def freed_bytes(self) -> int:
        return sum(item.size for item in self.deleted)


def _delete_one(
    folder: Path, real_destination: str, item: PlannedBackup, pins: _Pinned | None, hook: Hook | None, result: CleanupResult,
) -> DeletedBackup:
    name, manifest_file = item.name, backup.manifest_name(item.name)
    if pins is not None:
        pins.close()  # a read pin would block our own DELETE open; the delete pins below re-verify everything
    if hook:
        hook(f"planning_pins_closed:{name}")
    manifest_handle = backup_handle = None
    try:
        manifest_handle = _open_pin(folder / manifest_file, manifest_file, delete=True)
        backup_handle = _open_pin(folder / name, name, delete=True)
        manifest_info = _check_ordinary(manifest_handle, ntpath.join(real_destination, manifest_file), manifest_file)
        backup_info = _check_ordinary(backup_handle, ntpath.join(real_destination, name), name)
        if manifest_info.identity != item.manifest_identity or backup_info.identity != item.backup_identity:
            raise _Stop("changed", name)
        if backup_info.size != item.size or manifest_info.size != item.manifest_size:
            raise _Stop("changed", name)
        try:
            data = winfile.read_handle(manifest_handle, backup.MAX_MANIFEST_BYTES)
            if hashlib.sha256(data).hexdigest() != item.manifest_sha256:
                raise _Stop("changed", name)
            manifest = backup.parse_manifest(data)
            sha, size = winfile.hash_handle(backup_handle)
        except backup.BackupFailed:
            raise _Stop("changed", name) from None
        except OSError:
            raise _Stop("in_use", name) from None
        if sha != item.backup_sha256 or size != item.size or manifest.sha256 != sha or manifest.file != name:
            raise _Stop("changed", name)
        if hook:
            hook(f"verified:{name}")
        # Manifest first: with it gone the backup is no longer a backup, whatever happens next.
        try:
            method = winfile.delete_by_handle(manifest_handle)
        except winfile.DeleteRefused:
            raise _Stop("delete_refused", name) from None
        except OSError:
            raise _Stop("delete_failed", name) from None
        winfile.close(manifest_handle)
        manifest_handle = None
        result.orphan = name  # until the backup is gone too
        if hook:
            hook(f"manifest_deleted:{name}")
        try:
            method = winfile.delete_by_handle(backup_handle)
        except winfile.DeleteRefused:
            raise _Stop("delete_refused", name) from None
        except OSError:
            raise _Stop("delete_failed", name) from None
        winfile.close(backup_handle)
        backup_handle = None
        result.orphan = None
    finally:
        winfile.close(manifest_handle)
        winfile.close(backup_handle)
    deadline = time.monotonic() + LINGER_SECONDS
    while time.monotonic() < deadline and (os.path.lexists(folder / name) or os.path.lexists(folder / manifest_file)):
        time.sleep(0.02)
    lingering = os.path.lexists(folder / name) or os.path.lexists(folder / manifest_file)
    return DeletedBackup(name, item.kind, item.created_at, item.size, method, lingering)


def run_cleanup(
    destination: str | os.PathLike[str] | None, keep_count: int, keep_days: int, confirmed: list[str] | tuple[str, ...], *,
    data_dir: str | os.PathLike[str] | None, locks: StartupLocks | None, now: datetime | None = None,
    cancel: threading.Event | None = None, progress: Progress | None = None,
    on_deleted: Callable[[DeletedBackup], None] | None = None, hook: Hook | None = None,
) -> CleanupResult:
    """Delete the backups the user confirmed in the preview that are STILL eligible, permanently. Never raises for an expected
    problem: the result says what happened. ``cancel`` is honoured between backups (and while planning, before any deletion).
    ``on_deleted`` is called after each completed deletion, ``hook`` at named points (tests only)."""
    result = CleanupResult(OUT_COMPLETED)
    pinned: dict[str, _Pinned] = {}
    directory = None
    try:
        if not destination:
            raise Refused("no_destination")
        check = inspect_marker(data_dir)
        if check.refusal:
            raise Refused(check.refusal)
        with sole_instance(locks):
            check = inspect_marker(data_dir)  # again, now that no other instance can change it
            if check.refusal:
                raise Refused(check.refusal)
            folder = Path(destination)
            try:
                directory = _open_pin(folder, str(folder), directory=True)
                info = winfile.handle_info(directory)
                real_destination = winfile.final_path(directory)
            except (_Stop, OSError):
                raise Refused("destination_unavailable") from None
            if not info.is_directory:
                raise Refused("destination_unavailable")
            now = now or datetime.now(timezone.utc)
            plan = _build(folder, keep_count, keep_days, now, check.referenced, pinned=pinned, real_destination=real_destination,
                          cancel=cancel, progress=progress)
            wanted = set(confirmed)
            result.dropped = len(wanted - {item.name for item in plan.eligible})
            todo = [item for item in plan.eligible if item.name in wanted]  # the fixed deletion list: oldest first
            result.planned = len(todo)
            result.not_deleted = [item.name for item in todo]
            if hook:
                hook("planned")
            for index, item in enumerate(todo):
                if cancel is not None and cancel.is_set():
                    result.outcome, result.code = OUT_CANCELLED, "cancelled"
                    return result
                try:
                    now_names = frozenset(
                        n for n in (e.name for e in os.scandir(folder))
                        if backup.BACKUP_NAME.match(n) or backup._MANIFEST_FILE.match(n))
                except OSError:
                    raise _Stop("destination_changed") from None
                if now_names - plan.watch:
                    raise _Stop("candidate_added", sorted(now_names - plan.watch)[0])
                if hook:
                    hook(f"before:{item.name}")
                if progress:
                    progress("Deleting backups", index, len(todo))
                deleted = _delete_one(folder, real_destination, item, pinned.pop(item.name, None), hook, result)
                result.deleted.append(deleted)
                result.not_deleted.remove(item.name)
                if on_deleted:
                    on_deleted(deleted)
            if progress:
                progress("Deleting backups", len(todo), len(todo))
            return result
    except Refused as exc:
        result.outcome, result.code = OUT_REFUSED, exc.code
    except _Stop as exc:
        result.outcome, result.code, result.name = OUT_STOPPED, exc.code, exc.name
    except backup.BackupCancelled:
        result.outcome, result.code = OUT_CANCELLED, "cancelled"
    except Exception:  # noqa: BLE001 - never let an unexpected error escape with handles or locks held
        result.outcome, result.code = OUT_STOPPED, "unexpected_error"
    finally:
        for pins in pinned.values():
            pins.close()
        winfile.close(directory)
    return result


# -- the words -----------------------------------------------------------------------------------------------------------------------


def refusal_text(code: str | None) -> str:
    return REASONS.get(code or "", "the cleanup cannot run")


def result_lines(result: CleanupResult) -> list[str]:
    """What a finished cleanup says, exactly (fixed sentences and counts; names are shown by the caller as plain text)."""
    count = len(result.deleted)
    noun = "backup" if count == 1 else "backups"
    if result.outcome == OUT_REFUSED:
        return [f"The cleanup did not run: {refusal_text(result.code)}.", "Nothing was deleted."]
    lines = []
    if result.outcome == OUT_COMPLETED:
        lines.append(f"Deleted {count} {noun}, permanently ({_size(result.freed_bytes)}).")
    elif result.outcome == OUT_CANCELLED:
        lines.append(f"Cancelled after deleting {count} {noun} ({_size(result.freed_bytes)}). The rest were not touched.")
    else:
        lines.append(f"The cleanup stopped: {refusal_text(result.code)}.")
        lines.append(f"{count} {noun} {'was' if count == 1 else 'were'} deleted before it stopped ({_size(result.freed_bytes)}).")
    if result.orphan:
        lines.append(
            "One backup could only be partly deleted: its manifest is gone but the backup file remains. It is no longer "
            "recognised as a backup, nothing uses it, and it is not deleted by a cleanup. You can delete that file yourself.")
    elif result.not_deleted:
        left = len(result.not_deleted)
        lines.append(f"{left} confirmed {'backup was' if left == 1 else 'backups were'} not deleted and {'is' if left == 1 else 'are'} still in place.")
    if result.dropped:
        lines.append(f"{result.dropped} confirmed {'backup' if result.dropped == 1 else 'backups'} no longer qualified when the cleanup ran, so they were kept.")
    if any(item.lingering for item in result.deleted):
        lines.append("Another program still has a deleted file open, so its name may stay visible until that program lets go.")
    return lines


def _size(count: int) -> str:
    if count < 1024:
        return f"{count:,} B"
    value = float(count)
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        value /= 1024
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}"
    raise AssertionError("unreachable")
