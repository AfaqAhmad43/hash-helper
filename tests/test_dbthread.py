"""The database thread: command execution, ordering, exclusive ownership, settle-after-failure, failure and shutdown.

Everything here uses disposable databases in tmp_path and synthetic files. Fault injection and gates go through
``ExecutorHooks`` (they run on the database thread), so every scenario is deterministic: nothing depends on timing
beyond bounded waits for an explicit event.
"""

import sqlite3
import threading
import time

import pytest
from PySide6.QtWidgets import QApplication

import hash_helper.dbthread as dbthread
from db_support import pump, start_database, stop_database
from hash_helper.dbcommands import (
    AddInitialBaseline,
    AddRegistration,
    AddRegistrationWithoutBaseline,
    BeginMultiVerification,
    BeginVerification,
    DbError,
    EndVerification,
    ErrorKind,
    FindResult,
    GetByPath,
    ListRegistered,
    ListRuns,
    LoadedList,
    LoadList,
    Overview,
    Recorded,
    RecordResult,
    RunDetail,
    Settle,
)
from hash_helper.dbthread import CommandExecutor, Database, DbState, ExecutorHooks, InlineDatabase, as_database, is_fatal
from hash_helper.hashing import hash_file
from hash_helper.storage import (
    END_COMPLETED,
    OUTCOME_MATCH,
    AlreadyRegisteredError,
    BaselineExistsError,
    StorageError,
    Store,
)


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "t.db"


@pytest.fixture
def started(app, db_path):
    """Start databases over db_path (a real database thread) and stop them all afterwards."""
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


def ask(database, command):
    """Submit and wait for the reply (tests only)."""
    return database.submit_and_wait(command)


class Gate:
    """Blocks the database thread in ``before`` for commands of the given types, until released (a deterministic slow disk)."""

    def __init__(self, *command_types, once=True):
        self.types = command_types
        self.entered = threading.Event()
        self.release = threading.Event()
        self.once = once
        self.count = 0

    def __call__(self, command):
        if isinstance(command, self.types) and (not self.once or self.count == 0):
            self.count += 1
            self.entered.set()
            assert self.release.wait(30), "the test never released the gate"


# -- 1. every command is one unchanged Store call ---------------------------------------------------------------------------------


def test_each_command_is_answered_by_the_store_method_of_the_same_name(tmp_path, db_path):
    store = Store.open(db_path)
    executor = CommandExecutor(store)
    path = make_file(tmp_path)
    result = hash_file(path)

    reply = executor.execute(1, AddRegistration(result))
    assert reply.ok and reply.request_id == 1 and reply.value == store.get_by_path(path)
    record = reply.value
    assert executor.execute(2, GetByPath(str(path))).value == record
    assert executor.execute(3, ListRegistered()).value == [record]
    loaded = executor.execute(4, LoadList()).value
    assert isinstance(loaded, LoadedList) and loaded.records == [record] and loaded.history_problem is None
    assert executor.execute(5, Overview()).value == store.verification_overview()

    run = executor.execute(6, BeginVerification(record.id, record.baseline_sha256)).value
    recorded = executor.execute(7, RecordResult(run, OUTCOME_MATCH, current_sha256=result.sha256, current_size=result.size)).value
    assert isinstance(recorded, Recorded) and recorded.stored.outcome == OUTCOME_MATCH
    assert recorded.history == store.verification_overview([record.id])[record.id]
    assert executor.execute(8, FindResult(run)).value == recorded.stored
    runs = executor.execute(9, ListRuns()).value
    assert [r.run_id for r in runs] == [run.run_id] and runs[0].state == END_COMPLETED
    assert executor.execute(10, RunDetail(run.run_id)).value == store.verification_run_detail(run.run_id)

    start = executor.execute(11, BeginMultiVerification((record.id,))).value
    assert start.run_id is not None and [t.record.id for t in start.targets] == [record.id]
    assert executor.execute(12, EndVerification(start.targets[0].run, "cancelled")).ok

    other = make_file(tmp_path, "b.bin", b"zz")
    nob = executor.execute(13, AddRegistrationWithoutBaseline(str(other), 2)).value
    assert nob.baseline_sha256 is None
    with_baseline = executor.execute(14, AddInitialBaseline(nob.id, hash_file(other))).value
    assert with_baseline.baseline_sha256 == hash_file(other).sha256
    store.close()


def test_domain_errors_cross_as_data_and_come_back_as_the_same_exception_classes(tmp_path, db_path):
    store = Store.open(db_path)
    executor = CommandExecutor(store)
    path = make_file(tmp_path)
    record = executor.execute(1, AddRegistration(hash_file(path))).value

    again = executor.execute(2, AddRegistration(hash_file(path)))
    assert not again.ok and again.error.kind is ErrorKind.ALREADY_REGISTERED and again.settled is None  # final, not settled
    assert type(again.error.to_exception()) is AlreadyRegisteredError

    baseline = executor.execute(3, AddInitialBaseline(record.id, hash_file(path)))
    assert baseline.error.kind is ErrorKind.BASELINE_EXISTS
    assert type(baseline.error.to_exception()) is BaselineExistsError

    assert type(DbError.from_exception(StorageError("x")).to_exception()) is StorageError
    assert DbError.from_exception(RuntimeError("boom")).kind is ErrorKind.UNEXPECTED
    store.close()


# -- 2. settle after a failed write: ask the database what it holds, on the same thread, never retry ---------------------------------


def raising(exc):
    def hook(*_):
        raise exc

    return hook


def test_an_error_after_the_commit_is_settled_as_saved_and_nothing_is_retried(tmp_path, db_path):
    store = Store.open(db_path)
    calls = []
    hooks = ExecutorHooks(after_execute=lambda command, value: (_ for _ in ()).throw(RuntimeError("after the commit")))
    executor = CommandExecutor(store, hooks)
    path = make_file(tmp_path)
    original = store.add_registration
    store.add_registration = lambda result: calls.append(result) or original(result)

    reply = executor.execute(1, AddRegistration(hash_file(path)))
    assert not reply.ok and reply.error.kind is ErrorKind.UNEXPECTED
    assert reply.settled.state is Settle.SAVED and reply.settled.value == store.get_by_path(path)
    assert len(calls) == 1  # one attempt, never retried
    assert len(store.list_registered()) == 1  # and never duplicated or undone
    store.close()


def test_an_error_before_the_write_is_settled_as_not_saved(tmp_path, db_path):
    store = Store.open(db_path)
    executor = CommandExecutor(store, ExecutorHooks(before=raising(StorageError("disk full"))))
    reply = executor.execute(1, AddRegistration(hash_file(make_file(tmp_path))))
    assert reply.error.kind is ErrorKind.STORAGE and reply.settled.state is Settle.NOT_SAVED
    assert store.list_registered() == []
    store.close()


def test_a_registration_by_someone_else_is_reported_as_different(tmp_path, db_path):
    store = Store.open(db_path)
    path = make_file(tmp_path)
    store.add_registration(hash_file(path))  # already registered with this content
    path.write_bytes(b"other content")
    executor = CommandExecutor(store, ExecutorHooks(before=raising(StorageError("locked"))))
    reply = executor.execute(1, AddRegistration(hash_file(path)))
    assert reply.settled.state is Settle.DIFFERENT and reply.settled.value is not None
    store.close()


def test_when_the_settle_read_itself_fails_nothing_is_claimed(tmp_path, db_path):
    store = Store.open(db_path)
    executor = CommandExecutor(
        store, ExecutorHooks(before=raising(StorageError("locked")), before_settle=raising(StorageError("still locked")))
    )
    reply = executor.execute(1, AddRegistration(hash_file(make_file(tmp_path))))
    assert reply.settled.state is Settle.UNKNOWN
    store.close()


def test_a_result_that_was_committed_is_found_by_its_run(tmp_path, db_path):
    store = Store.open(db_path)
    path = make_file(tmp_path)
    record = store.add_registration(hash_file(path))
    run = store.begin_verification(record.id, record.baseline_sha256)
    hooks = ExecutorHooks(after_execute=lambda command, value: (_ for _ in ()).throw(RuntimeError("late")))
    reply = CommandExecutor(store, hooks).execute(1, RecordResult(run, OUTCOME_MATCH, current_sha256=record.baseline_sha256, current_size=3))
    assert reply.settled.state is Settle.SAVED and reply.settled.value.outcome == OUTCOME_MATCH

    run2 = store.begin_verification(record.id, record.baseline_sha256)
    reply = CommandExecutor(store, ExecutorHooks(before=raising(StorageError("x")))).execute(2, RecordResult(run2, OUTCOME_MATCH))
    assert reply.settled.state is Settle.NOT_SAVED
    store.close()


# -- 3. one thread, one connection ------------------------------------------------------------------------------------------------


def test_the_connection_belongs_to_the_database_thread_alone(app, started, tmp_path):
    database = started()
    ask(database, AddRegistration(hash_file(make_file(tmp_path))))
    connection = database._executor._store._conn
    with pytest.raises(sqlite3.ProgrammingError):  # SQLite itself refuses any use from another thread
        connection.execute("SELECT 1")
    assert ask(database, ListRegistered()).ok  # while the owner thread uses it freely


def test_the_application_has_no_ui_thread_connection_after_startup(started, db_path):
    database = started()
    thread_ids = set()
    database._executor.hooks.before = lambda command: thread_ids.add(threading.get_ident())
    ask(database, ListRegistered())
    ask(database, LoadList())
    assert thread_ids and threading.get_ident() not in thread_ids


# -- 4. ordering and delivery -----------------------------------------------------------------------------------------------------


def test_commands_run_in_submission_order_and_a_read_sees_the_write_before_it(app, started, tmp_path):
    database = started()
    path = make_file(tmp_path)
    order = []
    database.submit(ListRegistered(), lambda r: order.append(("before", r.value)))
    database.submit(AddRegistration(hash_file(path)), lambda r: order.append(("write", r.value)))
    database.submit(GetByPath(str(path)), lambda r: order.append(("after", r.value)))
    database.submit(ListRegistered(), lambda r: order.append(("list", r.value)))
    pump(app, lambda: len(order) == 4)
    assert [name for name, _ in order] == ["before", "write", "after", "list"]
    assert order[0][1] == [] and order[2][1] == order[1][1] and order[3][1] == [order[1][1]]


def test_every_command_gets_exactly_one_reply_on_the_ui_thread(app, started, tmp_path):
    database = started()
    seen, threads = [], set()

    def on_reply(reply):
        seen.append(reply.request_id)
        threads.add(threading.get_ident())

    ids = [database.submit(ListRegistered(), on_reply) for _ in range(25)]
    pump(app, lambda: len(seen) >= 25)
    app.processEvents()
    assert seen == ids and threads == {threading.get_ident()}
    assert database.pending == 0


def test_submit_returns_at_once_while_the_disk_is_busy(app, started, tmp_path):
    gate = Gate(AddRegistration)
    database = started(hooks=ExecutorHooks(before=gate))
    replies = []
    began = time.monotonic()
    database.submit(AddRegistration(hash_file(make_file(tmp_path))), replies.append)
    database.submit(ListRegistered(), replies.append)
    assert time.monotonic() - began < 0.05  # the UI never waits for the database
    assert gate.entered.wait(10)
    app.processEvents()
    assert replies == [] and database.pending == 2  # nothing is answered while the write is still running
    gate.release.set()
    pump(app, lambda: len(replies) == 2)
    assert replies[0].ok and replies[1].value == [replies[0].value]


# -- 5. failure of the database thread --------------------------------------------------------------------------------------------


def test_a_fatal_connection_error_fails_the_thread_and_nothing_is_reopened(app, started, tmp_path):
    fatal = sqlite3.DatabaseError("database disk image is malformed")
    database = started(hooks=ExecutorHooks(before=lambda command: (_ for _ in ()).throw(fatal) if isinstance(command, AddRegistration) else None))
    failures = []
    database.failed.connect(failures.append)
    replies = []
    database.submit(AddRegistration(hash_file(make_file(tmp_path))), replies.append)
    pump(app, lambda: replies and database.state is DbState.FAILED)
    assert replies[0].settled.state is Settle.UNKNOWN  # a broken connection is not asked, and nothing is claimed
    assert len(failures) == 1 and "restart" in failures[0].lower()

    late = []
    database.submit(ListRegistered(), late.append)  # answered at once as unavailable, without touching the database
    pump(app, lambda: late)
    assert late[0].error.kind is ErrorKind.UNAVAILABLE


def test_is_fatal_only_for_a_broken_connection():
    assert is_fatal(sqlite3.DatabaseError("database disk image is malformed"))
    assert is_fatal(sqlite3.ProgrammingError("Cannot operate on a closed database."))
    assert not is_fatal(sqlite3.OperationalError("database is locked"))
    assert not is_fatal(sqlite3.OperationalError("disk I/O error"))  # may be transient: the settle read decides
    assert not is_fatal(StorageError("x"))


def test_starting_over_something_that_is_not_a_database_is_refused(app, tmp_path):
    junk = tmp_path / "junk.db"
    junk.write_bytes(b"this is not an sqlite database " * 20)
    database = Database(junk, allow_blocking=True)
    with pytest.raises(StorageError):
        database.start()
    assert database.state is DbState.FAILED
    assert junk.read_bytes().startswith(b"this is not")  # and the file was not touched


def test_blocking_waits_are_refused_outside_tests(app, db_path):
    Store.open(db_path).close()
    database = Database(db_path)
    database.start()
    try:
        with pytest.raises(RuntimeError):
            database.submit_and_wait(ListRegistered())
    finally:
        stop_database(app, database)


# -- 6. shutdown ------------------------------------------------------------------------------------------------------------------


def test_shutdown_lets_the_write_in_flight_and_queued_writes_finish_and_answers_queued_reads(app, started, tmp_path, db_path):
    gate = Gate(AddRegistration)
    database = started(hooks=ExecutorHooks(before=gate))
    first, second = make_file(tmp_path, "one.bin", b"1"), make_file(tmp_path, "two.bin", b"2")
    replies = {}
    database.submit(AddRegistration(hash_file(first)), lambda r: replies.setdefault("first", r))
    assert gate.entered.wait(10)  # the first write is running (and held) on the database thread
    database.submit(ListRegistered(), lambda r: replies.setdefault("queued read", r))
    database.submit(AddRegistration(hash_file(second)), lambda r: replies.setdefault("queued write", r))

    stopped = []
    database.stopped.connect(lambda: stopped.append(True))
    database.begin_shutdown()
    database.submit(ListRegistered(), lambda r: replies.setdefault("new read", r))  # no longer accepted
    database.submit(EndVerification(None, "cancelled"), lambda r: replies.setdefault("must run", r), must_run=True)
    database.finish_when_idle()
    for _ in range(50):
        app.processEvents()
        time.sleep(0.002)
    assert "new read" not in replies  # the refusal waits its turn behind the earlier write that is still running
    assert database.state is DbState.SHUTTING_DOWN and not stopped  # never stops while a write may be running

    gate.release.set()
    pump(app, lambda: database.state is DbState.STOPPED)
    assert replies["new read"].error.kind is ErrorKind.SHUTDOWN
    assert stopped == [True]
    assert replies["first"].ok and replies["queued write"].ok  # writes always run to their end
    assert replies["queued read"].error.kind is ErrorKind.SHUTDOWN  # a read that had not started is not run
    assert "must run" in replies  # accepted while shutting down (whatever its own result)

    check = Store.open(db_path)
    assert sorted(r.file_name for r in check.list_registered()) == ["one.bin", "two.bin"]
    check.close()


def test_a_slow_shutdown_warns_once_and_is_never_forced(app, started, tmp_path, monkeypatch):
    monkeypatch.setattr(dbthread, "SHUTDOWN_WARNING_SECONDS", 0.1)
    gate = Gate(AddRegistration)
    database = started(hooks=ExecutorHooks(before=gate))
    warnings = []
    database.shutdownWarning.connect(warnings.append)
    replies = []
    database.submit(AddRegistration(hash_file(make_file(tmp_path))), replies.append)
    assert gate.entered.wait(10)
    database.begin_shutdown()
    database.finish_when_idle()
    pump(app, lambda: warnings)
    time.sleep(0.3)
    app.processEvents()
    assert len(warnings) == 1  # shown once
    assert database.state is DbState.SHUTTING_DOWN and database._thread.isRunning()  # and the thread was not forced
    gate.release.set()
    pump(app, lambda: database.state is DbState.STOPPED)
    assert replies[0].ok
    assert len(warnings) == 1


def test_shutdown_when_nothing_is_pending_stops_the_thread_cleanly(app, started):
    database = started()
    ask(database, ListRegistered())
    stop_database(app, database)
    assert database.state is DbState.STOPPED and not database._thread.isRunning()


# -- 7. inline adapter and coercion ------------------------------------------------------------------------------------------------


def test_the_inline_adapter_answers_before_submit_returns(app, db_path, tmp_path):
    store = Store.open(db_path)
    database = as_database(store)
    assert isinstance(database, InlineDatabase) and as_database(database) is database and as_database(None) is None
    got = []
    database.submit(AddRegistration(hash_file(make_file(tmp_path))), got.append)
    assert len(got) == 1 and got[0].ok  # synchronous: code written for async replies also works inline
    with pytest.raises(TypeError):
        as_database(object())
    store.close()


def test_the_inline_adapter_uses_the_same_executor_and_settle_rules(app, db_path, tmp_path):
    store = Store.open(db_path)
    database = InlineDatabase(store, hooks=dbthread.ExecutorHooks(before=raising(StorageError("nope"))))
    reply = database.submit_and_wait(AddRegistration(hash_file(make_file(tmp_path))))
    assert reply.settled.state is Settle.NOT_SAVED
    store.close()
