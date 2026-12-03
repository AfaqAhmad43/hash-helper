"""The database thread: ONE thread owns the only runtime SQLite connection; every read and write goes through it.

Why: a commit takes as long as its disk syncs (hundreds of milliseconds on a hard disk or a busy disk), and a second
connection does not help, because a reader on another connection starves while a writer commits. So after startup the UI
thread holds no connection at all. It submits immutable commands (``dbcommands``) and gets exactly one reply per command,
delivered on the UI thread in submission order, through a queued Qt signal. It never waits.

What does NOT change: ``Store`` is still the single implementation of every statement and transaction (the executor calls
its methods unchanged), the journal mode, sync level, foreign keys and triggers are untouched, and each command is exactly
one ``Store`` call, which is one transaction.

Rules this module guarantees:

* One FIFO queue, one command executing at a time. A read submitted after a write sees it.
* A submitted write is never skipped or interrupted, not even during shutdown (a transaction cannot be interrupted safely).
* When a write raises, the SAME thread asks the database what it holds, before any other command runs, and the reply says
  saved / not saved / different / unknown. Nothing is ever retried or undone.
* A fatal connection error puts the thread in ``FAILED``: the current reply says "unknown", later commands are answered
  "unavailable", and nothing is reopened behind the user's back (restarting performs the normal startup checks).
* Shutdown never forces anything: after ``begin_shutdown`` only ``must_run`` commands are accepted, the in-flight write
  finishes, and the thread stops when the window says it is idle. If that takes longer than ``SHUTDOWN_WARNING_SECONDS``
  a warning is shown once and waiting continues.

``InlineDatabase`` runs the same executor on the calling thread, for tests and embedding. The application uses
``Database``.
"""

from __future__ import annotations

import itertools
import os
from collections import deque
import queue
import sqlite3
import threading
from dataclasses import dataclass
from enum import Enum
from pathlib import Path
from typing import Callable

from PySide6.QtCore import QCoreApplication, QObject, QThread, QTimer, Signal, Slot

from . import backup

from .dbcommands import (
    AddInitialBaseline,
    AddRegistration,
    AddRegistrationWithoutBaseline,
    BeginMultiVerification,
    BeginVerification,
    Command,
    CreateBackup,
    DbError,
    EndVerification,
    ErrorKind,
    FindResult,
    GetByPath,
    GetRecordSummary,
    ListRegistered,
    ListActivity,
    ListRuns,
    LoadedList,
    LoadList,
    Overview,
    Recorded,
    RecordActivityOnce,
    RecordResult,
    Reply,
    RecordActivity,
    RunDetail,
    Settle,
    Settled,
)
from .storage import StorageError, Store, _utc_now

SHUTDOWN_WARNING_SECONDS = 10.0
START_TIMEOUT_SECONDS = 60.0

_FATAL_MARKERS = (
    "database disk image is malformed",
    "file is not a database",
    "closed database",
)


class DbState(str, Enum):
    NEW = "new"
    STARTING = "starting"
    RUNNING = "running"
    SHUTTING_DOWN = "shutting_down"
    STOPPED = "stopped"
    FAILED = "failed"


def is_fatal(exc: BaseException) -> bool:
    """Does this error mean the connection itself is unusable (as opposed to one command failing)?"""
    seen = set()
    while exc is not None and id(exc) not in seen:
        seen.add(id(exc))
        if isinstance(exc, sqlite3.Error) and any(m in str(exc).lower() for m in _FATAL_MARKERS):
            return True
        exc = exc.__cause__ or exc.__context__
    return False


@dataclass
class ExecutorHooks:
    """Test seams, all optional. They run on the thread that executes the command.

    ``before(command)``: first thing; may block on an event (a slow disk) or raise (a failure before the write).
    ``after_execute(command, value)``: after the store call has returned; raising here is an error AFTER the commit.
    ``before_settle(command)``: before the settle read; raising here makes the answer "unknown".
    """

    before: Callable[[Command], None] | None = None
    after_execute: Callable[[Command, object], None] | None = None
    before_settle: Callable[[Command], None] | None = None


# -- the executor: one command, one Store call --------------------------------------------------------------------------------------


class CommandExecutor:
    """Runs commands against a ``Store`` and turns what happens into a ``Reply``. Used by both implementations."""

    def __init__(self, store: Store, hooks: ExecutorHooks | None = None) -> None:
        self._store = store
        self.hooks = hooks or ExecutorHooks()
        self.fatal = False  # set when a fatal connection error was seen

    def execute(self, request_id: int, command: Command) -> Reply:
        started = _utc_now()  # when this attempt began: evidence for telling its baseline from one that was already there
        # For writes whose "saved" is decided by matching content: what the database file's change counter was when this
        # attempt began. SQLite does not change it for this connection's own commits, so an unchanged counter afterwards
        # means no OTHER connection (another instance) committed anything in between.
        version = self._data_version() if isinstance(command, _CONTENT_MATCHED) else None
        try:
            if self.hooks.before is not None:
                self.hooks.before(command)
            value = self._run(command)
            if self.hooks.after_execute is not None:
                self.hooks.after_execute(command, value)
            return Reply(request_id, value=value)
        except Exception as exc:  # noqa: BLE001 - what happened is decided by what the database holds
            error = DbError.from_exception(exc)
            if is_fatal(exc):
                self.fatal = True
                settled = Settled(Settle.UNKNOWN) if _settleable(command, error) else None  # a broken connection is not asked
            else:
                settled = self._settle(command, error, started, version)
            return Reply(request_id, error=error, settled=settled)

    # -- the store calls (unchanged methods) --------------------------------------------------------------------------------------

    def _run(self, command: Command) -> object:
        store = self._store
        if isinstance(command, ListRegistered):
            return store.list_registered()
        if isinstance(command, LoadList):
            records = store.list_registered()  # unreadable: the command fails
            try:
                return LoadedList(records, store.verification_overview(), None)
            except StorageError as exc:  # an unreadable history is reported, not fatal
                return LoadedList(records, None, str(exc))
        if isinstance(command, GetByPath):
            return store.get_by_path(command.path)
        if isinstance(command, Overview):
            return store.verification_overview(None if command.file_ids is None else list(command.file_ids))
        if isinstance(command, ListRuns):
            return store.list_verification_runs(command.limit, before_id=command.before_id)
        if isinstance(command, CreateBackup):
            return backup.create_backup(
                store._conn, Path(command.destination), command.kind if command.kind in backup.DESTINATION_KINDS else backup.KIND_MANUAL,
                cancel=command.cancel, progress=command.progress
            )
        if isinstance(command, GetRecordSummary):
            return backup.record_summary(store._conn)
        if isinstance(command, RecordActivityOnce):
            return store.record_activity_once(command.entry)
        if isinstance(command, ListActivity):
            return store.list_activity(command.limit, before_id=command.before_id)
        if isinstance(command, RecordActivity):
            return store.record_activity(command.entry)
        if isinstance(command, RunDetail):
            return store.verification_run_detail(command.run_id)
        if isinstance(command, FindResult):
            return store.find_result(command.run)
        if isinstance(command, BeginVerification):
            return store.begin_verification(command.file_id, command.expected_baseline_sha256)
        if isinstance(command, BeginMultiVerification):
            return store.begin_multi_verification(list(command.file_ids))
        if isinstance(command, RecordResult):
            stored = store.record_verification_result(
                command.run,
                command.outcome,
                current_sha256=command.current_sha256,
                current_size=command.current_size,
                reason=command.reason,
                detail=command.detail,
                complete_run=command.complete_run,
            )
            try:  # the file's history, read right after the commit (replaces a separate read on the UI thread)
                history = store.verification_overview([stored.file_id]).get(stored.file_id)
                return Recorded(stored, history)
            except Exception as exc:  # noqa: BLE001 - the result IS saved; only its history row could not be read
                return Recorded(stored, None, str(exc))
        if isinstance(command, EndVerification):
            return store.end_verification(command.run, command.state, command.reason)
        if isinstance(command, AddRegistration):
            return store.add_registration(command.result)
        if isinstance(command, AddRegistrationWithoutBaseline):
            return store.add_registration_without_baseline(command.path, command.size_bytes)
        if isinstance(command, AddInitialBaseline):
            return store.add_initial_baseline(command.file_id, command.result)
        raise TypeError(f"unknown command {command!r}")

    # -- reconciliation: ask the database what it holds, on this thread, before anything else runs -------------------------------

    def _settle(self, command: Command, error: DbError, started: str, version: int | None) -> Settled | None:
        if not _settleable(command, error):
            return None
        try:
            if self.hooks.before_settle is not None:
                self.hooks.before_settle(command)
            if isinstance(command, RecordResult):
                held = self._store.find_result(command.run)
                return Settled(Settle.SAVED, held) if held is not None else Settled(Settle.NOT_SAVED)
            if isinstance(command, AddInitialBaseline):
                return self._settle_baseline(command, started, version)
            if isinstance(command, AddRegistration):
                path, expected = command.result.path, command.result.sha256
            else:  # AddRegistrationWithoutBaseline
                path, expected = command.path, None
            record = self._store.get_by_path(path)
            if record is None:
                return Settled(Settle.NOT_SAVED)
            mine = record.baseline_sha256 is None if expected is None else record.baseline_sha256 == expected
            if not mine:
                return Settled(Settle.DIFFERENT, record)
            # The same content is there, but another instance may have written it: SAVED only if nobody else committed.
            return Settled(Settle.SAVED, record) if self._unchanged_since(version) else Settled(Settle.UNKNOWN)
        except Exception:  # noqa: BLE001 - any failure to ask means we cannot confirm
            return Settled(Settle.UNKNOWN)

    def _data_version(self) -> int | None:
        try:
            return self._store._conn.execute("PRAGMA data_version").fetchone()[0]
        except Exception:  # noqa: BLE001 - without it, a match can never be claimed as this attempt's
            return None

    def _unchanged_since(self, version: int | None) -> bool:
        """True only when it is certain that no other connection committed since ``version`` was read."""
        return version is not None and self._data_version() == version

    def _settle_baseline(self, command: AddInitialBaseline, started: str, version: int | None) -> Settled:
        """A baseline is SAVED only when the evidence says THIS attempt wrote it.

        The operation only succeeds when the registration had no baseline, so a baseline that is there afterwards has this
        attempt's hash and size and was stamped no earlier than ``started``, or it is not this attempt's (DIFFERENT).
        Matching content is still not proof: another instance could have written the identical baseline in the same
        second. So SAVED also needs the database to show that nobody else committed since the attempt began; otherwise the
        answer is UNKNOWN, never a claim.
        """
        record = self._store.get_by_path(command.result.path)
        if record is None or record.baseline_sha256 is None:
            return Settled(Settle.NOT_SAVED)
        matches = (
            record.id == command.file_id
            and record.baseline_sha256 == command.result.sha256
            and record.baseline_size_bytes == command.result.size
            and record.baseline_created_at is not None
            and record.baseline_created_at >= started
        )
        if not matches:
            return Settled(Settle.DIFFERENT, record)
        return Settled(Settle.SAVED, record) if self._unchanged_since(version) else Settled(Settle.UNKNOWN)


_CONTENT_MATCHED = (AddRegistration, AddRegistrationWithoutBaseline, AddInitialBaseline)


def _settleable(command: Command, error: DbError) -> bool:
    """Writes whose outcome the controllers report from what the database holds. A plain "already registered" is final."""
    if error.kind in (ErrorKind.ALREADY_REGISTERED, ErrorKind.BASELINE_EXISTS, ErrorKind.NOT_REGISTERED, ErrorKind.NO_BASELINE):
        return False
    return isinstance(command, (RecordResult, AddRegistration, AddRegistrationWithoutBaseline, AddInitialBaseline))


# -- the facade the UI uses --------------------------------------------------------------------------------------------------------


@dataclass
class _Request:
    request_id: int
    command: Command
    must_run: bool = False
    done: threading.Event | None = None  # set for submit_and_wait (the reply is handed back directly, not by signal)
    reply: Reply | None = None


_STOP = object()


class _DatabaseBase(QObject):
    """What both implementations share: the state, the callbacks, the shutdown policy and the warning."""

    stateChanged = Signal(object)  # DbState
    failed = Signal(str)  # a fatal connection error: the message to show
    stopped = Signal()
    shutdownWarning = Signal(str)
    idle = Signal()  # nothing is pending any more

    def __init__(self, *, migrated_from: int | None = None, allow_blocking: bool = False, parent: QObject | None = None) -> None:
        super().__init__(parent)
        self.migrated_from = migrated_from
        self.allow_blocking = allow_blocking
        self._state = DbState.NEW
        self._ids = itertools.count(1)
        self._callbacks: dict[int, Callable[[Reply], None]] = {}
        self._order: deque[int] = deque()  # submitted, not yet delivered: replies are handed out strictly in this order
        self._arrived: dict[int, Reply] = {}  # replies that came before an earlier request's reply
        self._pending = 0
        self._fatal_message: str | None = None
        self._warned = False
        self._warning_timer = QTimer(self)
        self._warning_timer.setSingleShot(True)
        self._warning_timer.timeout.connect(self._warn)
        self._idle_timer = QTimer(self)
        self._idle_timer.setInterval(10)
        self._idle_timer.timeout.connect(self._check_idle)

    # -- state ------------------------------------------------------------------------------------------------------------------

    @property
    def state(self) -> DbState:
        return self._state

    def _set_state(self, state: DbState) -> None:
        if state is not self._state:
            self._state = state
            self.stateChanged.emit(state)

    @property
    def pending(self) -> int:
        """Commands submitted whose replies have not been handled yet."""
        return self._pending

    @property
    def accepting(self) -> bool:
        return self._state in (DbState.RUNNING, DbState.FAILED)

    # -- submitting --------------------------------------------------------------------------------------------------------------

    def submit(self, command: Command, on_done: Callable[[Reply], None] | None = None, *, must_run: bool = False) -> int:
        """Queue a command and return at once. ``on_done(reply)`` is called on the UI thread, exactly once, in FIFO order."""
        request_id = next(self._ids)
        self._pending += 1
        self._order.append(request_id)
        if on_done is not None:
            self._callbacks[request_id] = on_done
        refusal = self._refusal(must_run)
        if refusal is not None:
            self._deliver_refusal(request_id, refusal)
        else:
            self._enqueue(_Request(request_id, command, must_run))
        return request_id

    def _refusal(self, must_run: bool) -> DbError | None:
        if self._state is DbState.FAILED:
            return DbError(ErrorKind.UNAVAILABLE, self._fatal_message or "The database is unavailable.")
        if self._state is DbState.RUNNING:
            return None
        if self._state is DbState.SHUTTING_DOWN and must_run:
            return None
        return DbError(ErrorKind.SHUTDOWN, "The application is closing, so this was not carried out.")

    def _enqueue(self, request: _Request) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def _deliver_refusal(self, request_id: int, error: DbError) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def _handle_reply(self, reply: Reply) -> None:
        """On the UI thread: hand replies out in SUBMISSION order. A reply that arrives early (a refusal is produced on the
        UI thread and can arrive before the database thread has answered an earlier command) waits for the ones before it."""
        if reply.request_id not in self._order:  # not one of ours to order (defensive); never lose a reply
            self._dispatch(reply)
            return
        self._arrived[reply.request_id] = reply
        while self._order and self._order[0] in self._arrived:
            self._dispatch(self._arrived.pop(self._order.popleft()))

    def _dispatch(self, reply: Reply) -> None:
        """Call the callback, THEN count the command as finished, so that a follow-up submitted from
        the callback keeps the database from looking idle in between."""
        callback = self._callbacks.pop(reply.request_id, None)
        try:
            if callback is not None:
                callback(reply)
        finally:
            self._pending -= 1
            if self._pending == 0:
                self.idle.emit()

    # -- shutdown ---------------------------------------------------------------------------------------------------------------

    def begin_shutdown(self) -> None:
        """Stop accepting new commands except ``must_run`` ones, and start the warning timer. Does not stop anything yet."""
        if self._state in (DbState.STOPPED, DbState.SHUTTING_DOWN):
            return
        if self._state is not DbState.FAILED:
            self._set_state(DbState.SHUTTING_DOWN)
        self._warned = False
        self._warning_timer.start(int(SHUTDOWN_WARNING_SECONDS * 1000))

    def finish_when_idle(self) -> None:
        """Stop the thread as soon as every submitted command has been answered (and any follow-up must-run command)."""
        if self._state is DbState.STOPPED:
            return
        self._idle_timer.start()
        self._check_idle()

    def _check_idle(self) -> None:
        if self._pending == 0 and self._state is not DbState.STOPPED:
            self._idle_timer.stop()
            self._stop()

    def _stop(self) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def _finished(self) -> None:
        self._warning_timer.stop()
        self._idle_timer.stop()
        self._set_state(DbState.STOPPED)
        self.stopped.emit()

    def _warn(self) -> None:
        if self._state is DbState.STOPPED or self._warned:
            return
        self._warned = True
        self.shutdownWarning.emit(
            "Shutting down is taking longer than expected: the database is still finishing a write. "
            "Hash-Helper will close as soon as it is safe to."
        )

    def shutdown_blocking(self, on_warning: Callable[[str], None] | None = None) -> None:
        """For the last moment of the process (``aboutToQuit``): the same sequence, waiting on this thread.

        There is no timeout and nothing is forced: a warning is shown once after ``SHUTDOWN_WARNING_SECONDS`` and waiting
        goes on until the database thread has stopped.
        """
        if self._state is DbState.STOPPED:
            return
        if on_warning is not None:
            self.shutdownWarning.connect(on_warning)
        self.begin_shutdown()
        self.finish_when_idle()
        app = QCoreApplication.instance()
        while self._state is not DbState.STOPPED:
            if app is not None:
                app.processEvents()
            threading.Event().wait(0.005)

    def pending_wait_allowed(self) -> bool:
        return self.allow_blocking

    # -- tests only --------------------------------------------------------------------------------------------------------------

    def submit_and_wait(self, command: Command, timeout: float = 60.0) -> Reply:  # pragma: no cover - overridden
        raise NotImplementedError


class _DbThread(QThread):
    """The thread itself: opens the connection, then runs the queue until told to stop."""

    def __init__(self, owner: "Database") -> None:
        super().__init__()
        self._owner = owner

    def run(self) -> None:  # runs on the database thread
        self._owner._run_loop()


class Database(_DatabaseBase):
    """The application's database: one thread, one connection, asynchronous commands."""

    _replied = Signal(object)  # emitted by the database thread, delivered (queued) on the UI thread
    _became_fatal = Signal(str)

    def __init__(
        self,
        path: str | os.PathLike[str],
        *,
        hooks: ExecutorHooks | None = None,
        migrated_from: int | None = None,
        allow_blocking: bool = False,
        parent: QObject | None = None,
    ) -> None:
        super().__init__(migrated_from=migrated_from, allow_blocking=allow_blocking, parent=parent)
        self._path = os.fspath(path)
        self._hooks = hooks or ExecutorHooks()
        self._queue: queue.Queue = queue.Queue()
        self._thread = _DbThread(self)
        self._ready = threading.Event()
        self._abandoned = threading.Event()  # set (under the lock) when start() timed out BEFORE the open began
        self._open_begun = False  # set by the thread (under the lock) just before it calls Store.open
        self._start_lock = threading.Lock()
        self._before_open: Callable[[], None] | None = None  # test seam
        self._open_error: StorageError | None = None
        self._executor: CommandExecutor | None = None
        self._shutting_down = False  # read by the database thread: queued reads are answered "shutdown" without running
        self._replied.connect(self._on_reply)
        self._became_fatal.connect(self._on_fatal)

    # -- start: the handover from startup --------------------------------------------------------------------------------------

    def start(self, timeout: float = START_TIMEOUT_SECONDS) -> None:
        """Open the connection INSIDE the database thread and wait for it (before any window exists, like the startup open).

        The thread opens with ``Store.open``: the same structure and protection checks and the same foreign-key proof; the
        schema was already brought up to date by the startup open, so no migration work happens here.

        ``timeout`` bounds only how long the thread may take to BEGIN the open. The thread and this method decide that
        under one lock (the thread marks "open begun" or sees "abandoned", this method abandons only if the open has not
        begun), so a timeout can never race with the open starting: if it fires first, the thread leaves without ever
        opening a connection; if the open has begun, it is never interrupted, and this waits for its real result, however
        long it takes (as the startup open on the UI thread always did). Raises ``StorageError``: the open's own error, or
        "did not open in time" when the open never began. The state is FAILED then, with no thread and no connection left.
        """
        if self._state is not DbState.NEW:
            raise RuntimeError("the database thread has already been started")
        self._set_state(DbState.STARTING)
        self._thread.start()
        if not self._ready.wait(timeout):
            with self._start_lock:
                abandon = not self._open_begun
                if abandon:
                    self._abandoned.set()
            if abandon:
                self._thread.wait()  # it sees "abandoned" and leaves without opening anything (or never started its loop)
                self._set_state(DbState.FAILED)
                self._fatal_message = "The database did not open in time."
                raise StorageError(self._fatal_message)
            self._ready.wait()  # the open is under way: never interrupted, never given a second deadline
        if self._open_error is not None:
            self._thread.wait()
            self._set_state(DbState.FAILED)
            self._fatal_message = str(self._open_error)
            raise self._open_error
        self._set_state(DbState.RUNNING)

    # -- the database thread ---------------------------------------------------------------------------------------------------

    def _run_loop(self) -> None:
        if self._before_open is not None:  # test seam: runs on this thread before the open is decided
            self._before_open()
        with self._start_lock:
            if self._abandoned.is_set():  # start() gave up before the open began: open nothing, serve nothing
                return
            self._open_begun = True
        try:
            store = Store.open(self._path)
        except StorageError as exc:
            self._open_error = exc
            self._ready.set()
            return
        except BaseException as exc:  # noqa: BLE001
            self._open_error = StorageError(f"The database could not be opened: {exc}")
            self._ready.set()
            return
        self._executor = CommandExecutor(store, self._hooks)
        self._ready.set()
        failed = False
        try:
            while True:
                request = self._queue.get()
                if request is _STOP:
                    break
                reply = self._answer(request, failed)
                if self._executor.fatal and not failed:
                    failed = True
                    self._fatal_message = (
                        (reply.error.message if reply.error else "The database connection failed.")
                        + " Hash-Helper cannot read or save anything more in this session; restart it."
                    )
                    self._became_fatal.emit(self._fatal_message)
                self._post(request, reply)
        finally:
            try:
                store.close()
            except Exception:  # noqa: BLE001
                pass

    def _answer(self, request: _Request, failed: bool) -> Reply:
        if failed:
            return Reply(request.request_id, error=DbError(ErrorKind.UNAVAILABLE, self._fatal_message or "The database is unavailable."))
        if self._shutting_down and request.command.READ and not request.must_run:
            return Reply(request.request_id, error=DbError(ErrorKind.SHUTDOWN, "The application is closing, so this was not read."))
        try:
            return self._executor.execute(request.request_id, request.command)
        except BaseException as exc:  # noqa: BLE001 - nothing may escape the loop and leave a request unanswered
            self._executor.fatal = True
            return Reply(request.request_id, error=DbError(ErrorKind.UNEXPECTED, f"Unexpected error: {exc}"))

    def _post(self, request: _Request, reply: Reply) -> None:
        if request.done is not None:
            request.reply = reply
            request.done.set()
        else:
            self._replied.emit(reply)

    # -- UI-thread side --------------------------------------------------------------------------------------------------------

    @Slot(object)
    def _on_reply(self, reply: Reply) -> None:
        self._handle_reply(reply)

    @Slot(str)
    def _on_fatal(self, message: str) -> None:
        self._fatal_message = message
        if self._state is not DbState.STOPPED:
            self._set_state(DbState.FAILED)
        self.failed.emit(message)

    def _enqueue(self, request: _Request) -> None:
        self._queue.put(request)

    def _deliver_refusal(self, request_id: int, error: DbError) -> None:
        QTimer.singleShot(0, lambda: self._handle_reply(Reply(request_id, error=error)))  # asynchronous, like every reply

    def begin_shutdown(self) -> None:
        self._shutting_down = True
        super().begin_shutdown()

    def _stop(self) -> None:
        self._queue.put(_STOP)
        self._thread.wait()  # the sentinel is behind every accepted command; this returns when the last one is done
        self._finished()

    def submit_and_wait(self, command: Command, timeout: float = 60.0) -> Reply:
        """TESTS ONLY: submit and block for the reply (the UI never waits). The reply is handed back directly."""
        if not self.allow_blocking:
            raise RuntimeError("blocking on the database thread is not allowed in the application")
        request = _Request(next(self._ids), command, done=threading.Event())
        self._enqueue(request)
        if not request.done.wait(timeout):
            raise TimeoutError("the database thread did not answer in time")
        return request.reply


class InlineDatabase(_DatabaseBase):
    """The same interface, executed on the calling thread with the same executor (tests and embedding only).

    Replies are delivered before ``submit`` returns, so code written for the asynchronous interface also works when the
    answer is immediate. The ``Store`` stays owned by whoever opened it, and is not closed here.
    """

    def __init__(self, store: Store, *, hooks: ExecutorHooks | None = None, parent: QObject | None = None) -> None:
        super().__init__(migrated_from=store.migrated_from, allow_blocking=True, parent=parent)
        self._executor = CommandExecutor(store, hooks)
        self._state = DbState.RUNNING

    def _enqueue(self, request: _Request) -> None:
        reply = self._executor.execute(request.request_id, request.command)
        if self._executor.fatal and self._state is DbState.RUNNING:
            self._fatal_message = (reply.error.message if reply.error else "The database connection failed.")
            self._set_state(DbState.FAILED)
            self.failed.emit(self._fatal_message)
        self._handle_reply(reply)

    def _deliver_refusal(self, request_id: int, error: DbError) -> None:
        self._handle_reply(Reply(request_id, error=error))

    def _stop(self) -> None:
        self._finished()

    def submit_and_wait(self, command: Command, timeout: float = 60.0) -> Reply:
        box: list[Reply] = []
        self.submit(command, box.append)
        return box[0]


def as_database(source, *, parent: QObject | None = None):
    """A ``Database`` for whatever a caller holds: None stays None, a database is used as it is, and a ``Store`` (tests and
    embedding only) is wrapped so that its commands run inline on the calling thread. The application never passes a
    ``Store``: it opens the file, hands it over to the database thread (``Database.start``) and passes the ``Database``."""
    if source is None or isinstance(source, _DatabaseBase):
        return source
    if isinstance(source, Store):
        return InlineDatabase(source, parent=parent)
    raise TypeError(f"expected a Database or a Store, not {type(source).__name__}")
