"""Corrections to the database-thread slice: baseline reconciliation, what the window reports from it, reply ordering for
refusals, a start that times out, and shutdown after the thread has failed.

Disposable databases in tmp_path and synthetic files only. Faults and gates are injected on the database thread through
``ExecutorHooks``, so nothing depends on timing beyond bounded waits for an explicit event.
"""

import sqlite3
import threading
import time

import pytest
from PySide6.QtWidgets import QApplication

import hash_helper.dbthread as dbthread
from db_support import close_window, pump, start_database, stop_database
from hash_helper.dbcommands import (
    AddInitialBaseline,
    AddRegistration,
    EndVerification,
    ErrorKind,
    ListRegistered,
    Settle,
    without_nothing_recorded,
)
from hash_helper.dbthread import CommandExecutor, Database, DbState, ExecutorHooks
from hash_helper.hashing import hash_file
from hash_helper.main_window import MainWindow
from hash_helper.storage import StorageError, Store


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "recon.db"


@pytest.fixture
def started(app, db_path):
    databases = []

    def start(**kwargs):
        database = start_database(db_path, **kwargs)
        databases.append(database)
        return database

    yield start
    for database in databases:
        stop_database(app, database)


def make_file(tmp_path, name="a.bin", data=b"abc"):
    path = tmp_path / name
    path.write_bytes(data)
    return path


def raising(exc):
    def hook(*_):
        raise exc

    return hook


def only_writes(hook):
    """Fault injection that leaves the window's own reads alone (its list must load)."""

    def wrapped(command, *rest):
        if isinstance(command, (AddInitialBaseline, AddRegistration)):
            hook(command, *rest)

    return wrapped


STORE_TEXT = "The baseline could not be saved (nothing was recorded): boom"


# -- AddInitialBaseline is settled like every other write ------------------------------------------------------------------------------


def registered_without_baseline(db_path, tmp_path, data=b"abc"):
    store = Store.open(db_path)
    path = make_file(tmp_path, data=data)
    record = store.add_registration_without_baseline(str(path), len(data))
    return store, path, record


def test_a_baseline_write_that_failed_before_writing_is_settled_as_not_saved(tmp_path, db_path):
    store, path, record = registered_without_baseline(db_path, tmp_path)
    executor = CommandExecutor(store, ExecutorHooks(before=raising(StorageError(STORE_TEXT))))
    reply = executor.execute(1, AddInitialBaseline(record.id, hash_file(path)))
    assert reply.error.kind is ErrorKind.STORAGE and reply.settled.state is Settle.NOT_SAVED
    assert store.get_by_path(path).baseline_sha256 is None
    store.close()


def test_a_baseline_error_after_the_commit_is_settled_as_saved_and_never_retried(tmp_path, db_path):
    store, path, record = registered_without_baseline(db_path, tmp_path)
    calls = []
    original = store.add_initial_baseline
    store.add_initial_baseline = lambda file_id, result: calls.append(file_id) or original(file_id, result)
    hooks = ExecutorHooks(after_execute=lambda command, value: (_ for _ in ()).throw(RuntimeError("after the commit")))
    reply = CommandExecutor(store, hooks).execute(1, AddInitialBaseline(record.id, hash_file(path)))
    assert not reply.ok and reply.settled.state is Settle.SAVED
    assert reply.settled.value.baseline_sha256 == hash_file(path).sha256
    assert calls == [record.id]  # one attempt
    store.close()


def test_a_baseline_with_a_different_hash_is_reported_as_different(tmp_path, db_path):
    store, path, record = registered_without_baseline(db_path, tmp_path)
    store.add_initial_baseline(record.id, hash_file(path))  # someone else's baseline, for the old content
    path.write_bytes(b"changed content")
    reply = CommandExecutor(store, ExecutorHooks(before=raising(StorageError("locked")))).execute(
        1, AddInitialBaseline(record.id, hash_file(path))
    )
    assert reply.settled.state is Settle.DIFFERENT and reply.settled.value.baseline_sha256 != hash_file(path).sha256
    store.close()


def test_an_identical_baseline_that_was_already_there_is_not_claimed_by_this_attempt(tmp_path, db_path, monkeypatch):
    """The same hash is not enough: it must also have been created after this attempt began."""
    store, path, record = registered_without_baseline(db_path, tmp_path)
    store.add_initial_baseline(record.id, hash_file(path))  # there before this attempt
    monkeypatch.setattr(dbthread, "_utc_now", lambda: "2999-01-01T00:00:00+00:00")  # this attempt "begins" later
    reply = CommandExecutor(store, ExecutorHooks(before=raising(StorageError("locked")))).execute(
        1, AddInitialBaseline(record.id, hash_file(path))
    )
    assert reply.settled.state is Settle.DIFFERENT  # same hash and size, but older than the attempt: not claimed
    store.close()


def test_a_baseline_outcome_that_cannot_be_checked_is_unknown(tmp_path, db_path):
    store, path, record = registered_without_baseline(db_path, tmp_path)
    hooks = ExecutorHooks(before=raising(StorageError("locked")), before_settle=raising(StorageError("still locked")))
    reply = CommandExecutor(store, hooks).execute(1, AddInitialBaseline(record.id, hash_file(path)))
    assert reply.settled.state is Settle.UNKNOWN
    store.close()


def test_a_fatal_error_during_a_baseline_write_is_unknown(tmp_path, db_path):
    store, path, record = registered_without_baseline(db_path, tmp_path)
    fatal = sqlite3.DatabaseError("database disk image is malformed")
    executor = CommandExecutor(store, ExecutorHooks(before=raising(fatal)))
    reply = executor.execute(1, AddInitialBaseline(record.id, hash_file(path)))
    assert reply.settled.state is Settle.UNKNOWN and executor.fatal
    store.close()


def test_the_stores_own_nothing_was_recorded_claim_can_be_removed():
    assert without_nothing_recorded(STORE_TEXT) == "The baseline could not be saved: boom"
    assert without_nothing_recorded("Failed. Nothing was recorded.") == "Failed."


# -- what the window reports ------------------------------------------------------------------------------------------------------------


def window_over(app, database):
    window = MainWindow(database=database)
    window.show()
    pump(app, lambda: window._list_loaded)
    return window


def start_baseline(app, window, record, result):
    window._baseline_record = record
    window._persist_baseline(result)
    pump(app, lambda: window._db.pending == 0)


def test_the_window_reports_a_baseline_that_was_not_saved(app, tmp_path, db_path):
    store, path, record = registered_without_baseline(db_path, tmp_path)
    store.close()
    database = start_database(db_path, hooks=ExecutorHooks(before=only_writes(raising(StorageError(STORE_TEXT)))))
    window = window_over(app, database)
    start_baseline(app, window, record, hash_file(path))
    assert "Nothing was recorded" in window._status.text()
    close_window(app, window)


def test_the_window_reports_a_baseline_that_was_saved_although_an_error_followed(app, tmp_path, db_path):
    store, path, record = registered_without_baseline(db_path, tmp_path)
    store.close()
    hooks = ExecutorHooks(after_execute=only_writes(raising(RuntimeError("late"))))
    database = start_database(db_path, hooks=hooks)
    window = window_over(app, database)
    start_baseline(app, window, record, hash_file(path))
    text = window._status.text()
    assert "Baseline created" in text and "the database holds it" in text and "Nothing was recorded" not in text
    close_window(app, window)
    check = Store.open(db_path)
    assert check.get_by_path(path).baseline_sha256 == hash_file(path).sha256  # exactly once
    check.close()


def test_the_window_does_not_claim_a_baseline_it_cannot_show_it_saved(app, tmp_path, db_path):
    store, path, record = registered_without_baseline(db_path, tmp_path)
    store.add_initial_baseline(record.id, hash_file(path))
    store.close()
    path.write_bytes(b"changed content")
    database = start_database(db_path, hooks=ExecutorHooks(before=only_writes(raising(StorageError(STORE_TEXT)))))
    window = window_over(app, database)
    start_baseline(app, window, record, hash_file(path))
    text = window._status.text()
    assert "not reported as created" in text and "Baseline created" not in text and "nothing was recorded" not in text.lower()
    close_window(app, window)


def test_the_window_says_it_is_not_known_when_the_baseline_outcome_is_unknown(app, tmp_path, db_path):
    store, path, record = registered_without_baseline(db_path, tmp_path)
    store.close()
    hooks = ExecutorHooks(before=only_writes(raising(StorageError(STORE_TEXT))), before_settle=raising(StorageError("cannot ask")))
    database = start_database(db_path, hooks=hooks)
    window = window_over(app, database)
    start_baseline(app, window, record, hash_file(path))
    text = window._status.text()
    assert "not known whether the baseline was saved" in text and "nothing was recorded" not in text.lower()
    close_window(app, window)


def register_through_window(app, window, path):
    window._persist_registration(hash_file(path))
    pump(app, lambda: window._db.pending == 0)


def test_the_window_reports_a_registration_that_was_not_saved(app, tmp_path, db_path):
    Store.open(db_path).close()
    database = start_database(db_path, hooks=ExecutorHooks(before=only_writes(raising(StorageError("The registration could not be saved (nothing was recorded): x")))))
    window = window_over(app, database)
    register_through_window(app, window, make_file(tmp_path))
    assert "Registration failed" in window._status.text() and "Nothing was recorded" in window._status.text()
    close_window(app, window)


def test_the_window_reports_a_registration_that_was_saved_although_an_error_followed(app, tmp_path, db_path):
    Store.open(db_path).close()
    hooks = ExecutorHooks(after_execute=only_writes(raising(RuntimeError("late"))))
    database = start_database(db_path, hooks=hooks)
    window = window_over(app, database)
    path = make_file(tmp_path)
    register_through_window(app, window, path)
    text = window._status.text()
    assert text.startswith("Registered.") and "the database holds it" in text
    close_window(app, window)
    check = Store.open(db_path)
    assert [r.file_name for r in check.list_registered()] == ["a.bin"]  # once
    check.close()


def test_the_window_does_not_claim_a_registration_that_differs_from_this_attempt(app, tmp_path, db_path):
    store = Store.open(db_path)
    path = make_file(tmp_path)
    store.add_registration(hash_file(path))
    store.close()
    path.write_bytes(b"changed content")
    database = start_database(db_path, hooks=ExecutorHooks(before=only_writes(raising(StorageError("locked (nothing was recorded)")))))
    window = window_over(app, database)
    register_through_window(app, window, path)
    text = window._status.text()
    assert "different registration" in text and "nothing was recorded" not in text.lower()
    close_window(app, window)


def test_the_window_says_it_is_not_known_when_the_registration_outcome_is_unknown(app, tmp_path, db_path):
    Store.open(db_path).close()
    hooks = ExecutorHooks(
        before=only_writes(raising(StorageError("The registration could not be saved (nothing was recorded): x"))),
        before_settle=raising(StorageError("cannot ask")),
    )
    database = start_database(db_path, hooks=hooks)
    window = window_over(app, database)
    register_through_window(app, window, make_file(tmp_path))
    text = window._status.text()
    assert "not known whether the registration was saved" in text and "nothing was recorded" not in text.lower()
    close_window(app, window)


# -- refusals never overtake an earlier outstanding reply -------------------------------------------------------------------------------


class Gate:
    def __init__(self, *command_types):
        self.types = command_types
        self.entered = threading.Event()
        self.release = threading.Event()
        self.count = 0

    def __call__(self, command):
        if isinstance(command, self.types) and self.count == 0:
            self.count += 1
            self.entered.set()
            assert self.release.wait(30), "the test never released the gate"


def settle_events(app, seconds=0.15):
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)


def test_a_shutdown_refusal_is_not_delivered_before_the_earlier_write_that_is_still_running(app, started, tmp_path):
    gate = Gate(AddRegistration)
    database = started(hooks=ExecutorHooks(before=gate))
    order = []
    database.submit(AddRegistration(hash_file(make_file(tmp_path))), lambda r: order.append(("write", r.ok)))
    assert gate.entered.wait(10)  # the write is running and held
    database.begin_shutdown()
    database.submit(ListRegistered(), lambda r: order.append(("refused", r.error.kind)))  # refused at once, on the UI thread
    settle_events(app)  # long enough for the refusal to have been delivered, were it allowed to overtake
    assert order == [] and database.pending == 2
    gate.release.set()
    pump(app, lambda: len(order) == 2)
    assert order == [("write", True), ("refused", ErrorKind.SHUTDOWN)]
    assert database.pending == 0


def test_an_unavailable_refusal_is_not_delivered_before_earlier_replies(app, started, tmp_path):
    gate = Gate(AddRegistration)
    database = started(hooks=ExecutorHooks(before=gate))
    fatal = sqlite3.DatabaseError("database disk image is malformed")
    state = {"first": True}

    def after_gate(command):  # the held write then fails fatally
        gate(command)
        if isinstance(command, AddRegistration) and state.pop("first", False):
            raise fatal

    database._executor.hooks.before = after_gate
    order = []
    database.submit(AddRegistration(hash_file(make_file(tmp_path))), lambda r: order.append(("write", r.error.kind)))
    assert gate.entered.wait(10)
    database.begin_shutdown()
    database.submit(ListRegistered(), lambda r: order.append(("late", r.error.kind)))  # refused while the write is outstanding
    settle_events(app)
    assert order == []
    gate.release.set()
    pump(app, lambda: len(order) == 2)
    assert [name for name, _ in order] == ["write", "late"]


def test_replies_still_arrive_in_submission_order_when_refusals_are_mixed_in(app, started, tmp_path):
    database = started()
    order = []
    ids = [database.submit(ListRegistered(), lambda r: order.append(r.request_id)) for _ in range(3)]
    database.begin_shutdown()
    ids += [database.submit(ListRegistered(), lambda r: order.append(r.request_id)) for _ in range(2)]
    pump(app, lambda: len(order) == 5)
    assert order == ids


# -- a start that times out ---------------------------------------------------------------------------------------------------------------


def test_a_start_that_times_out_leaves_no_thread_that_later_opens_a_connection(app, tmp_path, db_path, monkeypatch):
    Store.open(db_path).close()
    real_open = Store.open
    release = threading.Event()
    opened = []

    def slow_open(cls_or_path, *args):
        path = args[0] if args else cls_or_path
        if threading.current_thread() is not threading.main_thread():
            assert release.wait(30)  # the database thread is stuck opening
        store = real_open(path)
        opened.append(store)
        return store

    monkeypatch.setattr(dbthread.Store, "open", classmethod(slow_open))
    monkeypatch.setattr(dbthread, "START_ABANDON_GRACE_SECONDS", 0.05)
    monkeypatch.setattr(dbthread, "_ABANDONED_THREADS", [])
    database = Database(db_path, allow_blocking=True)
    with pytest.raises(StorageError, match="in time"):
        database.start(timeout=0.2)
    assert database.state is DbState.FAILED
    assert database._thread.isRunning()  # still stuck inside the open ...
    assert database._thread in dbthread._ABANDONED_THREADS  # ... and kept alive, not destroyed while running

    release.set()  # the open now finishes
    assert database._thread.wait(10000)  # and the thread leaves by itself
    assert database._executor is None  # it never served anything
    assert len(opened) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        opened[0]._conn.execute("SELECT 1")  # the connection it opened was closed again, not kept

    refused = []
    database.submit(ListRegistered(), refused.append)
    pump(app, lambda: refused)
    assert refused[0].error.kind is ErrorKind.UNAVAILABLE  # a failed start accepts nothing


def test_a_start_that_is_ready_just_in_time_is_not_treated_as_a_timeout(app, db_path):
    Store.open(db_path).close()
    database = Database(db_path, allow_blocking=True)
    try:
        database.start(timeout=30)
        assert database.state is DbState.RUNNING and not database._abandoned.is_set()
    finally:
        stop_database(app, database)


# -- shutdown after the thread has failed --------------------------------------------------------------------------------------------------


def test_shutdown_after_the_thread_has_failed_refuses_everything_and_still_stops_cleanly(app, started, tmp_path):
    fatal = sqlite3.DatabaseError("database disk image is malformed")
    database = started(hooks=ExecutorHooks(before=lambda command: (_ for _ in ()).throw(fatal) if isinstance(command, AddRegistration) else None))
    replies = []
    database.submit(AddRegistration(hash_file(make_file(tmp_path))), replies.append)
    pump(app, lambda: replies and database.state is DbState.FAILED)
    store = database._executor._store
    stopped = []
    database.stopped.connect(lambda: stopped.append(True))

    database.begin_shutdown()
    assert database.state is DbState.FAILED  # failure is not hidden by the shutdown
    late = []
    database.submit(EndVerification(None, "cancelled"), late.append, must_run=True)  # even a must-run command: nothing can run
    database.submit(ListRegistered(), late.append)
    database.finish_when_idle()
    pump(app, lambda: database.state is DbState.STOPPED)

    assert [r.error.kind for r in late] == [ErrorKind.UNAVAILABLE, ErrorKind.UNAVAILABLE]  # answered, not executed, not "shutdown"
    assert stopped == [True] and not database._thread.isRunning()
    with pytest.raises(sqlite3.ProgrammingError):
        store._conn.execute("SELECT 1")  # the connection was closed by the thread that owns it
    assert database.pending == 0


# -- identical content written by ANOTHER instance is never claimed as this attempt's ------------------------------------------------------


def test_an_identical_baseline_written_by_another_instance_meanwhile_is_unknown(tmp_path, db_path):
    store, path, record = registered_without_baseline(db_path, tmp_path)
    other = Store.open(db_path)  # "another instance": a second connection to the same file

    def other_instance_wins_then_this_write_fails(command):
        other.add_initial_baseline(record.id, hash_file(path))  # identical hash and size, same second
        raise StorageError("The baseline could not be saved: locked")

    executor = CommandExecutor(store, ExecutorHooks(before=other_instance_wins_then_this_write_fails))
    reply = executor.execute(1, AddInitialBaseline(record.id, hash_file(path)))
    assert reply.settled.state is Settle.UNKNOWN  # the content matches, but it cannot be shown to be this attempt's
    other.close()
    store.close()


def test_an_identical_registration_written_by_another_instance_meanwhile_is_unknown(tmp_path, db_path):
    store = Store.open(db_path)
    other = Store.open(db_path)
    path = make_file(tmp_path)

    def other_instance_wins_then_this_write_fails(command):
        other.add_registration(hash_file(path))
        raise StorageError("locked")

    reply = CommandExecutor(store, ExecutorHooks(before=other_instance_wins_then_this_write_fails)).execute(
        1, AddRegistration(hash_file(path))
    )
    assert reply.settled.state is Settle.UNKNOWN
    other.close()
    store.close()


def test_this_attempts_own_commit_is_still_saved_when_nobody_else_wrote(tmp_path, db_path):
    store, path, record = registered_without_baseline(db_path, tmp_path)
    hooks = ExecutorHooks(after_execute=raising(RuntimeError("after the commit")))
    reply = CommandExecutor(store, hooks).execute(1, AddInitialBaseline(record.id, hash_file(path)))
    assert reply.settled.state is Settle.SAVED  # an unrelated earlier commit by another connection does not matter
    store.close()


def test_an_unrelated_commit_by_another_instance_makes_a_match_unknown_not_saved(tmp_path, db_path):
    """Conservative by design: any commit by another connection in the window means this attempt cannot be proven."""
    store = Store.open(db_path)
    other = Store.open(db_path)
    path = make_file(tmp_path)
    unrelated = make_file(tmp_path, "unrelated.bin", b"zzz")

    def after(command, value):
        other.add_registration(hash_file(unrelated))  # a different file, written by someone else
        raise RuntimeError("after the commit")

    reply = CommandExecutor(store, ExecutorHooks(after_execute=after)).execute(1, AddRegistration(hash_file(path)))
    assert reply.settled.state is Settle.UNKNOWN
    other.close()
    store.close()


# -- a persistent disk I/O error: the reconciliation read fails too ------------------------------------------------------------------------


def test_a_persistent_disk_io_error_leaves_the_outcome_unknown_with_no_retry_and_a_running_thread(app, started, tmp_path):
    database = started()
    store = database._executor._store
    writes, reads = [], []
    io_error = StorageError("Could not read the Hash-Helper database: disk I/O error")

    def failing_write(result):
        writes.append(result)
        raise StorageError("The registration could not be saved (nothing was recorded): disk I/O error")

    def failing_read(path):
        reads.append(path)
        raise io_error

    store.add_registration, store.get_by_path = failing_write, failing_read  # the disk keeps failing, for the write AND the check
    replies = []
    database.submit(AddRegistration(hash_file(make_file(tmp_path))), replies.append)
    pump(app, lambda: replies)
    assert replies[0].settled.state is Settle.UNKNOWN and replies[0].settle_state() == (Settle.UNKNOWN, None)
    assert len(writes) == 1 and len(reads) == 1  # one write attempt, one check, no retry of either
    assert database.state is DbState.RUNNING  # a bare I/O error is not a broken connection

    del store.add_registration, store.get_by_path  # the disk recovers: the thread carries on
    after = []
    database.submit(ListRegistered(), after.append)
    pump(app, lambda: after)
    assert after[0].ok and after[0].value == []  # and nothing was recorded behind anyone's back
