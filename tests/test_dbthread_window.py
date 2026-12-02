"""The window over a REAL database thread: deferred close, stale replies, loading state, and recovery after a hard stop.

Gates are injected on the database thread through ``ExecutorHooks``. Disposable databases and synthetic files only.
"""

import subprocess
import sys
import textwrap
import threading
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication

from db_support import close_window, pump, start_database, stop_database
from hash_helper import main_window
from hash_helper.dbcommands import BeginMultiVerification, BeginVerification, EndVerification, ListRegistered, LoadList, RecordResult, RunDetail
from hash_helper.dbthread import DbState, ExecutorHooks
from hash_helper.history_view import VerificationHistoryView
from hash_helper.main_window import MainWindow
from hash_helper.storage import END_CANCELLED, END_COMPLETED, StorageError, Store
from multi_support import make_library


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "window.db"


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


# -- the window ---------------------------------------------------------------------------------------------------------------------


def window_over(app, database):
    window = MainWindow(database=database)
    window.show()
    pump(app, lambda: window._list_loaded)
    return window


def test_closing_the_window_waits_for_a_write_in_flight_and_then_closes_by_itself(app, tmp_path, db_path):
    store = Store.open(db_path)
    library = make_library(store, tmp_path, [("a.bin", b"abc", True)])
    path = str(library["a.bin"][1])
    store.close()
    gate = Gate(RecordResult)
    database = start_database(db_path, hooks=ExecutorHooks(before=gate))
    window = window_over(app, database)
    try:
        window.select_path(path)
        window.verify_selected()
        pump(app, lambda: gate.entered.is_set())  # the result save is running on the database thread
        window.close()
        assert window.isVisible() and window._close_pending  # held open: a write may be running
        assert "Closing" in window._status.text()
        app.processEvents()
        assert window.isVisible()
        gate.release.set()
        pump(app, lambda: not window.isVisible())  # closes by itself once the thread has stopped
        assert database.state is DbState.STOPPED
    finally:
        stop_database(app, database)
    check = Store.open(db_path)
    runs = check.list_verification_runs(10)
    assert [r.state for r in runs] == [END_COMPLETED] and runs[0].saved == 1  # the result stands
    check.close()


def test_closing_an_idle_window_closes_at_once_and_stops_the_thread(app, started, db_path):
    database = started()
    window = window_over(app, database)
    close_window(app, window)
    assert not window.isVisible() and database.state is DbState.STOPPED


def test_closing_the_window_during_a_multi_file_run_ends_the_run_as_cancelled(app, tmp_path, db_path):
    store = Store.open(db_path)
    make_library(store, tmp_path, [(f"v{i}.bin", f"data {i}".encode(), True) for i in range(4)])
    store.close()
    database = start_database(db_path)
    window = window_over(app, database)
    try:
        window.verify_all_registered()
        pump(app, lambda: window._verifier is not None)
        window._verifier.file_saved.connect(lambda file_id: window.close())
        pump(app, lambda: window._db_stopped)
        pump(app, lambda: not window.isVisible())
    finally:
        stop_database(app, database)
    check = Store.open(db_path)
    runs = check.list_verification_runs(10)
    assert [r.state for r in runs] == [END_CANCELLED] and runs[0].saved >= 1  # kept what was saved, and ended the run
    check.close()


def test_an_older_list_reply_never_replaces_a_newer_one(app, started, tmp_path):
    gate = Gate(LoadList)
    database = started(hooks=ExecutorHooks(before=gate))
    window = MainWindow(database=database)
    try:
        assert gate.entered.wait(15)  # the first refresh (from the constructor) is held on the database thread
        loads = []
        original = window._list.load
        window._list.load = lambda records, history: (loads.append(len(records)), original(records, history))
        window.refresh_list()  # a newer one is queued behind it
        gate.release.set()
        pump(app, lambda: window._list_loaded and database.pending == 0)
        assert loads == [0]  # only the newest was applied
    finally:
        close_window(app, window)


def test_the_list_says_it_is_loading_until_the_first_answer(app, started, tmp_path):
    gate = Gate(LoadList)
    database = started(hooks=ExecutorHooks(before=gate))
    window = MainWindow(database=database)
    try:
        assert gate.entered.wait(15)
        assert not window._list_loaded
        assert not window._list_note.isHidden() and window._list.isHidden()  # a note stands in for the list meanwhile
        gate.release.set()
        pump(app, lambda: window._list_loaded)
    finally:
        close_window(app, window)


# -- recovery after a hard stop --------------------------------------------------------------------------------------------------


def test_a_process_killed_in_the_middle_of_a_transaction_leaves_nothing_half_saved(app, tmp_path, db_path):
    """The rollback journal (unchanged) protects the file: after os._exit inside a transaction, the next open recovers."""
    src = Path(main_window.__file__).resolve().parents[1]
    script = tmp_path / "die_mid_transaction.py"
    script.write_text(
        textwrap.dedent(
            f"""
            import os, sys
            from contextlib import contextmanager
            sys.path.insert(0, {str(src)!r})
            from hash_helper.hashing import hash_file
            from hash_helper.storage import Store

            store = Store.open({str(db_path)!r})
            original = Store._transaction

            @contextmanager
            def dies(self):
                with original(self):
                    yield
                    os._exit(7)  # after the writes, before the COMMIT: the journal is hot

            Store._transaction = dies
            target = {str(tmp_path / "x.bin")!r}
            open(target, "wb").write(b"abc")
            store.add_registration(hash_file(target))
            """
        ),
        encoding="utf-8",
    )
    done = subprocess.run([sys.executable, str(script)], capture_output=True, text=True, timeout=60)
    assert done.returncode == 7, done.stderr

    database = start_database(db_path)  # the normal startup path opens it again: the hot journal is rolled back
    try:
        assert database.submit_and_wait(ListRegistered()).value == []
    finally:
        stop_database(app, database)
    check = Store.open(db_path)
    assert check.list_registered() == []
    assert check._conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
    check.close()



# -- closing while a run's start is still being answered ----------------------------------------------------------------------------------


@pytest.mark.parametrize("multi", [False, True], ids=["single-file", "multi-file"])
def test_a_run_started_while_the_window_closes_is_ended_as_cancelled_before_the_thread_stops(app, tmp_path, db_path, multi):
    store = Store.open(db_path)
    library = make_library(store, tmp_path, [("a.bin", b"abc", True)])
    path = str(library["a.bin"][1])
    store.close()
    seen = []
    gate = Gate(BeginVerification, BeginMultiVerification)

    def hook(command):
        seen.append(type(command).__name__)
        gate(command)

    database = start_database(db_path, hooks=ExecutorHooks(before=hook))
    window = window_over(app, database)
    if multi:
        window.verify_all_registered()
    else:
        window.select_path(path)
        window.verify_selected()
    pump(app, lambda: gate.entered.is_set())  # the run is being created on the database thread
    window.close()
    assert window.isVisible() and window._close_pending  # held open
    gate.release.set()
    pump(app, lambda: window._db_stopped)  # the thread stopped only after the end command had been answered
    assert database.state is DbState.STOPPED
    assert seen[-1] == "EndVerification" and seen.count("EndVerification") == 1
    check = Store.open(db_path)
    runs = check.list_verification_runs(10)
    check.close()
    assert [r.state for r in runs] == [END_CANCELLED]  # not left as "No completion recorded"


@pytest.mark.parametrize("multi", [False, True], ids=["single-file", "multi-file"])
def test_a_start_that_fails_while_the_window_closes_submits_no_end_command(app, tmp_path, db_path, multi):
    store = Store.open(db_path)
    library = make_library(store, tmp_path, [("a.bin", b"abc", True)])
    path = str(library["a.bin"][1])
    store.close()
    seen = []
    gate = Gate(BeginVerification, BeginMultiVerification)

    def hook(command):
        seen.append(type(command).__name__)
        if isinstance(command, (BeginVerification, BeginMultiVerification)):
            gate(command)
            raise StorageError("could not start")  # the run was never created

    database = start_database(db_path, hooks=ExecutorHooks(before=hook))
    window = window_over(app, database)
    if multi:
        window.verify_all_registered()
    else:
        window.select_path(path)
        window.verify_selected()
    pump(app, lambda: gate.entered.is_set())
    window.close()
    gate.release.set()
    pump(app, lambda: window._db_stopped)
    assert "EndVerification" not in seen  # nothing to end: no invalid completion command
    check = Store.open(db_path)
    assert check.list_verification_runs(10) == []
    check.close()


# -- the history detail never shows another run's files -------------------------------------------------------------------------------------


def seeded_two_runs(db_path, tmp_path):
    store = Store.open(db_path)
    library = make_library(store, tmp_path, [("a.bin", b"aaa", True), ("b.bin", b"bbb", True), ("c.bin", b"ccc", True)])
    ids = {name: record.id for name, (record, _) in library.items()}
    run_a = store.begin_multi_verification([ids["a.bin"]])
    store.end_verification(run_a.targets[0].run, END_CANCELLED)
    run_b = store.begin_multi_verification([ids["b.bin"], ids["c.bin"]])
    store.end_verification(run_b.targets[0].run, END_CANCELLED)
    store.close()
    return run_a.run_id, run_b.run_id


def shown_files(view):
    table = view._detail_table
    return sorted(table.item(row, 0).text() for row in range(table.rowCount()))


def select_run(app, view, run_id):
    row = next(i for i, run in enumerate(view._runs) if run.run_id == run_id)
    view._runs_table.selectRow(row)


def test_previous_run_details_are_never_shown_under_a_newly_selected_run(app, tmp_path, db_path):
    run_a, run_b = seeded_two_runs(db_path, tmp_path)
    gate = Gate(RunDetail)
    seen = []
    state = {"armed": False}

    def hook(command):
        if isinstance(command, RunDetail) and state["armed"]:
            seen.append(command.run_id)
            gate(command)

    database = start_database(db_path, hooks=ExecutorHooks(before=hook))
    try:
        view = VerificationHistoryView(database)
        view.refresh()
        pump(app, lambda: view._runs)
        select_run(app, view, run_a)
        pump(app, lambda: shown_files(view) == ["a.bin"])  # run A's files are on screen

        state["armed"] = True  # from now on the first RunDetail is held on the database thread
        select_run(app, view, run_b)
        pump(app, lambda: gate.entered.is_set())
        app.processEvents()
        assert shown_files(view) == [] and view._detail_cache is None  # A's rows are gone at once, not kept until B arrives
        assert f"#{run_b}" in view._summary_title.text() and "Loading" in view._note.text() and not view._note.isHidden()

        select_run(app, view, run_a)  # changes its mind while B is still loading: B's late answer is stale
        assert shown_files(view) == []
        gate.release.set()
        pump(app, lambda: shown_files(view) == ["a.bin"])
        assert view._note.isHidden() and f"#{run_a}" in view._summary_title.text()
        for _ in range(20):  # B's answer was dropped, never rendered
            app.processEvents()
        assert shown_files(view) == ["a.bin"] and seen == [run_b, run_a]
    finally:
        stop_database(app, database)
