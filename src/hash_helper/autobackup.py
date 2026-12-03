"""Automatic backups: deciding, at start-up, whether one is due. (Making it is the ordinary backup procedure; see backup.py.)

Rules (PROJECT_FOUNDATION 10.3):

* It is opt-in (off by default) and needs the backup destination the user already chose.
* It is considered once per start, never on exit, and never queued behind another operation.
* It is due when no automatic backup in the CURRENTLY configured destination is newer than the interval. The interval is
  counted from the newest automatic backup that passes full validation right now, so a backup that was moved, deleted,
  damaged or made in the future (a clock problem) never counts, and a manual backup never counts. A failed, cancelled or
  skipped attempt publishes nothing, so it cannot reset the interval.
* An unavailable destination skips the attempt: no folder picker, no fallback location, no waiting. The next start
  reconsiders.

Everything here only READS the destination and is meant to run off the UI thread (a network folder can be slow).
Nothing here deletes anything: automatic scheduling never triggers retention or any cleanup.
"""

from __future__ import annotations

import os
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path

from . import backup

ACTION_OFF = "off"
ACTION_NOT_DUE = "not_due"
ACTION_RUN = "run"
ACTION_SKIP = "skip"

# Skip reasons (fixed sentences; they are shown and recorded, never taken from a file).
SKIP_NO_DESTINATION = "no_destination"
SKIP_UNAVAILABLE = "destination_unavailable"
SKIP_UNCHECKABLE = "destination_unchecked"
SKIP_BUSY = "busy"
SKIP_RESTORE = "restore_pending"
SKIP_REASONS = {
    SKIP_NO_DESTINATION: "no backup destination has been chosen",
    SKIP_UNAVAILABLE: "the backup destination is not available",
    SKIP_UNCHECKABLE: "the backup destination could not be checked",
    SKIP_BUSY: "another operation was running",
    SKIP_RESTORE: "a restore is pending or has not been resolved",
}


@dataclass(frozen=True)
class Assessment:
    action: str
    reason: str | None = None  # a SKIP_* code when action is SKIP
    last_created_at: str | None = None  # the newest valid automatic backup in the destination (UTC ISO), if any
    due_at: str | None = None  # when the next one is due (UTC ISO), if one exists to count from

    @property
    def reason_text(self) -> str | None:
        return SKIP_REASONS.get(self.reason) if self.reason else None


def _moment(iso: str | None) -> datetime | None:
    moment = backup.storage_time(iso) if iso else None
    if moment is None:
        return None
    return moment if moment.tzinfo is not None else moment.replace(tzinfo=timezone.utc)


def due_at(last_created_at: str | None, interval_days: int) -> str | None:
    last = _moment(last_created_at)
    return None if last is None else (last + timedelta(days=interval_days)).astimezone(timezone.utc).isoformat(timespec="seconds")


def latest_valid_automatic(
    folder: str | os.PathLike[str], now: datetime, cancel: threading.Event | None = None,
) -> tuple[str, str | None]:
    """``(folder status, created_at)`` of the newest automatic backup that validates now (None if there is none).

    Candidates are tried newest first and the search stops at the first valid one. A backup dated after ``now`` is ignored.
    Read-only; raises BackupCancelled if cancelled."""
    scan = backup.scan_folder(Path(folder), backup.DESTINATION_KINDS)
    if scan.status != backup.FOLDER_OK:
        return scan.status, None
    candidates = [
        e for e in scan.backups
        if e.kind == backup.KIND_AUTOMATIC and _moment(e.created_at) is not None and _moment(e.created_at) <= now
    ]
    for entry in candidates:  # scan_folder lists the newest first
        result = backup.validate_backup(Path(folder) / entry.name, backup.KIND_AUTOMATIC, cancel)
        if result.valid:
            return scan.status, entry.created_at
    return scan.status, None


def assess(settings, now: datetime | None = None, cancel: threading.Event | None = None) -> Assessment:
    """Is an automatic backup due? Pure apart from reading the destination. Never raises for an expected problem."""
    if not settings.auto_backup_enabled:
        return Assessment(ACTION_OFF)
    destination = settings.backup_destination
    if not destination:
        return Assessment(ACTION_SKIP, SKIP_NO_DESTINATION)
    now = now or datetime.now(timezone.utc)
    try:
        status, last = latest_valid_automatic(destination, now, cancel)
    except backup.BackupCancelled:
        raise
    except Exception:  # noqa: BLE001 - a destination that cannot be read is a skip, never a crash at start-up
        return Assessment(ACTION_SKIP, SKIP_UNCHECKABLE)
    if status != backup.FOLDER_OK:
        return Assessment(ACTION_SKIP, SKIP_UNAVAILABLE)
    due = due_at(last, settings.auto_backup_interval_days)
    if last is not None and _moment(due) > now:
        return Assessment(ACTION_NOT_DUE, None, last, due)
    return Assessment(ACTION_RUN, None, last, due)


# -- what the Backup page says about it ---------------------------------------------------------------------------------------


@dataclass(frozen=True)
class Status:
    """What the Backup page shows about automatic backups (a plain value, so the wording is tested without a window)."""

    enabled: bool = False
    interval_days: int = 7
    has_destination: bool = False
    checked: bool = False  # the start-up check ran in this session
    last_created_at: str | None = None
    due_at: str | None = None
    notice: str | None = None  # the result of this session's attempt, if there was one
    notice_level: str = "info"  # info | warning | error


def summary_lines(status: Status, *, when=lambda iso: iso) -> list[str]:
    """The lines of the status card (``when`` turns a UTC timestamp into text for the screen)."""
    if not status.enabled:
        return ["Off. Turn on “Back up automatically” on the Settings page; it is off until you do."]
    unit = "day" if status.interval_days == 1 else "days"
    lines = [f"On: a backup is made at start-up when none is less than {status.interval_days} {unit} old."]
    if not status.has_destination:
        lines.append("It needs a destination: choose a folder below.")
        return lines
    if not status.checked:
        if not status.notice:  # a notice already says what this start did
            lines.append("It will be checked at the next start.")
    elif status.last_created_at:
        lines.append(f"Last valid automatic backup: {when(status.last_created_at)}.")
        if status.due_at:
            lines.append(f"Next due: {when(status.due_at)}.")
    else:
        lines.append("No valid automatic backup was found in this destination, so one is due.")
    return lines
