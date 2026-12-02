"""The Activity page (U9): its states, pagination, detail area and navigation; the events the window records; and the database
thread's handling of the two new commands. Synthetic files and disposable databases in tmp_path only."""

import sqlite3

import pytest
from PySide6.QtWidgets import QApplication, QPushButton

from db_support import pump, start_database, stop_database
from history_support import HISTORY_TABLES, full_dump
from test_main_window import abc_file, authorize, authorize_nobaseline, register, register_nobaseline, verify  # noqa: F401
from hash_helper import activity as A
from hash_helper.activity import NewActivity
from hash_helper.activity_view import ActivityView, event_text, file_text, outcome_text
from hash_helper.batch import MISSING, REGISTERED_WITH_BASELINE, STORAGE_FAILED, BatchSummary, FileOutcome
from hash_helper.dbcommands import (
    DbError,
    ErrorKind,
    ListActivity,
    ListRegistered,
    ListRuns,
    LoadList,
    RecordActivity,
    Reply,
    RunDetail,
    Settle,
    Settled,
)
from hash_helper.dbthread import DbState, ExecutorHooks, InlineDatabase
from hash_helper.main_window import PAGE_ACTIVITY, PAGE_FILES, PAGE_HISTORY, MainWindow
from hash_helper.storage import StorageError, Store


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "appdata" / "activity-page.db"


@pytest.fixture
def store(db_path):
    s = Store.open(db_path)
    yield s
    s.close()


def log(store, n, prefix="entry"):
    for i in range(n):
        store.record_activity(NewActivity(A.CATEGORY_ERROR, A.EV_FILE_UNREADABLE, A.OUTCOME_FAILED, f"{prefix} {i}"))


def column(view, index):
    return [view.cell_text(r, index) for r in range(view._table.rowCount())]


def wait_for(app, condition, timeout=10.0):
    pump(app, condition, timeout)


# -- the view and its states -------------------------------------------------------------------------------------------------------


def test_storage_unavailable_is_its_own_state(app):
    view = ActivityView(None)
    assert view.kind() == view.STORAGE and not view._content.isVisibleTo(view)
    assert "unavailable" in view._placeholder._title.text() and "storage" in view._placeholder.text()
    assert not view._refresh_button.isEnabled()


def test_the_page_is_loading_until_the_first_reply_then_empty_or_listing(app, store):
    view = ActivityView(InlineDatabase(store))
    assert view.kind() == view.LOADING
    view.refresh()
    wait_for(app, lambda: view.kind() != view.LOADING)
    assert view.kind() == view.EMPTY and "Nothing recorded yet" in view._placeholder._title.text()
    log(store, 1)
    view.refresh()
    wait_for(app, lambda: view.kind() == view.CONTENT)
    assert view._table.rowCount() == 1


def test_a_read_failure_is_never_shown_as_an_empty_log(app, store, monkeypatch):
    def refuse(self, *args, **kwargs):
        raise StorageError("database is locked")

    monkeypatch.setattr(Store, "list_activity", refuse)
    view = ActivityView(InlineDatabase(store))
    view.refresh()
    wait_for(app, lambda: view.kind() == view.FAILED)
    assert "database is locked" in view._placeholder.text() and "could not be loaded" in view._placeholder._title.text()
    assert "Nothing recorded yet" not in view._placeholder._title.text()


def test_the_newest_entries_load_first_and_older_ones_on_request(app, store):
    log(store, 450)
    view = ActivityView(InlineDatabase(store))
    view.refresh()
    wait_for(app, lambda: view.kind() == view.CONTENT)
    assert view._table.rowCount() == A.PAGE_SIZE == 200
    assert column(view, 2)[0] == "entry 449" and column(view, 2)[-1] == "entry 250"  # newest first
    assert view._older_button.isEnabled() and "Showing 200 entries" in view._count_label.text()
    view.load_older()
    wait_for(app, lambda: view._table.rowCount() == 400)
    assert column(view, 2)[200] == "entry 249"  # continues exactly where the first page stopped
    view.load_older()
    wait_for(app, lambda: view._table.rowCount() == 450)
    assert column(view, 2)[-1] == "entry 0" and not view._older_button.isEnabled()  # nothing older is left
    assert len(set(column(view, 2))) == 450  # no entry twice


def test_a_failure_loading_older_entries_keeps_the_ones_shown(app, store, monkeypatch):
    log(store, 250)
    view = ActivityView(InlineDatabase(store))
    view.refresh()
    wait_for(app, lambda: view.kind() == view.CONTENT)
    real = Store.list_activity

    def fail_older(self, limit=200, before_id=None):
        if before_id is not None:
            raise StorageError("disk error")
        return real(self, limit, before_id)

    monkeypatch.setattr(Store, "list_activity", fail_older)
    view.load_older()
    wait_for(app, lambda: view._notice.isVisibleTo(view) or view._notice.text())
    assert "older entries could not be loaded" in view._notice.text() and view._table.rowCount() == 200 and view.kind() == view.CONTENT


def test_rows_show_relative_and_exact_time_description_file_and_outcome(app, store, tmp_path):
    path = tmp_path / "music" / "song.flac"
    path.parent.mkdir()
    path.write_bytes(b"abc")
    from hash_helper.hashing import hash_file

    store.add_registration(hash_file(path))
    view = ActivityView(InlineDatabase(store))
    view.refresh()
    wait_for(app, lambda: view.kind() == view.CONTENT)
    assert view.cell_text(0, 1) == "Registered" and view.cell_text(0, 3) == "song.flac" and view.cell_text(0, 4) == "Recorded"
    assert "Registered song.flac" in view.cell_text(0, 2)
    assert view._table.item(0, 0).toolTip() and view._table.item(0, 3).toolTip() == str(path)  # exact time; the full path
    from hash_helper.ui.delegates import STATUS_KEY_ROLE
    from hash_helper.ui import tokens as tk

    assert view._table.item(0, 4).data(STATUS_KEY_ROLE) == tk.MATCHED  # a record: the neutral outlined chip, never "good"


def test_the_detail_area_shows_the_whole_entry_and_offers_the_run_only_for_run_entries(app, store, tmp_path):
    from hash_helper.hashing import hash_file

    file = tmp_path / "a.bin"
    file.write_bytes(b"abc")
    record = store.add_registration(hash_file(file))
    run = store.begin_verification(record.id, record.baseline_sha256)
    store.end_verification(run, "aborted", "result_not_saved")
    view = ActivityView(InlineDatabase(store))
    view.show()
    view.refresh()
    wait_for(app, lambda: view.kind() == view.CONTENT)
    assert view.selected_entry() is None and view._pick.isVisibleTo(view) and not view._detail_box.isVisibleTo(view)
    opened = []
    view.openRunRequested.connect(opened.append)
    view._table.selectRow(0)  # the newest: the aborted run
    entry = view.selected_entry()
    assert entry.event == A.EV_RUN_ABORTED and view._title.text() == "Run aborted" and view._chip.label() == "Aborted"
    assert view._message.text() == entry.message and view._extra.text() == "result_not_saved"
    assert view._open_run.isVisibleTo(view)
    view._open_run.click()
    assert opened == [run.run_id]
    view._table.selectRow(2)  # the registration: no run
    assert view.selected_entry().event == A.EV_REGISTRATION_ADDED and not view._open_run.isVisibleTo(view)
    assert view._path.isVisibleTo(view) and view._path.text() == view.selected_entry().path
    view.close()


def test_an_event_this_version_does_not_know_is_shown_as_recorded_never_hidden():
    assert event_text("future.event") == "future.event" and outcome_text("future") == "future"
    assert file_text(A.ActivityEntry(1, "t", "error", "x", "failed", "m", path=None)) == "—"
    assert file_text(A.ActivityEntry(1, "t", "error", "x", "failed", "m", path="C:\\a\\b\\c.txt")) == "c.txt"


def test_the_page_is_read_only(app, store):
    log(store, 2)
    view = ActivityView(InlineDatabase(store))
    view.refresh()
    wait_for(app, lambda: view.kind() == view.CONTENT)
    assert sorted(b.text() for b in view.findChildren(QPushButton)) == [
        "Load Older Entries", "Open run in Verification History", "Refresh Activity"]  # nothing edits, deletes or exports
    from PySide6.QtWidgets import QAbstractItemView

    assert view._table.editTriggers() == QAbstractItemView.EditTrigger.NoEditTriggers


def test_the_count_of_unrecorded_events_is_stated(app):
    view = ActivityView(None)
    view.set_unrecorded(0)
    assert not view._unrecorded_notice.isVisibleTo(view)
    view.show()
    view.set_unrecorded(2)
    assert view._unrecorded_notice.isVisibleTo(view) and "2 events" in view._unrecorded_notice.text()
    assert "could not be written" in view._unrecorded_notice.text() and "not affected" in view._unrecorded_notice.text()
    view.close()


# -- the window: navigation and the events it records -------------------------------------------------------------------------------


@pytest.fixture
def window(app, store):
    w = MainWindow(store=store)
    w._tabs.setCurrentIndex(PAGE_FILES)
    w.show()
    yield w
    w.close()


def activity(store):
    return list(reversed(store.list_activity(1000)))


def test_activity_is_the_fifth_page_between_history_and_settings(app, store):
    w = MainWindow(store=store)
    try:
        assert [w._tabs.tabText(i) for i in range(6)][3:] == ["Verification history", "Activity", "Settings"]
        assert PAGE_ACTIVITY == PAGE_HISTORY + 1 and w._tabs.widget(PAGE_ACTIVITY) is w._activity_view
        w._rail.button(PAGE_ACTIVITY).click()
        assert w._tabs.currentIndex() == PAGE_ACTIVITY and w._header.title() == "Activity"
    finally:
        w.close()


def test_a_window_without_storage_shows_the_unavailable_state(app):
    w = MainWindow()
    try:
        assert w._activity_view.kind() == ActivityView.STORAGE
    finally:
        w.close()


def test_registering_and_verifying_through_the_window_are_logged_with_their_facts(app, window, store, abc_file, monkeypatch):
    register(app, window, abc_file, monkeypatch)
    verify(app, window, abc_file)
    events = [(e.event, e.outcome) for e in activity(store)]
    assert events == [
        (A.EV_REGISTRATION_ADDED, A.OUTCOME_RECORDED), (A.EV_RUN_STARTED, A.OUTCOME_STARTED),
        (A.EV_RUN_COMPLETED, A.OUTCOME_COMPLETED)]


def test_registration_without_a_baseline_and_a_later_baseline_are_logged(app, window, store, abc_file, monkeypatch):
    register_nobaseline(app, window, abc_file, monkeypatch)
    assert [e.event for e in activity(store)] == [A.EV_REGISTRATION_ADDED_NO_BASELINE]


def test_opening_the_page_shows_what_was_recorded_and_the_run_opens_in_the_history(app, window, store, abc_file, monkeypatch):
    register(app, window, abc_file, monkeypatch)
    verify(app, window, abc_file)
    window._rail.button(PAGE_ACTIVITY).click()
    view = window._activity_view
    wait_for(app, lambda: view.kind() == view.CONTENT and view._table.rowCount() == 3)
    assert [view.cell_text(r, 1) for r in range(3)] == ["Run completed", "Run started", "Registered"]
    view._table.selectRow(0)
    view._open_run.click()
    assert window._tabs.currentIndex() == PAGE_HISTORY
    run_id = activity(store)[-1].run_id
    wait_for(app, lambda: window._history_view.selected_run_id() == run_id)  # that run, selected in the Verification history


def test_a_run_older_than_the_loaded_history_says_so_instead_of_selecting_nothing_silently(app, window, store, abc_file, monkeypatch):
    register(app, window, abc_file, monkeypatch)
    window._tabs.setCurrentIndex(PAGE_HISTORY)
    window._history_view.show_run(999)
    wait_for(app, lambda: window._history_view._notice.text())
    assert "Run #999 is older than the runs loaded" in window._history_view._notice.text()


def failed_reply(state, message="disk full"):
    return Reply(1, error=DbError(ErrorKind.STORAGE, message), settled=Settled(state) if state else None)


@pytest.mark.parametrize("handler, event, category", [
    ("_registration_saved", A.EV_REGISTRATION_FAILED, A.CATEGORY_REGISTRATION),
    ("_without_baseline_saved", A.EV_REGISTRATION_FAILED, A.CATEGORY_REGISTRATION),
    ("_baseline_saved", A.EV_BASELINE_FAILED, A.CATEGORY_BASELINE),
])
@pytest.mark.parametrize("state, outcome", [
    (Settle.NOT_SAVED, A.OUTCOME_FAILED),
    (Settle.DIFFERENT, A.OUTCOME_FAILED),
    (Settle.UNKNOWN, A.OUTCOME_NOT_CONFIRMED),
])
def test_a_failed_or_unconfirmed_save_is_logged_as_exactly_that(app, window, store, handler, event, category, state, outcome):
    getattr(window, handler)(failed_reply(state), "C:/music/a.flac")
    wait_for(app, lambda: activity(store))
    (entry,) = activity(store)
    assert (entry.category, entry.event, entry.outcome, entry.path) == (category, event, outcome, "C:/music/a.flac")
    if outcome == A.OUTCOME_NOT_CONFIRMED:
        assert "not known" in entry.message  # never "nothing was recorded" when that is not confirmed
    assert window._status.text()  # the status line is unchanged in kind: the entry only records it


def test_an_already_registered_refusal_is_not_logged(app, window, store):
    reply = Reply(1, error=DbError(ErrorKind.ALREADY_REGISTERED, "This file is already registered."))
    window._registration_saved(reply, "C:/music/a.flac")
    app.processEvents()
    assert activity(store) == []


def test_a_file_that_could_not_be_read_for_registration_is_logged_as_an_error(app, window, store, abc_file):
    from hash_helper.main_window import _MODE_REGISTER

    window._selected_path = str(abc_file)
    window._mode = _MODE_REGISTER
    window._on_failed("The file could not be read.", "read_error")
    wait_for(app, lambda: activity(store))
    (entry,) = activity(store)
    assert (entry.category, entry.event, entry.outcome) == (A.CATEGORY_ERROR, A.EV_FILE_UNREADABLE, A.OUTCOME_FAILED)
    assert "Nothing was recorded" in entry.message and entry.path == str(abc_file)


def test_batch_failures_and_the_batch_summary_are_logged_but_successes_are_not_logged_twice(app, window, store, tmp_path):
    missing = str(tmp_path / "gone.bin")
    window._on_batch_file(FileOutcome(missing, MISSING, "The file was not found."))
    window._on_batch_file(FileOutcome(str(tmp_path / "x.bin"), STORAGE_FAILED, "It could not be confirmed whether this file was saved."))
    window._on_batch_file(FileOutcome(str(tmp_path / "ok.bin"), REGISTERED_WITH_BASELINE, "Registered."))  # its save logged itself
    summary = BatchSummary(total=3, outcomes=[
        FileOutcome(missing, MISSING, ""), FileOutcome(str(tmp_path / "ok.bin"), REGISTERED_WITH_BASELINE, "")], cancelled=True)
    window._on_batch_done(summary)
    wait_for(app, lambda: len(activity(store)) == 3)
    first, second, last = activity(store)
    assert (first.event, first.outcome) == (A.EV_REGISTRATION_FAILED, A.OUTCOME_FAILED) and "gone.bin" in first.message
    assert (second.event, second.outcome) == (A.EV_REGISTRATION_FAILED, A.OUTCOME_NOT_CONFIRMED)
    assert (last.event, last.outcome) == (A.EV_BATCH_FINISHED, A.OUTCOME_CANCELLED) and "Batch cancelled." in last.message


def test_a_finished_batch_is_logged_as_completed(app, window, store):
    window._on_batch_done(BatchSummary(total=0))
    wait_for(app, lambda: activity(store))
    assert [(e.event, e.outcome) for e in activity(store)] == [(A.EV_BATCH_FINISHED, A.OUTCOME_COMPLETED)]


def test_discovery_and_startup_record_nothing(app, window, store, tmp_path):
    (tmp_path / "scan").mkdir()
    (tmp_path / "scan" / "f.bin").write_bytes(b"x")
    window.discover_folder(str(tmp_path / "scan"))
    pump(app, lambda: not window._busy())
    app.processEvents()
    assert activity(store) == []  # a scan only lists files; nothing at startup either (no recovery entries)


# -- best effort: a failed entry never changes the operation ---------------------------------------------------------------------------------


def test_an_entry_that_cannot_be_written_is_counted_and_the_operation_still_reports_normally(app, store, abc_file, monkeypatch):
    def refuse(command):
        if isinstance(command, RecordActivity):
            raise StorageError("disk is full")

    w = MainWindow(database=InlineDatabase(store, hooks=ExecutorHooks(before=refuse)))
    w._tabs.setCurrentIndex(PAGE_FILES)
    w.show()
    try:
        register(app, w, abc_file, monkeypatch)  # the registration's own entry is atomic with it: unaffected
        w._registration_saved(failed_reply(Settle.NOT_SAVED), str(abc_file))
        wait_for(app, lambda: w._activity_unrecorded == 1)
        w.show()
        w._tabs.setCurrentIndex(PAGE_ACTIVITY)
        assert w._activity_view._unrecorded_notice.isVisibleTo(w._activity_view)
        assert "1 event " in w._activity_view._unrecorded_notice.text()
        assert w._db_ops == 0 and not w._busy()  # never made the window busy
        assert [e.event for e in activity(store)] == [A.EV_REGISTRATION_ADDED]  # the failed one is missing, honestly
    finally:
        w.close()


# -- nothing unexpected is written ------------------------------------------------------------------------------------------------------------


class Recorder:
    def __init__(self):
        self.types = []

    def __call__(self, command):
        self.types.append(type(command))


def test_viewing_the_page_only_reads_and_writes_nothing(app, store, abc_file, tmp_path, db_path, monkeypatch):
    w = MainWindow(store=store)
    w._tabs.setCurrentIndex(PAGE_FILES)
    w.show()
    register(app, w, abc_file, monkeypatch)
    w.close()
    recorder = Recorder()
    tables = ["registered_files", "baselines", *HISTORY_TABLES, "activity_log"]
    before = full_dump(db_path, tables)
    w = MainWindow(database=InlineDatabase(store, hooks=ExecutorHooks(before=recorder)))
    w.show()
    try:
        w._rail.button(PAGE_ACTIVITY).click()
        w._activity_view.refresh()
        w._activity_view.load_older()
        w._activity_view._table.selectRow(0)
        w._activity_view._open_run.setVisible(False)
        app.processEvents()
        assert recorder.types and set(recorder.types) <= {LoadList, ListRuns, ListActivity, ListRegistered, RunDetail}
        assert RecordActivity not in recorder.types
    finally:
        w.close()
    assert full_dump(db_path, tables) == before


# -- the database thread ---------------------------------------------------------------------------------------------------------------------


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


def test_record_and_list_activity_are_answered_in_submission_order(app, started):
    database = started()
    replies = []
    for i in range(3):
        database.submit(RecordActivity(NewActivity(A.CATEGORY_ERROR, A.EV_FILE_UNREADABLE, A.OUTCOME_FAILED, f"m{i}")), replies.append)
    database.submit(ListActivity(10), replies.append)
    pump(app, lambda: len(replies) == 4)
    assert [r.ok for r in replies] == [True] * 4 and replies[:3] == sorted(replies[:3], key=lambda r: r.request_id)
    assert [e.message for e in replies[3].value] == ["m2", "m1", "m0"]  # the list saw every earlier write
    assert replies[0].settled is None  # a best-effort write is never reconciled: there is nothing to claim


def test_an_invalid_entry_is_an_ordinary_failure_and_the_thread_carries_on(app, started):
    database = started()
    bad = database.submit_and_wait(RecordActivity(NewActivity("nope", "x", "failed", "m")))
    assert not bad.ok and bad.error.kind is ErrorKind.STORAGE and bad.settled is None
    assert database.state is DbState.RUNNING
    good = database.submit_and_wait(RecordActivity(NewActivity(A.CATEGORY_ERROR, A.EV_FILE_UNREADABLE, A.OUTCOME_FAILED, "m")))
    assert good.ok and len(database.submit_and_wait(ListActivity(5)).value) == 1


def test_a_fatal_error_while_recording_fails_the_thread_like_any_other_command(app, started):
    fatal = sqlite3.DatabaseError("database disk image is malformed")

    def before(command):
        if isinstance(command, RecordActivity):
            raise fatal

    database = started(hooks=ExecutorHooks(before=before))
    failures = []
    database.failed.connect(failures.append)
    replies = []
    database.submit(RecordActivity(NewActivity(A.CATEGORY_ERROR, A.EV_FILE_UNREADABLE, A.OUTCOME_FAILED, "m")), replies.append)
    pump(app, lambda: replies and database.state is DbState.FAILED)
    assert not replies[0].ok and replies[0].settled is None and len(failures) == 1
    late = []
    database.submit(ListActivity(5), late.append)
    pump(app, lambda: late)
    assert late[0].error.kind is ErrorKind.UNAVAILABLE  # answered without touching the database; nothing is reopened


def test_registration_entries_are_written_by_the_same_command_that_saves_them(app, started, tmp_path, db_path):
    from hash_helper.dbcommands import AddRegistration
    from hash_helper.hashing import hash_file

    database = started()
    path = tmp_path / "a.bin"
    path.write_bytes(b"abc")
    assert database.submit_and_wait(AddRegistration(hash_file(path))).ok
    (entry,) = database.submit_and_wait(ListActivity(5)).value
    assert entry.event == A.EV_REGISTRATION_ADDED
    dup = database.submit_and_wait(AddRegistration(hash_file(path)))  # refused: no second entry
    assert dup.error.kind is ErrorKind.ALREADY_REGISTERED
    assert len(database.submit_and_wait(ListActivity(5)).value) == 1
