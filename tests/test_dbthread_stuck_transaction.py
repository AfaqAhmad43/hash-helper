"""D4: a failed COMMIT followed by a failed ROLLBACK leaves the connection inside the failed transaction.

Such a connection must be treated as broken: its reads show uncommitted rows (a settle read would wrongly say "saved") and
its later writes cannot start. Faults are injected by wrapping the real connection (a simulated disk I/O failure); disposable
databases and synthetic files only.
"""

import sqlite3

import pytest
from PySide6.QtWidgets import QApplication

from db_support import pump, start_database, stop_database
from hash_helper.dbcommands import AddInitialBaseline, AddRegistration, ErrorKind, ListRegistered, RecordResult, Settle
from hash_helper.dbthread import CommandExecutor, DbState
from hash_helper.hashing import hash_file
from hash_helper.storage import OUTCOME_MATCH, Store


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "d4.db"


class FaultyConnection:
    """Delegates to the real connection; COMMIT and/or ROLLBACK can be made to fail."""

    def __init__(self, real):
        self._real = real
        self.fail_commit = False
        self.fail_rollback = False

    def execute(self, sql, *args):
        statement = sql.strip().upper()
        if statement == "COMMIT" and self.fail_commit:
            raise sqlite3.OperationalError("disk I/O error (simulated COMMIT)")
        if statement == "ROLLBACK" and self.fail_rollback:
            raise sqlite3.OperationalError("disk I/O error (simulated ROLLBACK)")
        return self._real.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._real, name)


def make_file(tmp_path, name, data):
    path = tmp_path / name
    path.write_bytes(data)
    return path


def on_disk(db_path):
    store = Store.open(db_path)
    try:
        return sorted(r.file_name for r in store.list_registered())
    finally:
        store.close()


def test_a_failed_commit_with_a_working_rollback_is_an_ordinary_failure(tmp_path, db_path):
    store = Store.open(db_path)
    faulty = FaultyConnection(store._conn)
    store._conn = faulty
    executor = CommandExecutor(store)
    faulty.fail_commit = True
    reply = executor.execute(1, AddRegistration(hash_file(make_file(tmp_path, "one.bin", b"1"))))
    assert reply.settled.state is Settle.NOT_SAVED and not executor.fatal  # unchanged behaviour
    faulty.fail_commit = False
    assert executor.execute(2, AddRegistration(hash_file(make_file(tmp_path, "two.bin", b"2")))).ok
    store.close()
    assert on_disk(db_path) == ["two.bin"]


def test_a_failed_rollback_makes_the_connection_broken_and_never_reports_saved(tmp_path, db_path):
    store = Store.open(db_path)
    faulty = FaultyConnection(store._conn)
    store._conn = faulty
    executor = CommandExecutor(store)
    faulty.fail_commit = faulty.fail_rollback = True
    reply = executor.execute(1, AddRegistration(hash_file(make_file(tmp_path, "one.bin", b"1"))))
    assert store._conn._real.in_transaction  # the situation under test: still inside the failed transaction
    assert executor.fatal  # treated as a broken connection
    assert reply.settled.state is Settle.UNKNOWN  # NOT "saved": the uncommitted row was never read back
    store._conn._real.close()  # what shutdown does: closing discards the transaction
    assert on_disk(db_path) == []  # nothing was ever committed


def test_a_failed_rollback_during_a_baseline_write_is_unknown_too(tmp_path, db_path):
    store = Store.open(db_path)
    path = make_file(tmp_path, "one.bin", b"1")
    record = store.add_registration_without_baseline(str(path), 1)
    faulty = FaultyConnection(store._conn)
    store._conn = faulty
    executor = CommandExecutor(store)
    faulty.fail_commit = faulty.fail_rollback = True
    reply = executor.execute(1, AddInitialBaseline(record.id, hash_file(path)))
    assert executor.fatal and reply.settled.state is Settle.UNKNOWN
    faulty._real.close()
    check = Store.open(db_path)
    assert check.get_by_path(path).baseline_sha256 is None  # no baseline on disk
    check.close()


def test_a_failed_rollback_during_a_result_save_is_unknown_too(tmp_path, db_path):
    store = Store.open(db_path)
    path = make_file(tmp_path, "one.bin", b"1")
    record = store.add_registration(hash_file(path))
    run = store.begin_verification(record.id, record.baseline_sha256)
    faulty = FaultyConnection(store._conn)
    store._conn = faulty
    executor = CommandExecutor(store)
    faulty.fail_commit = faulty.fail_rollback = True
    reply = executor.execute(1, RecordResult(run, OUTCOME_MATCH, current_sha256=record.baseline_sha256, current_size=1))
    assert executor.fatal and reply.settled.state is Settle.UNKNOWN
    faulty._real.close()
    check = Store.open(db_path)
    assert check.find_result(run) is None  # nothing was committed
    check.close()


def test_through_the_database_thread_a_failed_rollback_fails_the_thread_and_nothing_phantom_survives(app, tmp_path, db_path):
    database = start_database(db_path)
    try:
        faulty = FaultyConnection(database._executor._store._conn)
        database._executor._store._conn = faulty  # swapped while the thread is idle
        failures = []
        database.failed.connect(failures.append)
        faulty.fail_commit = faulty.fail_rollback = True
        replies = []
        database.submit(AddRegistration(hash_file(make_file(tmp_path, "one.bin", b"1"))), replies.append)
        pump(app, lambda: replies and database.state is DbState.FAILED)
        assert replies[0].settled.state is Settle.UNKNOWN and replies[0].settle_state() == (Settle.UNKNOWN, None)
        assert len(failures) == 1 and "restart" in failures[0].lower()

        faulty.fail_commit = faulty.fail_rollback = False  # even if the disk recovers, the connection is not trusted again
        later = []
        database.submit(ListRegistered(), later.append)  # would have shown the phantom row
        database.submit(AddRegistration(hash_file(make_file(tmp_path, "two.bin", b"2"))), later.append)
        pump(app, lambda: len(later) == 2)
        assert [r.error.kind for r in later] == [ErrorKind.UNAVAILABLE, ErrorKind.UNAVAILABLE]
    finally:
        stop_database(app, database)
    assert database.state is DbState.STOPPED
    assert on_disk(db_path) == []  # the file is consistent and holds nothing from the failed write


# -- the connection's state cannot be read ---------------------------------------------------------------------------------------------


class UnreadableState(FaultyConnection):
    """Once armed, reading ``in_transaction`` raises (the connection can no longer say what state it is in)."""

    unreadable = False

    @property
    def in_transaction(self):
        if self.unreadable:
            raise RuntimeError("cannot read the connection state")
        return self._real.in_transaction


def failing_write_with_unreadable_state(store, connection, reads):
    """Make the registration fail (after the store's own transaction handling) with the connection state unreadable, and
    count reconciliation reads."""

    def failing_write(result):
        connection.unreadable = True
        raise StorageError("The registration could not be saved: simulated")

    original_get = store.get_by_path
    store.add_registration = failing_write
    store.get_by_path = lambda path: reads.append(path) or original_get(path)


def test_a_connection_whose_state_cannot_be_read_is_untrusted_and_is_not_asked(tmp_path, db_path):
    store = Store.open(db_path)
    connection = UnreadableState(store._conn)
    store._conn = connection
    reads = []
    failing_write_with_unreadable_state(store, connection, reads)
    executor = CommandExecutor(store)
    reply = executor.execute(1, AddRegistration(hash_file(make_file(tmp_path, "one.bin", b"1"))))
    assert executor.fatal  # untrusted, like any broken connection
    assert reads == []  # the reconciliation read was skipped
    assert reply.settled.state is Settle.UNKNOWN
    connection._real.close()


def test_through_the_database_thread_an_unreadable_connection_state_fails_the_thread(app, tmp_path, db_path):
    database = start_database(db_path)
    try:
        store = database._executor._store
        connection = UnreadableState(store._conn)
        store._conn = connection  # swapped while the thread is idle
        reads = []
        failing_write_with_unreadable_state(store, connection, reads)
        failures, replies = [], []
        database.failed.connect(failures.append)
        database.submit(AddRegistration(hash_file(make_file(tmp_path, "one.bin", b"1"))), replies.append)
        pump(app, lambda: replies and database.state is DbState.FAILED)
        assert replies[0].settled.state is Settle.UNKNOWN and reads == []
        assert len(failures) == 1 and "restart" in failures[0].lower()
        later = []
        database.submit(ListRegistered(), later.append)
        pump(app, lambda: later)
        assert later[0].error.kind is ErrorKind.UNAVAILABLE  # subsequent commands are unavailable
    finally:
        stop_database(app, database)
    assert database.state is DbState.STOPPED
