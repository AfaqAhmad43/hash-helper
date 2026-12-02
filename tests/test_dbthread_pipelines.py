"""The controllers over a REAL database thread: cancellation boundaries, post-commit reporting and safe shutdown.

Gates and faults are injected on the database thread through ``ExecutorHooks``. Disposable databases and synthetic files
only.
"""

import threading

import pytest
from PySide6.QtWidgets import QApplication

from db_support import pump, start_database, stop_database
from hash_helper import main_window
from hash_helper.batch import (
    CANCELLED,
    NOT_PROCESSED,
    REGISTERED_WITH_BASELINE,
    REGISTERED_WITHOUT_BASELINE,
    STORAGE_FAILED,
    BatchRegistrar,
)
from hash_helper.dbcommands import AddRegistration, BeginMultiVerification, RecordResult
from hash_helper.dbthread import DbState, ExecutorHooks
from hash_helper.multi_verify import VerificationRunner
from hash_helper.storage import END_CANCELLED, END_COMPLETED, Store
from multi_support import make_library


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "pipelines.db"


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


class Gate:
    """Holds the database thread inside the first command of the given types until released."""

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


def files(tmp_path, count, prefix="f"):
    paths = []
    for i in range(count):
        path = tmp_path / f"{prefix}{i}.bin"
        path.write_bytes(f"content {i}".encode())
        paths.append(str(path))
    return paths


def run_registrar(app, database, paths, with_baseline, *, on_start=None):
    registrar = BatchRegistrar(database, paths, with_baseline, make_worker=lambda p: main_window.HashWorker(p))
    outcomes, summaries = [], []
    registrar.file_finished.connect(outcomes.append)
    registrar.finished.connect(summaries.append)
    if on_start:
        on_start(registrar)
    registrar.start()
    pump(app, lambda: summaries)
    return outcomes, summaries[0]


def stored(db_path):
    store = Store.open(db_path)
    try:
        return sorted(r.file_name for r in store.list_registered())
    finally:
        store.close()


# -- batch registration: the cancellation boundary and what is reported -------------------------------------------------------------


def test_a_cancel_while_a_save_is_running_cannot_stop_that_save_and_it_is_reported_as_registered(app, started, tmp_path, db_path):
    gate = Gate(AddRegistration)
    database = started(hooks=ExecutorHooks(before=gate))
    paths = files(tmp_path, 3)
    registrars = []

    def cancel_while_the_save_runs():
        assert gate.entered.wait(15)  # the first save is now running on the database thread
        registrars[0].request_cancel()  # from another thread: a cancel that reaches a save that was already submitted
        gate.release.set()

    helper = threading.Thread(target=cancel_while_the_save_runs, daemon=True)
    helper.start()
    outcomes, summary = run_registrar(app, database, paths, True, on_start=registrars.append)
    helper.join(10)
    assert outcomes[0].outcome == REGISTERED_WITH_BASELINE  # by what the database holds, not as cancelled
    assert summary.cancelled and [o.outcome for o in outcomes[1:]] == []
    assert [o.outcome for o in summary.outcomes[1:]] == [NOT_PROCESSED, NOT_PROCESSED]
    assert stored(db_path) == ["f0.bin"]  # the committed registration was never undone


def test_a_cancel_before_the_save_is_submitted_saves_nothing_for_that_file(app, started, tmp_path, db_path):
    database = started()
    paths = files(tmp_path, 2)

    def cancel_when_the_first_file_starts(registrar):
        # a cancel that lands while the first file is being checked and hashed, i.e. before its save is submitted
        registrar.progress.connect(lambda done, total, name, *rest: registrar.request_cancel() if name else None)

    outcomes, summary = run_registrar(app, database, paths, True, on_start=cancel_when_the_first_file_starts)
    assert summary.cancelled
    assert summary.outcomes[0].outcome == CANCELLED and summary.outcomes[1].outcome == NOT_PROCESSED
    assert stored(db_path) == []


def test_an_error_after_the_commit_never_turns_a_registration_into_a_failure(app, started, tmp_path, db_path):
    def after(command, value):
        if isinstance(command, AddRegistration):
            raise RuntimeError("late failure")

    database = started(hooks=ExecutorHooks(after_execute=after))
    outcomes, summary = run_registrar(app, database, files(tmp_path, 2), True)
    assert [o.outcome for o in outcomes] == [REGISTERED_WITH_BASELINE, REGISTERED_WITH_BASELINE]
    assert all("registration is intact" in o.detail for o in outcomes)
    assert stored(db_path) == ["f0.bin", "f1.bin"]  # each exactly once: nothing was retried


def test_an_error_before_the_commit_is_a_failure_with_nothing_recorded_and_the_batch_carries_on(app, started, tmp_path, db_path):
    def before(command):
        if isinstance(command, AddRegistration) and command.result.path.name == "f0.bin":
            raise RuntimeError("fails before writing")

    database = started(hooks=ExecutorHooks(before=before))
    outcomes, summary = run_registrar(app, database, files(tmp_path, 2), True)
    assert outcomes[0].outcome == STORAGE_FAILED and "Nothing was recorded for this file" in outcomes[0].detail
    assert outcomes[1].outcome == REGISTERED_WITH_BASELINE
    assert stored(db_path) == ["f1.bin"]


def test_when_the_database_cannot_be_asked_the_report_says_it_is_unconfirmed(app, started, tmp_path):
    def before(command):
        if isinstance(command, AddRegistration):
            raise RuntimeError("write failed")

    def before_settle(command):
        raise RuntimeError("cannot ask")

    database = started(hooks=ExecutorHooks(before=before, before_settle=before_settle))
    outcomes, _ = run_registrar(app, database, files(tmp_path, 1), True)
    assert outcomes[0].outcome == STORAGE_FAILED and "could not be confirmed" in outcomes[0].detail


def test_closing_during_a_save_reports_nothing_more_but_the_save_still_completes(app, started, tmp_path, db_path):
    gate = Gate(AddRegistration)
    database = started(hooks=ExecutorHooks(before=gate))
    registrar = BatchRegistrar(database, files(tmp_path, 3), True, make_worker=lambda p: main_window.HashWorker(p))
    emitted = []
    registrar.file_finished.connect(emitted.append)
    registrar.finished.connect(emitted.append)
    registrar.start()
    pump(app, lambda: gate.entered.is_set())
    registrar.abort()  # the window is closing
    gate.release.set()
    stop_database(app, database)  # waits for the write to finish: it is never interrupted
    assert emitted == []
    assert stored(db_path) == ["f0.bin"]


def test_batch_without_baselines_registers_through_the_database_thread(app, started, tmp_path, db_path):
    database = started()
    outcomes, summary = run_registrar(app, database, files(tmp_path, 3), False)
    assert [o.outcome for o in outcomes] == [REGISTERED_WITHOUT_BASELINE] * 3
    assert summary.registered == 3 and stored(db_path) == ["f0.bin", "f1.bin", "f2.bin"]


# -- multi-file verification over the thread -------------------------------------------------------------------------------------


def seeded_run(started, db_path, tmp_path, count=3):
    """Seed a library with a Store, hand the file over to the database thread and start a multi-file run through it."""
    store = Store.open(db_path)
    library = make_library(store, tmp_path, [(f"v{i}.bin", f"data {i}".encode(), True) for i in range(count)])
    ids = tuple(record.id for record, _ in library.values())
    store.close()
    database = started()
    start = database.submit_and_wait(BeginMultiVerification(ids)).value
    return database, start


def test_a_cancel_during_a_result_save_is_held_until_the_save_is_answered_and_then_ends_the_run(app, tmp_path, db_path):
    store = Store.open(db_path)
    library = make_library(store, tmp_path, [(f"v{i}.bin", f"data {i}".encode(), True) for i in range(3)])
    ids = tuple(record.id for record, _ in library.values())
    store.close()
    gate = Gate(RecordResult)
    database = start_database(db_path, hooks=ExecutorHooks(before=gate))
    try:
        start = database.submit_and_wait(BeginMultiVerification(ids)).value
        runner = VerificationRunner(database, start, lambda p: main_window.HashWorker(p))
        summaries, saved = [], []
        runner.finished.connect(summaries.append)
        runner.file_saved.connect(saved.append)
        runner.start()
        pump(app, lambda: gate.entered.is_set())  # the first result is being saved
        runner.request_cancel()
        assert not summaries  # held: nothing is decided while the save is running
        gate.release.set()
        pump(app, lambda: summaries)
        summary = summaries[0]
        assert summary.state == END_CANCELLED and len(summary.saved) == 1 and summary.not_processed == 2
        assert len(saved) == 1  # the file that was being saved is reported by database truth, then the run ends
    finally:
        stop_database(app, database)
    check = Store.open(db_path)
    runs = check.list_verification_runs(10)
    assert [r.state for r in runs] == [END_CANCELLED] and runs[0].saved == 1
    check.close()


def test_closing_the_runner_during_a_result_save_lets_it_finish_then_ends_the_run_as_cancelled(app, tmp_path, db_path):
    store = Store.open(db_path)
    library = make_library(store, tmp_path, [(f"v{i}.bin", f"data {i}".encode(), True) for i in range(3)])
    ids = tuple(record.id for record, _ in library.values())
    store.close()
    gate = Gate(RecordResult)
    database = start_database(db_path, hooks=ExecutorHooks(before=gate))
    try:
        start = database.submit_and_wait(BeginMultiVerification(ids)).value
        runner = VerificationRunner(database, start, lambda p: main_window.HashWorker(p))
        emitted = []
        runner.finished.connect(emitted.append)
        runner.start()
        pump(app, lambda: gate.entered.is_set())
        runner.abort()  # the window closes mid-save
        database.begin_shutdown()  # ... and the database is told to shut down, which must not lose the run's end
        gate.release.set()
        database.finish_when_idle()
        pump(app, lambda: database.state is DbState.STOPPED)
        assert emitted == []
    finally:
        stop_database(app, database)
    check = Store.open(db_path)
    runs = check.list_verification_runs(10)
    assert [r.state for r in runs] == [END_CANCELLED] and runs[0].saved == 1
    check.close()


def test_a_completed_run_over_the_thread_saves_every_result_and_completes(app, started, tmp_path, db_path):
    store = Store.open(db_path)
    library = make_library(store, tmp_path, [(f"v{i}.bin", f"data {i}".encode(), True) for i in range(3)])
    ids = tuple(record.id for record, _ in library.values())
    store.close()
    database = started()
    start = database.submit_and_wait(BeginMultiVerification(ids)).value
    runner = VerificationRunner(database, start, lambda p: main_window.HashWorker(p))
    summaries, rows = [], []
    runner.finished.connect(summaries.append)
    runner.row_changed.connect(lambda file_id, history: rows.append((file_id, history)))
    runner.start()
    pump(app, lambda: summaries)
    assert summaries[0].state == END_COMPLETED and len(summaries[0].saved) == 3
    assert sorted(file_id for file_id, _ in rows) == sorted(ids) and all(h is not None for _, h in rows)
