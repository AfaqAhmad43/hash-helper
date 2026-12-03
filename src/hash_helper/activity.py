"""The Activity Log's vocabulary: what an entry is, and the events and outcomes that exist.

The log is a persistent, chronological record of significant operations and how they ended. It is separate from the
verification history (which keeps every per-file result and is never copied here) and from notifications (transient).

An entry is recorded one of two ways:

* **Atomically with its fact** (registration, baseline, a verification run's start and end): ``Store`` inserts the entry in the
  SAME transaction as the fact, so an entry exists exactly when the fact does.
* **Best effort** (``RecordActivity``): for events with no committed fact behind them (a failed or unconfirmed save, a read
  error, a batch summary). A failure to write such an entry never changes or blocks the operation it describes.

Nothing is recorded for discovery, and no recovery entries are written at startup.
"""

from __future__ import annotations

from dataclasses import dataclass

# Categories (schema CHECK).
CATEGORY_REGISTRATION = "registration"
CATEGORY_BASELINE = "baseline"
CATEGORY_VERIFICATION = "verification"
CATEGORY_ERROR = "error"
CATEGORY_BACKUP = "backup"
CATEGORY_RECOVERY = "recovery"  # restore requests and outcomes
CATEGORY_RETENTION = "retention"  # confirmed cleanups of old backups
CATEGORIES = (
    CATEGORY_REGISTRATION, CATEGORY_BASELINE, CATEGORY_VERIFICATION, CATEGORY_ERROR, CATEGORY_BACKUP, CATEGORY_RECOVERY,
    CATEGORY_RETENTION,
)
CATEGORIES_V5 = CATEGORIES[:4]  # what schema 5 permitted (the 4 -> 5 migration still creates exactly that)

# Outcomes (schema CHECK). "completed" for a verification run means the application finished and recorded it, never that every
# file matched; per-file results stay in the verification history.
OUTCOME_RECORDED = "recorded"  # a committed fact (a registration or a baseline now exists)
OUTCOME_STARTED = "started"
OUTCOME_COMPLETED = "completed"
OUTCOME_CANCELLED = "cancelled"
OUTCOME_ABORTED = "aborted"
OUTCOME_FAILED = "failed"  # confirmed: nothing was recorded
OUTCOME_NOT_CONFIRMED = "not_confirmed"  # the database could not be asked afterwards
OUTCOMES = (
    OUTCOME_RECORDED, OUTCOME_STARTED, OUTCOME_COMPLETED, OUTCOME_CANCELLED, OUTCOME_ABORTED, OUTCOME_FAILED,
    OUTCOME_NOT_CONFIRMED,
)

# Events (a machine name, checked by tests; adding one needs no schema change).
EV_REGISTRATION_ADDED = "registration.added"  # registered, with its initial baseline
EV_REGISTRATION_ADDED_NO_BASELINE = "registration.added_without_baseline"
EV_BASELINE_CREATED = "baseline.created"  # created later for an existing registration
EV_RUN_STARTED = "verification.run_started"
EV_RUN_COMPLETED = "verification.run_completed"
EV_RUN_CANCELLED = "verification.run_cancelled"
EV_RUN_ABORTED = "verification.run_aborted"
EV_REGISTRATION_FAILED = "registration.failed"  # failed, or not confirmed
EV_BASELINE_FAILED = "baseline.failed"
EV_BATCH_FINISHED = "registration.batch_finished"
EV_FILE_UNREADABLE = "error.file_unreadable"  # the file could not be read, so nothing was registered
EV_BACKUP_CREATED = "backup.created"  # a backup was written, validated and published
EV_BACKUP_FAILED = "backup.failed"
EV_BACKUP_CANCELLED = "backup.cancelled"  # nothing was published
EV_BACKUP_VALIDATED = "backup.validated"  # a validation found the backup intact and consistent
EV_BACKUP_INVALID = "backup.invalid"  # a validation found a problem
EV_SAFETY_COPY_CREATED = "backup.safety_copy_created"  # the mandatory copy made before a schema upgrade
EV_AUTOMATIC_SKIPPED = "backup.automatic_skipped"  # an automatic backup was due but never started (nothing was made)
# Restore. Each of these has the request id as its `detail`, and the database allows at most one entry per (event, request id)
# (schema 7), so recording them is idempotent. The request event is written to the database that a successful restore then
# REPLACES: it does not survive the restore (the pre-restore backup still holds it).
EV_RESTORE_REQUESTED = "recovery.restore_requested"
EV_RESTORE_APPLIED = "recovery.restore_applied"  # applied now, or found already applied after an interruption
EV_RESTORE_NOT_APPLIED = "recovery.restore_not_applied"  # the live database is provably unchanged
EV_RESTORE_UNCERTAIN = "recovery.restore_uncertain"  # the evidence does not decide it
EV_REQUEST_CANCELLED = "recovery.request_cancelled"  # the user withdrew a pending request before it was applied
# Retention. One entry per backup a confirmed cleanup deleted (written after the deletion, best effort), and one summary when the
# cleanup ends: completed, cancelled or failed. Recording never changes what was deleted.
EV_BACKUP_DELETED = "retention.backup_deleted"
EV_CLEANUP_FINISHED = "retention.cleanup_finished"
EVENTS = (
    EV_REGISTRATION_ADDED, EV_REGISTRATION_ADDED_NO_BASELINE, EV_BASELINE_CREATED, EV_RUN_STARTED, EV_RUN_COMPLETED,
    EV_RUN_CANCELLED, EV_RUN_ABORTED, EV_REGISTRATION_FAILED, EV_BASELINE_FAILED, EV_BATCH_FINISHED, EV_FILE_UNREADABLE,
    EV_BACKUP_CREATED, EV_BACKUP_FAILED, EV_BACKUP_CANCELLED, EV_BACKUP_VALIDATED, EV_BACKUP_INVALID, EV_SAFETY_COPY_CREATED,
    EV_AUTOMATIC_SKIPPED,
    EV_RESTORE_REQUESTED, EV_RESTORE_APPLIED, EV_RESTORE_NOT_APPLIED, EV_RESTORE_UNCERTAIN, EV_REQUEST_CANCELLED,
    EV_BACKUP_DELETED, EV_CLEANUP_FINISHED,
)
# The events whose entries are written inside the transaction of the fact they describe.
ATOMIC_EVENTS = frozenset({
    EV_REGISTRATION_ADDED, EV_REGISTRATION_ADDED_NO_BASELINE, EV_BASELINE_CREATED, EV_RUN_STARTED, EV_RUN_COMPLETED,
    EV_RUN_CANCELLED, EV_RUN_ABORTED,
})

PAGE_SIZE = 200


@dataclass(frozen=True)
class NewActivity:
    """An entry to be recorded (best effort). The database assigns the id and the time."""

    category: str
    event: str
    outcome: str
    message: str
    file_id: int | None = None
    run_id: int | None = None
    path: str | None = None
    detail: str | None = None


@dataclass(frozen=True)
class ActivityEntry:
    """An entry as stored."""

    id: int
    occurred_at: str  # UTC ISO, as everywhere else
    category: str
    event: str
    outcome: str
    message: str
    file_id: int | None = None
    run_id: int | None = None
    path: str | None = None
    detail: str | None = None


def plural(count: int, one: str, many: str | None = None) -> str:
    return f"{count} {one if count == 1 else (many or one + 's')}"
