"""Commands and replies for the database thread.

Every runtime database access is one of these immutable commands. The database thread executes each by calling the
existing ``Store`` method of the same name, unchanged (same SQL, same transaction), and answers with exactly one
``Reply``. Nothing here touches SQLite, so these objects can be created, queued and read on any thread.

``READ`` commands change nothing. Everything else is a write: a write that has been submitted is never skipped or
interrupted by the database thread, because a transaction cannot be interrupted safely.
"""

from __future__ import annotations

import re
import threading
from dataclasses import dataclass
from enum import Enum
from typing import Callable

from .activity import NewActivity
from .hashing import HashResult
from .storage import (
    AlreadyRegisteredError,
    BaselineExistsError,
    FileHistory,
    NoBaselineError,
    NotRegisteredError,
    StorageError,
    StoredResult,
    VerificationRun,
)

# -- reads -----------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class ListRegistered:
    READ = True


@dataclass(frozen=True)
class LoadList:
    """Every registered file and the verification overview, read in ONE consistent snapshot (the list's refresh).

    The registered files must be readable (else the command fails); an unreadable history is reported, not fatal.
    """

    READ = True


@dataclass(frozen=True)
class GetByPath:
    path: str
    READ = True


@dataclass(frozen=True)
class Overview:
    file_ids: tuple[int, ...] | None = None
    READ = True


@dataclass(frozen=True)
class ListRuns:
    limit: int = 200
    before_id: int | None = None
    READ = True


@dataclass(frozen=True)
class ListActivity:
    """The activity log, newest first (read-only)."""

    limit: int = 200
    before_id: int | None = None
    READ = True


@dataclass(frozen=True)
class CreateBackup:
    """Back the database up into ``destination`` with SQLite's backup API (a manual backup).

    It only READS the runtime database: no transaction is opened and nothing on that connection is written. ``cancel`` is a
    thread-safe signal the backup checks between steps (set from the UI thread: it never waits behind this command in the
    queue), and ``progress(done, total)`` is called on the database thread (it must only emit a signal). Because it is a
    read, a backup still waiting in the queue is not run once shutdown has begun. The reply's value is a
    ``backup.BackupResult``; an expected failure is a result, not an error.
    """

    destination: str
    cancel: threading.Event
    progress: Callable[[int, int], None] | None = None
    kind: str = "manual"  # ``manual``, or ``automatic`` for a backup the application makes itself at start-up
    READ = True


@dataclass(frozen=True)
class GetRecordSummary:
    """The counts and newest dates of the live database, for the restore preview (read-only)."""

    READ = True


@dataclass(frozen=True)
class RecordActivityOnce:
    """Record a recovery entry at most once per (event, request id): a repeat is a no-op. The reply's value is whether it was
    inserted. Writes only the activity log."""

    entry: NewActivity
    READ = False


@dataclass(frozen=True)
class RunDetail:
    run_id: int
    READ = True


@dataclass(frozen=True)
class FindResult:
    run: VerificationRun
    READ = True


# -- writes ----------------------------------------------------------------------------------------------------------------------


@dataclass(frozen=True)
class BeginVerification:
    file_id: int
    expected_baseline_sha256: str
    READ = False


@dataclass(frozen=True)
class BeginMultiVerification:
    file_ids: tuple[int, ...]
    READ = False


@dataclass(frozen=True)
class RecordResult:
    run: VerificationRun
    outcome: str
    current_sha256: str | None = None
    current_size: int | None = None
    reason: str | None = None
    detail: str | None = None
    complete_run: bool = True
    READ = False


@dataclass(frozen=True)
class EndVerification:
    run: VerificationRun
    state: str
    reason: str | None = None
    READ = False


@dataclass(frozen=True)
class RecordActivity:
    """Record an activity entry that has no committed fact behind it (best effort; writes only the activity log)."""

    entry: NewActivity
    READ = False


@dataclass(frozen=True)
class AddRegistration:
    result: HashResult
    READ = False


@dataclass(frozen=True)
class AddRegistrationWithoutBaseline:
    path: str
    size_bytes: int
    READ = False


@dataclass(frozen=True)
class AddInitialBaseline:
    file_id: int
    result: HashResult
    READ = False


Command = (
    ListRegistered | LoadList | GetByPath | Overview | ListRuns | ListActivity | RunDetail | FindResult | CreateBackup | GetRecordSummary | RecordActivityOnce
    | BeginVerification | BeginMultiVerification | RecordResult | EndVerification | RecordActivity
    | AddRegistration | AddRegistrationWithoutBaseline | AddInitialBaseline
)


# -- answers ---------------------------------------------------------------------------------------------------------------------


class Settle(str, Enum):
    """What the database holds after a write raised (asked on the database thread, before any other command)."""

    SAVED = "saved"  # the write is in the database (an error followed the commit)
    NOT_SAVED = "not_saved"  # nothing was recorded
    DIFFERENT = "different"  # something is there, but it is not what this attempt tried to save (registrations only)
    UNKNOWN = "unknown"  # the database could not be asked: neither success nor failure is claimed


@dataclass(frozen=True)
class Settled:
    state: Settle
    value: object | None = None  # the stored row for SAVED and DIFFERENT


class ErrorKind(str, Enum):
    STORAGE = "storage"
    ALREADY_REGISTERED = "already_registered"
    BASELINE_EXISTS = "baseline_exists"
    NOT_REGISTERED = "not_registered"
    NO_BASELINE = "no_baseline"
    UNEXPECTED = "unexpected"
    UNAVAILABLE = "unavailable"  # the database thread has failed: nothing can be read or saved
    SHUTDOWN = "shutdown"  # the application is closing and no longer accepts this command


_EXCEPTIONS = {
    ErrorKind.ALREADY_REGISTERED: AlreadyRegisteredError,
    ErrorKind.BASELINE_EXISTS: BaselineExistsError,
    ErrorKind.NOT_REGISTERED: NotRegisteredError,
    ErrorKind.NO_BASELINE: NoBaselineError,
}


@dataclass(frozen=True)
class DbError:
    """A failure as plain data: no live exception or traceback crosses a thread."""

    kind: ErrorKind
    message: str

    @classmethod
    def from_exception(cls, exc: BaseException) -> "DbError":
        for kind, exception_type in _EXCEPTIONS.items():
            if type(exc) is exception_type:
                return cls(kind, str(exc))
        if isinstance(exc, StorageError):
            return cls(ErrorKind.STORAGE, str(exc))
        return cls(ErrorKind.UNEXPECTED, f"Unexpected error: {exc}")

    def to_exception(self) -> Exception:
        """The same exception class and message the store would have raised, for controller code that catches them."""
        exception_type = _EXCEPTIONS.get(self.kind)
        if exception_type is not None:
            return exception_type(self.message)
        return StorageError(self.message)


@dataclass(frozen=True)
class Recorded:
    """What ``RecordResult`` returns: the stored result and, read right after the commit, that file's history."""

    stored: StoredResult
    history: FileHistory | None  # None when it could not be read; the next ordinary refresh shows the stored state
    history_problem: str | None = None


@dataclass(frozen=True)
class LoadedList:
    """What ``LoadList`` returns."""

    records: list
    history: dict | None  # None when the history could not be read
    history_problem: str | None = None


@dataclass(frozen=True)
class Reply:
    """Exactly one per submitted command, delivered on the UI thread in submission order."""

    request_id: int
    value: object | None = None
    error: DbError | None = None
    settled: Settled | None = None  # set when a write failed and the settle read ran

    @property
    def ok(self) -> bool:
        return self.error is None

    def settle_state(self) -> tuple[Settle, object | None]:
        """What a FAILED write left behind, as far as it is known: ``(state, stored row or None)``.

        A command that never ran (the application is closing, or the database thread has failed) saved nothing. A write
        that ran and was not (or could not be) asked about is UNKNOWN: no claim either way.
        """
        if self.settled is not None:
            return self.settled.state, self.settled.value
        if self.error is not None and self.error.kind in (ErrorKind.SHUTDOWN, ErrorKind.UNAVAILABLE):
            return Settle.NOT_SAVED, None
        return Settle.UNKNOWN, None


_NOTHING_RECORDED = re.compile(r"\s*\(nothing was recorded\)|\s*Nothing was recorded\.", re.IGNORECASE)


def without_nothing_recorded(message: str) -> str:
    """A store message minus its "nothing was recorded" claim, for when the database has not confirmed that."""
    return _NOTHING_RECORDED.sub("", message)
