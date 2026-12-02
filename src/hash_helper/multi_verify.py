"""Multi-file verification: one ``multi_file`` run, its files verified one after another.

The caller has already started the run with ``Store.begin_multi_verification``: the run and
EVERY eligible target were recorded (and each registration and baseline re-read) before any
file is read. This controller then works through the targets sequentially:

* Hashing uses the existing hashing code on a background thread, one file at a time. All
  database access goes through the database thread (``dbthread``): this controller submits one command at a time and
  continues in its reply callback on the controller's own (UI) thread. Only hashing runs on worker threads. The
  pipeline is strictly sequential: hash, save, report, then the next file.
* Each file's result is committed on its OWN, as soon as it is known, so a result that was
  saved survives a later cancellation, window close, or failure. The last target's result is
  committed together with the run's ``completed`` end.
* MATCH and CHANGED come only from ``compare_with_baseline``; MISSING and INACCESSIBLE only
  from ``failure_result``; anything else that stops a hash from finishing (a file that changed
  while being read, an unexpected error) is recorded as INCOMPLETE. A baseline is never created,
  replaced or updated. Files are only ever opened read-only.

How a run ends (``completed`` means the application finished processing the run and recorded its
outcome; every target has a result, and INCOMPLETE is a valid result):

* completed: every target has a recorded result.
* cancelled: the user cancelled, or the window was closed. New files stop starting, the file
  being hashed stops at its next read boundary and is NOT recorded, results already committed
  are kept, and the targets that were not processed simply have no result.
* aborted: a result could not be saved. The database is asked what it actually holds first; if
  the result is there it counts as saved and the run carries on, otherwise processing stops
  (further writes are unlikely to be safe), the run is ended as ``aborted`` with a reason where
  that can be written, and the unsaved result is reported as calculated-but-NOT-saved, never as
  saved.

Cancellation boundary (the same rule as batch registration): the decision point is the cancel check
immediately before the save command is SUBMITTED: if the flag is set there nothing is saved for that
file; if it passes, the command is queued and runs to its end on the database thread (a submitted save
is never skipped or interrupted), and the file is reported by what the database holds. A cancel that
arrives while the save is queued or running is held until its reply, and then ends the run as cancelled.

Closing the window calls ``abort()``: the hashing thread is stopped and waited for (at most one
read of 1 MiB), nothing further is saved or reported, and the run is ended as cancelled if that can
be written (that end command is a ``must_run`` command, accepted even while the database shuts down).
A run whose end cannot be written simply shows as "No completion recorded".
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Callable

from PySide6.QtCore import QObject, QThread, QTimer, Signal, Slot

from .dbcommands import EndVerification, ErrorKind, RecordResult, Recorded, Reply, Settle
from .dbthread import as_database
from .hashing import HashingError, HashResult
from .storage import (
    END_ABORTED,
    END_CANCELLED,
    END_COMPLETED,
    OUTCOME_CHANGED,
    OUTCOME_INACCESSIBLE,
    OUTCOME_INCOMPLETE,
    OUTCOME_MATCH,
    OUTCOME_MISSING,
    REASON_RESULT_NOT_SAVED,
    REASON_RESULT_UNCONFIRMED,
    MultiRunStart,
    RunTarget,
    FileHistory,
    StoredResult,
)
from .verification import CHANGED, compare_with_baseline, failure_result

REASON_UNEXPECTED = "unexpected"
_OUTCOME_ORDER = (OUTCOME_MATCH, OUTCOME_CHANGED, OUTCOME_MISSING, OUTCOME_INACCESSIBLE, OUTCOME_INCOMPLETE)


@dataclass(frozen=True)
class FileVerification:
    """What happened to one target. ``saved`` is True only when the result is confirmed in the database."""

    file_id: int
    path: str
    outcome: str
    saved: bool
    detail: str = ""
    stored: StoredResult | None = None


@dataclass
class RunSummary:
    run_id: int
    total: int  # eligible targets in the run
    state: str = END_COMPLETED  # completed, cancelled or aborted
    results: list[FileVerification] = field(default_factory=list)
    not_processed: int = 0  # targets with no result at all
    reason: str | None = None  # why the run was aborted
    notes: list[str] = field(default_factory=list)  # honest remarks, e.g. an end that could not be written

    @property
    def saved(self) -> list[FileVerification]:
        return [r for r in self.results if r.saved]

    @property
    def unsaved(self) -> list[FileVerification]:
        """Results that were calculated but are NOT in the database."""
        return [r for r in self.results if not r.saved]

    def counts(self) -> dict[str, int]:
        saved = self.saved
        return {outcome: sum(1 for r in saved if r.outcome == outcome) for outcome in _OUTCOME_ORDER}

    def breakdown(self) -> str:
        counts = self.counts()
        labels = {
            OUTCOME_MATCH: "MATCH",
            OUTCOME_CHANGED: "CHANGED",
            OUTCOME_MISSING: "MISSING",
            OUTCOME_INACCESSIBLE: "INACCESSIBLE",
            OUTCOME_INCOMPLETE: "could not be completed",
        }
        return ", ".join(f"{counts[o]} {labels[o]}" for o in _OUTCOME_ORDER)

    def text(self) -> str:
        saved = len(self.saved)
        if self.state == END_COMPLETED:
            lead = f"Verification run completed: {saved} of {self.total} files have a saved result ({self.breakdown()})."
        elif self.state == END_CANCELLED:
            lead = (
                f"Verification run cancelled: {saved} of {self.total} files have a saved result "
                f"({self.breakdown()}); {self.not_processed} not processed and have no result."
            )
        else:
            lead = (
                f"Verification run stopped: {saved} of {self.total} files have a saved result "
                f"({self.breakdown()}); {self.not_processed} not processed and have no result."
            )
            if self.reason:
                lead += f" Reason: {self.reason}"
        for unsaved in self.unsaved:
            lead += (
                f" WARNING: {unsaved.path} was calculated as {unsaved.outcome} but its result is NOT saved "
                "to the verification history."
            )
        for note in self.notes:
            lead += f" {note}"
        return lead


class VerificationRunner(QObject):
    progress = Signal(int, int, str)  # processed so far, total, name of the file now being verified ("" between)
    file_saved = Signal(int)  # file id: its result is now in the database
    row_changed = Signal(int, object)  # file id, its FileHistory read right after the commit (None if it could not be)
    finished = Signal(object)  # RunSummary

    def __init__(
        self,
        store,  # a Database (a Store is accepted for tests and embedding and runs inline)
        start: MultiRunStart,
        make_worker: Callable[[str], QObject],
        parent: QObject | None = None,
    ) -> None:
        super().__init__(parent)
        if start.run_id is None or not start.targets:
            raise ValueError("a verification run needs at least one recorded target")
        self._db = as_database(store)
        self._targets = list(start.targets)
        self._queue = list(start.targets)
        self._make_worker = make_worker  # builds a hashing worker for one path (signals: succeeded, failed, cancelled)
        self._summary = RunSummary(run_id=start.run_id, total=len(self._targets))
        self._cancel_requested = False
        self._aborted = False  # the window closed: emit nothing more
        self._done = False
        self._current: RunTarget | None = None
        self._current_is_last = False
        self._saving = False  # a result save is queued or running right now
        self._ending = False  # the run's end has been submitted; nothing else may end it
        self._cancel_end_pending = False  # the window closed during that save: end the run once it is over
        self._worker: QObject | None = None
        self._thread: QThread | None = None

    # -- control --------------------------------------------------------------------------------

    def start(self) -> None:
        QTimer.singleShot(0, self._next)  # let the event loop run between files

    def request_cancel(self) -> None:
        """Stop starting new files and stop the current hash at its next read boundary."""
        self._cancel_requested = True
        if self._worker is not None:
            self._worker.request_cancel()

    def abort(self) -> None:
        """Window closing: stop and wait for the hashing thread, end the run as cancelled, emit nothing more."""
        if self._aborted or self._done:
            return
        self._aborted = True
        self.request_cancel()
        self._release_worker()
        if self._saving:
            # The save has already been submitted: it is allowed to finish (it cannot be interrupted safely),
            # and its reply ends the run as cancelled. Nothing further is started.
            self._cancel_end_pending = True
            return
        self._done = True
        if not self._ending:
            self._ending = True
            self._end_run(END_CANCELLED)  # best effort; if it cannot be written the run shows "No completion recorded"

    @property
    def is_finished(self) -> bool:
        return self._done

    @property
    def run_id(self) -> int:
        return self._summary.run_id

    # -- the loop -----------------------------------------------------------------------------------

    def _processed(self) -> int:
        return len(self._summary.results)

    @Slot()
    def _next(self) -> None:
        if self._aborted or self._done or self._ending:
            return
        if self._cancel_requested:
            self._finish_cancelled()
            return
        if not self._queue:  # cannot happen: the last result completes the run; kept as a safe fallback
            self._finish_completed_fallback()
            return
        self._current = self._queue.pop(0)
        self._current_is_last = not self._queue
        self.progress.emit(self._processed(), self._summary.total, self._current.record.file_name)
        self._hash(self._current)

    def _schedule_next(self) -> None:
        QTimer.singleShot(0, self._next)

    # -- hashing (background thread) -------------------------------------------------------------------

    def _hash(self, target: RunTarget) -> None:
        worker = self._make_worker(target.record.path)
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
        target = self._current
        self._release_worker()
        if self._aborted or target is None:
            return
        if self._cancel_requested:  # DECISION POINT: nothing is saved for this file
            self._finish_cancelled()
            return
        try:
            comparison = compare_with_baseline(target.record, result)  # the only source of MATCH / CHANGED
            detail = comparison.detail
            if comparison.status == CHANGED:
                detail += f" Size when the baseline was created: {comparison.baseline_size:,} bytes; size now: {comparison.current_size or 0:,} bytes."
        except Exception as exc:  # noqa: BLE001 - never a guessed MATCH
            self._save(target, OUTCOME_INCOMPLETE, f"Unexpected error: {exc}", reason=REASON_UNEXPECTED)
            return
        self._save(
            target, comparison.status, detail, current_sha256=comparison.current_sha256, current_size=comparison.current_size
        )

    @Slot(str, str)
    def _on_hash_failed(self, message: str, reason: str) -> None:
        target = self._current
        self._release_worker()
        if self._aborted or target is None:
            return
        if self._cancel_requested:  # DECISION POINT
            self._finish_cancelled()
            return
        found = failure_result(target.record, HashingError(message, reason))
        if found is not None:  # MISSING or INACCESSIBLE
            self._save(target, found.status, found.detail, reason=reason)
        else:  # e.g. changed while being read, or an unexpected error: no finding, but the attempt is recorded
            self._save(
                target,
                OUTCOME_INCOMPLETE,
                f"Verification could not be completed: {message} No MATCH or CHANGED result was produced.",
                reason=reason,
            )

    @Slot()
    def _on_hash_cancelled(self) -> None:
        self._release_worker()
        if self._aborted:
            return
        self._finish_cancelled()

    # -- saving: each result is its own transaction ------------------------------------------------------

    def _save(
        self,
        target: RunTarget,
        outcome: str,
        detail: str,
        *,
        current_sha256: str | None = None,
        current_size: int | None = None,
        reason: str | None = None,
    ) -> None:
        self._saving = True
        self._db.submit(
            RecordResult(
                target.run,
                outcome,
                current_sha256=current_sha256,
                current_size=current_size,
                reason=reason,
                detail=detail,
                complete_run=self._current_is_last,
            ),
            lambda reply: self._on_save_reply(target, outcome, detail, reply),
        )

    def _on_save_reply(self, target: RunTarget, outcome: str, detail: str, reply: Reply) -> None:
        """The save command is over. What happened is decided by what the database holds, never by the error path."""
        self._saving = False
        pending_end, self._cancel_end_pending = self._cancel_end_pending, False
        history: FileHistory | None = None
        if reply.ok:
            recorded: Recorded = reply.value
            stored, history = recorded.stored, recorded.history
        else:
            problem = reply.error.message
            settled = reply.settled
            if settled is None:  # the command never ran (closing, or the database thread has failed)
                never_ran = reply.error.kind in (ErrorKind.SHUTDOWN, ErrorKind.UNAVAILABLE)
                state = Settle.NOT_SAVED if never_ran else Settle.UNKNOWN
                held = None
            else:
                state, held = settled.state, settled.value
            if state is Settle.SAVED and held is not None:  # an error followed the commit: the result stands
                stored = held
            else:  # not saved (or unknown): stop here, honestly
                self._abort_run(target, outcome, detail, problem, confirmed=state is Settle.NOT_SAVED)
                return
        self._record_saved(target, outcome, detail, stored, history)
        if pending_end:  # the window closed while this result was being saved: the result stands
            self._done = True
            if not self._current_is_last and not self._ending:  # the last result was committed with the run's end
                self._ending = True
                self._end_run(END_CANCELLED)

    def _record_saved(
        self, target: RunTarget, outcome: str, detail: str, stored: StoredResult, history: FileHistory | None = None
    ) -> None:
        # The outcome is fixed BEFORE anything that could fail while reporting it.
        self._summary.results.append(FileVerification(target.record.id, target.record.path, outcome, True, detail, stored))
        try:
            if history is not None:
                self.row_changed.emit(target.record.id, history)
            self.file_saved.emit(target.record.id)
            self.progress.emit(self._processed(), self._summary.total, "")
        finally:
            if self._current_is_last:  # the last result was committed together with the run's `completed` end
                self._finish("completed")
            else:
                self._schedule_next()  # a failing report can never stall the run

    def _abort_run(self, target: RunTarget, outcome: str, detail: str, problem: str, confirmed: bool) -> None:
        self._summary.results.append(FileVerification(target.record.id, target.record.path, outcome, False, detail))
        self._summary.reason = f"the result for {target.record.path} could not be saved ({problem.rstrip('.')})."
        reason = REASON_RESULT_NOT_SAVED if confirmed else REASON_RESULT_UNCONFIRMED
        if not confirmed:
            self._summary.notes.append(
                "The database could not be read to check whether that result was saved, so it is not known."
            )
        self._ending = True
        self._end_run(END_ABORTED, reason, then=lambda: self._finish("aborted"))

    # -- ending -----------------------------------------------------------------------------------------

    def _end_run(self, state: str, reason: str | None = None, then: Callable[[], None] | None = None) -> None:
        """Submit the run's end (without a result). A failure is noted in the summary; ``then`` runs after the reply.

        The end is a must-run command: it is accepted even while the application is shutting down.
        """

        def done(reply: Reply) -> None:
            if not reply.ok and not self._aborted:
                self._summary.notes.append(
                    f"The end of the run could not be recorded ({reply.error.message.rstrip('.')}); "
                    "it shows as “No completion recorded”."
                )
            if then is not None:
                then()

        self._db.submit(EndVerification(self._targets[0].run, state, reason), done, must_run=True)

    def _finish_cancelled(self) -> None:
        if self._done or self._aborted or self._ending:
            return
        self._ending = True
        self._end_run(END_CANCELLED, then=lambda: self._finish("cancelled"))

    def _finish_completed_fallback(self) -> None:
        self._ending = True
        self._end_run(END_ABORTED, "no_remaining_targets", then=lambda: self._finish("aborted"))

    def _finish(self, state: str) -> None:
        if self._done or self._aborted:
            return
        self._done = True
        self._summary.state = state
        # a target has a result only if its result is in the database; a calculated-but-unsaved one has none
        self._summary.not_processed = self._summary.total - len(self._summary.saved)
        self._queue = []
        self.finished.emit(self._summary)
