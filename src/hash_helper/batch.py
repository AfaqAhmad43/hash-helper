"""Reviewed batch registration of several files, one independent transaction per file.

The caller has already obtained the user's explicit authorization for the batch.
This controller then works through the files one at a time:

* Before EACH file it re-checks that the file is still eligible: it must not
  have been registered in the meantime, and it must still exist as an ordinary
  file. Earlier discovery results are never trusted.
* "With baseline": the file is hashed with the existing hashing code (including
  its change detection) on a background thread, and only after a complete,
  reliable hash is the file record and its baseline written, atomically.
* "Without baseline": nothing is read or hashed; only the file record is
  written, atomically.
* Every file has its own transaction. A failure, cancellation or storage error
  for one file never affects files that were already saved, and never stops
  unrelated files from being processed.
* Cancelling stops new files from starting. A file being hashed stops at its
  next read boundary (a read of at most 1 MiB cannot be interrupted) and is not
  registered. After cancellation is requested nothing further is committed.
  Registrations that were already saved are kept.

All database access goes through the database thread (``dbthread``): this controller submits one command at a time
and continues in the reply callback, which runs on the controller's own (UI) thread. Only hashing runs on worker threads.
The pipeline stays strictly sequential: one file is checked, hashed, saved and reported before the next one starts.

Cancellation and shutdown boundaries (the exact rules):

* The decision point is the check of the cancel flag immediately before the save command is SUBMITTED. If the flag is
  set there, nothing is submitted and the file is reported as Cancelled. If the check passes, the command is queued and
  then runs to its end on the database thread: a submitted save is never skipped or interrupted. A cancel that arrives
  while it is queued or running only prevents further files, and the file is reported by what the database holds: a
  committed registration is never undone, and never reported as cancelled.
* Reported outcomes follow the DATABASE, not the exception path. An unexpected exception before the commit leaves
  nothing behind (the transaction rolls back) and is reported as a failure. An exception that happens after the commit
  has succeeded can never turn that registration into a failed or cancelled one: whenever a save fails, the database
  thread asks the database what is actually committed for the file (before running any other command) and the reply says
  so; the controller reports exactly that, with an explicit note if an error followed the commit. If even that lookup
  fails, the report says plainly that it could not be confirmed. Nothing is ever retried or undone.
  The outcome is also recorded before anything that could fail while reporting
  it (signals to the window), and the next file is always scheduled.
* Closing the window calls ``abort()``: nothing further is committed or
  reported, and the active hashing thread is stopped at its next read boundary
  and waited for. That wait is bounded by one read of at most 1 MiB.
"""

from __future__ import annotations

import os
import stat
from dataclasses import dataclass, field
from typing import Callable

from PySide6.QtCore import QObject, QThread, QTimer, Signal, Slot

from .hashing import (
    REASON_CHANGED,
    REASON_INACCESSIBLE,
    REASON_MISSING,
    REASON_NOT_A_FILE,
    REASON_READ_ERROR,
    HashResult,
)
from .dbcommands import (
    AddRegistration,
    AddRegistrationWithoutBaseline,
    ErrorKind,
    GetByPath,
    Reply,
    Settle,
    without_nothing_recorded,
)
from .dbthread import as_database
from .storage import RegisteredFile

# Per-file outcomes.
REGISTERED_WITH_BASELINE = "Registered with baseline"
REGISTERED_WITHOUT_BASELINE = "Registered without baseline"
ALREADY_REGISTERED = "Already registered"
NOT_ELIGIBLE = "Not an ordinary file"
MISSING = "Missing"
INACCESSIBLE = "Inaccessible"
CHANGED_DURING_HASHING = "Changed during hashing"
HASHING_FAILED = "Hashing failed"
CANCELLED = "Cancelled"
STORAGE_FAILED = "Registration/storage failed"
NOT_PROCESSED = "Not processed"

SUCCESS_OUTCOMES = (REGISTERED_WITH_BASELINE, REGISTERED_WITHOUT_BASELINE)
SKIPPED_OUTCOMES = (ALREADY_REGISTERED, NOT_ELIGIBLE)
FAILED_OUTCOMES = (MISSING, INACCESSIBLE, CHANGED_DURING_HASHING, HASHING_FAILED, STORAGE_FAILED)
UNPROCESSED_OUTCOMES = (CANCELLED, NOT_PROCESSED)


@dataclass(frozen=True)
class FileOutcome:
    path: str
    outcome: str
    detail: str = ""
    record: RegisteredFile | None = None  # set for a successful registration


@dataclass
class BatchSummary:
    total: int
    outcomes: list[FileOutcome] = field(default_factory=list)
    cancelled: bool = False

    def count(self, group: tuple[str, ...]) -> int:
        return sum(1 for o in self.outcomes if o.outcome in group)

    @property
    def registered(self) -> int:
        return self.count(SUCCESS_OUTCOMES)

    @property
    def skipped(self) -> int:
        return self.count(SKIPPED_OUTCOMES)

    @property
    def failed(self) -> int:
        return self.count(FAILED_OUTCOMES)

    @property
    def unprocessed(self) -> int:
        """Files that were cancelled mid-way or never started."""
        return self.count(UNPROCESSED_OUTCOMES)

    def text(self) -> str:
        with_baseline = self.count((REGISTERED_WITH_BASELINE,))
        without = self.count((REGISTERED_WITHOUT_BASELINE,))
        detail = ""
        if with_baseline and without:
            detail = f" ({with_baseline} with baseline, {without} without)"
        lead = "Batch cancelled." if self.cancelled else "Batch finished."
        return (
            f"{lead} {self.registered} registered{detail}, {self.skipped} skipped, "
            f"{self.failed} failed, {self.unprocessed} not processed (of {self.total})."
        )


def outcome_for_hashing_failure(reason: str) -> str:
    """Map a hashing failure to an outcome. Anything unrecognised is a failure, never a success."""
    if reason == REASON_MISSING:
        return MISSING
    if reason in (REASON_INACCESSIBLE, REASON_READ_ERROR):
        return INACCESSIBLE
    if reason == REASON_CHANGED:
        return CHANGED_DURING_HASHING
    if reason == REASON_NOT_A_FILE:
        return NOT_ELIGIBLE
    return HASHING_FAILED


class BatchRegistrar(QObject):
    # done, total, current file name, registered, skipped, failed
    progress = Signal(int, int, str, int, int, int)
    file_finished = Signal(object)  # FileOutcome
    finished = Signal(object)  # BatchSummary

    def __init__(
        self,
        store,  # a Database (a Store is accepted for tests and embedding and runs inline)
        paths: list[str],
        with_baseline: bool,
        make_worker: Callable[[str], QObject],
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        self._db = as_database(store)
        self._queue = list(paths)
        self._total = len(paths)
        self._with_baseline = with_baseline
        self._make_worker = make_worker  # builds a hashing worker for one path (signals: succeeded, failed, cancelled)
        self._summary = BatchSummary(total=self._total)
        self._cancel_requested = False
        self._aborted = False
        self._done = False
        self._current: str | None = None
        self._recorded = True  # has the file being processed been given its outcome yet?
        self._worker: QObject | None = None
        self._thread: QThread | None = None

    # -- control --------------------------------------------------------------

    def start(self) -> None:
        QTimer.singleShot(0, self._next)  # let the event loop run between files

    def request_cancel(self) -> None:
        """Stop starting new files and stop the current hash at its next read boundary."""
        self._cancel_requested = True
        if self._worker is not None:
            self._worker.request_cancel()

    def abort(self) -> None:
        """Used when the window closes: cancel, wait for the hashing thread, emit nothing more."""
        self._aborted = True
        self.request_cancel()
        self._release_worker()

    @property
    def is_finished(self) -> bool:
        return self._done

    # -- the loop ---------------------------------------------------------------------

    def _counts(self) -> tuple[int, int, int]:
        return self._summary.registered, self._summary.skipped, self._summary.failed

    def _emit_progress(self, name: str) -> None:
        registered, skipped, failed = self._counts()
        self.progress.emit(len(self._summary.outcomes), self._total, name, registered, skipped, failed)

    @Slot()
    def _next(self) -> None:
        if self._aborted or self._done:
            return
        if self._cancel_requested or not self._queue:
            self._finish()
            return
        path = self._queue.pop(0)
        self._current = path
        self._recorded = False
        self._emit_progress(os.path.basename(path))
        try:
            self._process(path)
        except Exception as exc:  # noqa: BLE001 - nothing unexpected may leave the batch stuck
            self._record_unexpected(path, exc)

    def _record_unexpected(self, path: str, exc: BaseException) -> None:
        """An unforeseen error is a failure for that file (never a success), and the batch carries on."""
        if not self._recorded:
            self._record(FileOutcome(path, STORAGE_FAILED, f"Unexpected error: {exc} Nothing was recorded for this file."))

    def _guarded(self, path: str, handler: Callable[[Reply], None]) -> Callable[[Reply], None]:
        """A reply callback that ignores replies after abort and turns an unforeseen error into a failure for the file."""

        def run(reply: Reply) -> None:
            if self._aborted:
                return
            try:
                handler(reply)
            except Exception as exc:  # noqa: BLE001 - nothing unexpected may leave the batch stuck
                self._record_unexpected(path, exc)

        return run

    def _settle_after_store_failure(self, path: str, reply: Reply, expected_sha256: str | None) -> None:
        """The save failed. Report what the DATABASE says happened (the database thread asked it); never retry, never undo.

        A transaction that rolled back left nothing, which is reported as a failure. A transaction that
        had already committed stays committed and is reported as registered, with a note that an error
        followed. If the database could not be asked, no claim is made either way.
        """
        message = reply.error.message
        settled = reply.settled
        if settled is None:  # the command never ran (closing, or the database thread has failed) or was not asked
            never_ran = reply.error.kind in (ErrorKind.SHUTDOWN, ErrorKind.UNAVAILABLE)
            state = Settle.NOT_SAVED if never_ran else Settle.UNKNOWN
        else:
            state = settled.state
        if state is not Settle.NOT_SAVED:
            message = without_nothing_recorded(message)  # only a confirmed "not saved" may say nothing was recorded
        if state is Settle.UNKNOWN:
            self._record(FileOutcome(
                path, STORAGE_FAILED,
                f"{message} It could not be confirmed whether this file was saved; check the registered files list."))
        elif state is Settle.NOT_SAVED:
            self._record(FileOutcome(path, STORAGE_FAILED, f"{message} Nothing was recorded for this file."))
        elif state is Settle.DIFFERENT:
            self._record(FileOutcome(
                path, STORAGE_FAILED,
                f"{message} This attempt recorded nothing; the file already has a different registration, "
                "which was not changed."))
        else:
            outcome = REGISTERED_WITH_BASELINE if expected_sha256 is not None else REGISTERED_WITHOUT_BASELINE
            self._record(FileOutcome(
                path, outcome,
                f"Registered. An error occurred after the registration had been committed ({message}); "
                "the registration is intact.", settled.value))

    def _on_saved(self, path: str, expected_sha256: str | None, success_text: str, reply: Reply) -> None:
        if reply.ok:
            outcome = REGISTERED_WITH_BASELINE if expected_sha256 is not None else REGISTERED_WITHOUT_BASELINE
            self._record(FileOutcome(path, outcome, success_text, reply.value))
        elif reply.error.kind is ErrorKind.ALREADY_REGISTERED:
            self._record(FileOutcome(path, ALREADY_REGISTERED, reply.error.message))
        else:
            self._settle_after_store_failure(path, reply, expected_sha256)

    def _process(self, path: str) -> None:
        # Re-check eligibility NOW: neither the database nor the file system is trusted to be unchanged.
        self._db.submit(GetByPath(path), self._guarded(path, lambda reply: self._after_precheck(path, reply)))

    def _after_precheck(self, path: str, reply: Reply) -> None:
        if not reply.ok:
            self._record(FileOutcome(path, STORAGE_FAILED, reply.error.message))
            return
        if reply.value is not None:
            self._record(FileOutcome(path, ALREADY_REGISTERED, "Already registered. Its record was not changed."))
            return
        try:
            info = os.stat(path)
        except FileNotFoundError:
            self._record(FileOutcome(path, MISSING, "The file was not found."))
            return
        except OSError as exc:
            self._record(FileOutcome(path, INACCESSIBLE, exc.strerror or str(exc)))
            return
        if not stat.S_ISREG(info.st_mode):
            self._record(FileOutcome(path, NOT_ELIGIBLE, "Not an ordinary file."))
            return

        if self._with_baseline:
            self._hash(path)
        else:
            self._register_without_baseline(path, info.st_size)

    def _record(self, outcome: FileOutcome) -> None:
        if self._aborted:
            return
        self._recorded = True
        self._summary.outcomes.append(outcome)  # the outcome is fixed BEFORE anything that could fail
        try:
            self.file_finished.emit(outcome)
            self._emit_progress("")  # a file just finished; nothing is "current" until the next one starts
        finally:
            QTimer.singleShot(0, self._next)  # a failing report can never stall the batch

    def _finish(self) -> None:
        if self._done or self._aborted:
            return
        self._done = True
        # "Cancelled" means cancellation actually cost something: files left unstarted or interrupted.
        interrupted = any(o.outcome == CANCELLED for o in self._summary.outcomes)
        self._summary.cancelled = self._cancel_requested and bool(self._queue or interrupted)
        for path in self._queue:
            self._summary.outcomes.append(FileOutcome(path, NOT_PROCESSED, "The batch was cancelled before this file started."))
        self._queue = []
        self.finished.emit(self._summary)

    # -- without a baseline: no content is read ----------------------------------------------------

    def _register_without_baseline(self, path: str, size: int) -> None:
        # DECISION POINT: the last moment cancellation can prevent this file's registration.
        if self._cancel_requested:
            self._record(FileOutcome(path, CANCELLED, "Cancelled before this file was saved."))
            return
        self._db.submit(
            AddRegistrationWithoutBaseline(path, size),
            self._guarded(path, lambda reply: self._on_saved(path, None, "Registered without a baseline.", reply)),
        )

    # -- with a baseline: hash first, then one atomic write -------------------------------------------

    def _hash(self, path: str) -> None:
        worker = self._make_worker(path)
        thread = QThread()
        worker.moveToThread(thread)
        thread.started.connect(worker.run)
        worker.succeeded.connect(self._on_hashed)
        worker.failed.connect(self._on_hash_failed)
        worker.cancelled.connect(self._on_hash_cancelled)
        self._worker, self._thread = worker, thread
        if self._cancel_requested:  # a request from another thread may have landed since _next checked
            worker.request_cancel()
        thread.start()

    def _release_worker(self) -> None:
        worker, thread = self._worker, self._thread
        self._worker = self._thread = None
        if thread is not None:
            thread.quit()
            thread.wait()
            thread.deleteLater()
        if worker is not None:
            worker.deleteLater()

    @Slot(object)
    def _on_hashed(self, result: HashResult) -> None:
        path = self._current or str(result.path)
        self._release_worker()
        if self._aborted:
            return
        # DECISION POINT: the last moment cancellation can prevent this file's registration.
        if self._cancel_requested:
            self._record(FileOutcome(path, CANCELLED, "Cancelled before this file was saved."))
            return
        self._db.submit(
            AddRegistration(result),
            self._guarded(path, lambda reply: self._on_saved(path, result.sha256, "Registered with its initial baseline.", reply)),
        )

    @Slot(str, str)
    def _on_hash_failed(self, message: str, reason: str) -> None:
        path = self._current or ""
        self._release_worker()
        if self._aborted:
            return
        self._record(FileOutcome(path, outcome_for_hashing_failure(reason), f"{message} Nothing was recorded for this file."))

    @Slot()
    def _on_hash_cancelled(self) -> None:
        path = self._current or ""
        self._release_worker()
        if self._aborted:
            return
        self._record(FileOutcome(path, CANCELLED, "Stopped at a read boundary; nothing was recorded for this file."))
