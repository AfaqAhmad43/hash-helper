"""The redesigned Verification history page (U6): master/detail layout, the run summary card, column fitting, the toolbar, the
empty states, pagination and the stale-reply protection. Disposable databases and synthetic files only."""

import threading
import time

import pytest
from PySide6.QtWidgets import QApplication, QPushButton

from db_support import pump, start_database, stop_database
from history_support import ABC
from test_history_view import build_every_kind, lib, single
from hash_helper import history_view
from hash_helper.dbcommands import ListRuns, Overview, RunDetail
from hash_helper.dbthread import ExecutorHooks, InlineDatabase
from hash_helper.history_view import (
    NO_HISTORY,
    NO_STORAGE,
    VerificationHistoryView,
    _DetailTable,
)
from hash_helper.storage import END_CANCELLED, StorageError, Store
from hash_helper.ui import tokens as tk
from hash_helper.ui.delegates import STATUS_KEY_ROLE


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "appdata" / "history_page.db"


@pytest.fixture
def store(db_path):
    s = Store.open(db_path)
    yield s
    s.close()


def shown(view, width, height=700):
    view.resize(width, height)
    view.show()
    QApplication.processEvents()
    return view


def select_run(view, run_id):
    row = next(i for i, run in enumerate(view._runs) if run.run_id == run_id)
    view._runs_table.selectRow(row)
    QApplication.processEvents()


# -- master/detail layout ----------------------------------------------------------------------------------------------------------------


def test_the_runs_list_is_beside_the_run_when_wide_and_above_it_when_narrow(app, store, tmp_path):
    build_every_kind(store, tmp_path)
    view = VerificationHistoryView(store)
    view.refresh()
    shown(view, 1300)
    master, detail = view._master_detail._master, view._master_detail._detail
    assert not view._master_detail.is_compact()
    assert master.geometry().right() < detail.geometry().left() and abs(master.geometry().top() - detail.geometry().top()) < 4
    shown(view, 760, 760)
    assert view._master_detail.is_compact()
    assert master.geometry().bottom() < detail.geometry().top() and abs(master.geometry().left() - detail.geometry().left()) < 4
    shown(view, 1300)
    assert not view._master_detail.is_compact()  # and back again
    view.close()


def test_the_runs_list_shows_started_state_files_and_saved_and_keeps_the_rest_for_the_summary(app, store, tmp_path):
    build_every_kind(store, tmp_path)
    view = VerificationHistoryView(store)
    view.refresh()
    table = view._runs_table
    visible = [table.horizontalHeaderItem(c).text() for c in range(table.columnCount()) if not table.isColumnHidden(c)]
    assert visible == ["Started", "State", "Files", "Saved results"]
    hidden = [table.horizontalHeaderItem(c).text() for c in range(table.columnCount()) if table.isColumnHidden(c)]
    assert hidden == ["Scope", "Breakdown", "Without result", "Ended"]
    by_state = {view.run_text(r, 2): table.item(r, 2).data(STATUS_KEY_ROLE) for r in range(table.rowCount())}
    assert by_state == {
        "No completion recorded": tk.NEVER, "Aborted": tk.WARNING, "Cancelled": tk.UNFINISHED, "Completed": tk.MATCHED,
    }  # every recorded state is a chip, and a completed run is a neutral record, not a clean bill of health
    view.close()


# -- the run summary card ----------------------------------------------------------------------------------------------------------------


def chip_labels(view):
    layout = view._breakdown_layout
    return [layout.itemAt(i).widget().label() for i in range(layout.count())]


def test_the_summary_card_states_what_the_run_was_when_it_started_how_many_and_how_it_ended(app, store, tmp_path):
    build_every_kind(store, tmp_path)
    view = VerificationHistoryView(store)
    view.refresh()
    select_run(view, 3)  # cancelled after one of three results
    assert view._summary_title.text() == "Run #3 · Multiple files"
    assert (view._state_chip.label(), view._state_chip.status_key()) == ("Cancelled", tk.UNFINISHED)
    assert view._counts_value.text() == "3 files targeted · 1 with a saved result · 2 without a result"
    assert chip_labels(view) == ["1 MATCH", "2 without a result"]
    assert view._summary.text().startswith("Cancelled: the run was cancelled") and "were not processed" in view._summary.text()
    assert view._started_value.text() == view.run_text(view._selected_row(), 0)  # a relative time ...
    assert "UTC" in view._started_value.toolTip() and "(UTC" in view._started_value.toolTip()  # ... with the exact time
    assert "UTC" in view._ended_value.toolTip() and view._ended_value.text() != "—"
    view.close()


def test_the_summary_card_keeps_the_recorded_end_reason_and_never_invents_a_completion(app, store, tmp_path):
    build_every_kind(store, tmp_path)
    view = VerificationHistoryView(store)
    view.refresh()
    select_run(view, 4)  # aborted: a result could not be saved
    assert view._state_chip.label() == "Aborted" and view._state_chip.status_key() == tk.WARNING
    assert "Aborted: the application stopped the run because a result could not be saved" in view._summary.text()
    select_run(view, 5)  # no end record
    assert view._state_chip.label() == "No completion recorded"  # the existing wording, never "completed"
    assert view._state_chip.status_key() == tk.NEVER
    assert view._ended_value.text() == "—" and view._ended_value.toolTip() == "No end was recorded."  # nothing was filled in
    assert chip_labels(view) == ["2 without a result"]  # no result was recorded, and none is assumed
    assert "cannot tell" in view._summary.text() and "Completed" not in view._summary.text()
    select_run(view, 2)  # completed, with an INCOMPLETE result
    assert chip_labels(view) == ["1 MATCH", "1 CHANGED", "1 could not be completed"]
    assert "not a verification" in view._summary.text()  # a "could not be completed" result is not one
    view.close()


def test_the_summary_card_and_chips_describe_history_not_the_current_state(app, store, tmp_path):
    build_every_kind(store, tmp_path)
    view = VerificationHistoryView(store)
    view.refresh()
    select_run(view, 2)
    layout = view._breakdown_layout
    assert all("not the files' current state" in layout.itemAt(i).widget().toolTip() for i in range(layout.count() - 0)
               if "without" not in layout.itemAt(i).widget().label())
    assert "recorded at the time" in view._banner.text()
    view.close()


# -- detail table: progressive column fitting and the file name tooltip ---------------------------------------------------------------


def fit_at(table, width):
    table.setFixedWidth(width)  # the table's own width, whatever the window or screen allows
    QApplication.processEvents()
    table.fit_columns()
    return table.hidden_columns()


def test_the_detail_table_gives_up_columns_progressively_but_never_the_name_outcome_or_standing(app, store, tmp_path):
    build_every_kind(store, tmp_path)
    view = VerificationHistoryView(store)
    view.refresh()
    select_run(view, 2)
    shown(view, 1300, 900)
    table = view._detail_table
    assert isinstance(table, _DetailTable)
    assert fit_at(table, 3000) == set()  # room for everything
    previous = set()
    for width in (1500, 1200, 1000, 800, 600, 450, 300):
        hidden = fit_at(table, width)
        assert previous <= hidden  # narrower never brings a column back
        previous = hidden
        for column in _DetailTable.ALWAYS:
            assert not table.horizontalHeader().isSectionHidden(column)  # File name, Recorded outcome and Standing stay
    assert {5, 4}.issubset(previous)  # the recorded hash and the baseline went first
    assert fit_at(table, 3000) == set()  # and they come back when there is room
    view.close()


def test_the_file_name_tooltip_carries_what_fitting_leaves_out_and_says_it_is_recorded_history(app, store, tmp_path):
    build_every_kind(store, tmp_path)
    view = VerificationHistoryView(store)
    view.refresh()
    select_run(view, 2)
    tip = view._detail_table.item(2, 0).toolTip()  # the file whose result is CHANGED
    assert tip.startswith("Recorded in run #2.") and "not the file's current state" in tip
    for expected in ("Registered path:", "Recorded outcome: CHANGED", "Checked:", "Baseline checked:",
                     "Recorded current hash:", "Detail:", "Standing:"):
        assert expected in tip
    assert history_view.short_hash(ABC)[:12] in tip
    select_run(view, 3)
    assert "Recorded outcome: No result: not processed (run cancelled)" in view._detail_table.item(1, 0).toolTip()
    assert "Recorded current hash: —" in view._detail_table.item(1, 0).toolTip()  # an absent value stays absent
    view.close()


# -- toolbar, banner and empty states -----------------------------------------------------------------------------------------------------


def test_the_toolbar_keeps_its_exact_wording_and_counts_the_runs_shown(app, store, tmp_path):
    build_every_kind(store, tmp_path)
    view = VerificationHistoryView(store)
    assert sorted(b.text() for b in view.findChildren(QPushButton)) == ["Load Older Runs", "Refresh History"]
    assert view._count_label.text() == ""  # nothing shown before the first read
    view.refresh()
    assert view._count_label.text() == "Showing 5 runs" and not view._older_button.isEnabled()
    store.close()  # (the fixture closes it again harmlessly)
    view.close()


def test_the_count_stays_accurate_across_pages_and_a_refresh(app, store, tmp_path, monkeypatch):
    monkeypatch.setattr(history_view, "PAGE_SIZE", 3)
    a = lib(store, tmp_path)["a.bin"][0]
    for _ in range(8):
        single(store, a, "MATCH", ABC, 3)
    view = VerificationHistoryView(store)
    view.refresh()
    assert view._count_label.text() == "Showing 3 runs" and view._older_button.isEnabled()
    view.load_older()
    assert view._count_label.text() == "Showing 6 runs"
    view.load_older()
    assert view._count_label.text() == "Showing 8 runs" and not view._older_button.isEnabled()
    ids = [run.run_id for run in view._runs]
    assert ids == [8, 7, 6, 5, 4, 3, 2, 1]  # none repeated and none missing
    view.refresh()
    assert [run.run_id for run in view._runs] == ids and view._count_label.text() == "Showing 8 runs"
    view.close()


def test_the_three_empty_states_are_distinct_and_a_failure_never_looks_like_an_empty_history(app, store, tmp_path, monkeypatch):
    empty = VerificationHistoryView(store)
    empty.refresh()
    assert empty._placeholder._title.text() == "Nothing recorded yet" and empty._placeholder.text() == NO_HISTORY
    unavailable = VerificationHistoryView(None)
    assert unavailable._placeholder._title.text() == "History is unavailable" and unavailable._placeholder.text() == NO_STORAGE
    build_every_kind(store, tmp_path)
    failing = VerificationHistoryView(store)
    monkeypatch.setattr(store, "list_verification_runs", lambda *a, **k: (_ for _ in ()).throw(StorageError("locked")))
    failing.refresh()
    assert failing._placeholder._title.text() == "History could not be loaded"
    assert "could not be loaded: locked" in failing._placeholder.text() and failing._placeholder.text() != NO_HISTORY
    titles = {v._placeholder._title.text() for v in (empty, unavailable, failing)}
    assert len(titles) == 3
    for view in (empty, unavailable, failing):
        assert not view._master_detail.isVisibleTo(view) and view._placeholder.isVisibleTo(view)
    assert failing._refresh_button.isEnabled()  # the failed state can be retried from the toolbar
    for view in (empty, unavailable, failing):
        view.close()


def test_the_banner_is_one_line_and_says_this_is_history(app, store):
    view = shown(VerificationHistoryView(store), 1000)
    banner = view._banner
    assert "recorded at the time" in banner.text() and "not the Registered files status" in banner.text()
    assert banner.height() < 56  # a single line
    view.close()


# -- read-only, and no new queries -------------------------------------------------------------------------------------------------


def test_the_page_only_ever_issues_the_existing_history_reads(app, store, tmp_path):
    build_every_kind(store, tmp_path)
    seen = []
    database = InlineDatabase(store, hooks=ExecutorHooks(before=lambda command: seen.append(type(command))))
    view = VerificationHistoryView(database)
    view.refresh()
    select_run(view, 3)
    select_run(view, 2)
    view.load_older()
    view.refresh()
    assert seen and set(seen) <= {ListRuns, RunDetail, Overview}  # nothing was added, and nothing here can write
    view.close()


# -- stale replies and pagination over a real database thread -----------------------------------------------------------------------------


class Gate:
    """Holds the database thread inside the first command that matches until released."""

    def __init__(self, match):
        self.match = match
        self.entered = threading.Event()
        self.release = threading.Event()
        self.armed = False
        self.count = 0

    def __call__(self, command):
        if self.armed and self.match(command) and self.count == 0:
            self.count += 1
            self.entered.set()
            assert self.release.wait(30), "the test never released the gate"


def seeded(db_path, tmp_path, runs=8):
    store = Store.open(db_path)
    a = lib(store, tmp_path)["a.bin"][0]
    for _ in range(runs):
        single(store, a, "MATCH", ABC, 3)
    store.close()


def test_selecting_another_run_while_a_detail_is_pending_never_shows_stale_files(app, tmp_path, db_path):
    store = Store.open(db_path)
    files = lib(store, tmp_path)
    ids = {name: record.id for name, (record, _) in files.items()}
    first = store.begin_multi_verification([ids["a.bin"]])
    store.end_verification(first.targets[0].run, END_CANCELLED)
    second = store.begin_multi_verification([ids["b.bin"], ids["c.bin"]])
    store.end_verification(second.targets[0].run, END_CANCELLED)
    store.close()
    gate = Gate(lambda command: isinstance(command, RunDetail))
    database = start_database(db_path, hooks=ExecutorHooks(before=gate))
    try:
        view = VerificationHistoryView(database)
        view.refresh()
        pump(app, lambda: view._runs)
        gate.armed = True
        select_run(view, second.run_id)  # its detail is requested and held on the database thread
        pump(app, lambda: gate.entered.is_set())
        assert view._detail_table.rowCount() == 0 and view._detail_cache is None and not view._note.isHidden()
        select_run(view, first.run_id)  # the user changes their mind; the first answer is now stale
        assert view._detail_table.rowCount() == 0 and f"#{first.run_id}" in view._summary_title.text()
        gate.release.set()
        pump(app, lambda: view._detail_table.rowCount() == 1)
        for _ in range(30):
            app.processEvents()
            time.sleep(0.002)
        names = [view.detail_text(r, 0) for r in range(view._detail_table.rowCount())]
        assert names == ["a.bin"] and f"#{first.run_id}" in view._summary_title.text()  # never the other run's b.bin / c.bin
        assert view._note.isHidden()
        view.close()
    finally:
        stop_database(app, database)


def test_a_refresh_and_load_older_that_overlap_keep_the_selection_and_neither_repeat_nor_lose_runs(app, tmp_path, db_path, monkeypatch):
    monkeypatch.setattr(history_view, "PAGE_SIZE", 3)
    seeded(db_path, tmp_path, runs=8)
    gate = Gate(lambda command: isinstance(command, ListRuns) and command.before_id is not None)
    database = start_database(db_path, hooks=ExecutorHooks(before=gate))
    try:
        view = VerificationHistoryView(database)
        view.refresh()
        pump(app, lambda: view._runs)
        select_run(view, 7)
        gate.armed = True
        view.load_older()  # the older page is requested and held ...
        pump(app, lambda: gate.entered.is_set())
        view.refresh()  # ... while a refresh is requested behind it
        gate.release.set()
        pump(app, lambda: view._database_idle() if hasattr(view, "_database_idle") else database.pending == 0)
        ids = [run.run_id for run in view._runs]
        assert len(ids) == len(set(ids))  # no run twice
        assert ids == list(range(ids[0], ids[0] - len(ids), -1))  # and none skipped inside what is shown
        assert view.selected_run_id() == 7  # the selection survived both
        assert view._count_label.text().startswith(f"Showing {len(ids)} run")
        while view._more_available:  # everything older is still reachable
            before = len(view._runs)
            view.load_older()
            pump(app, lambda: database.pending == 0)
            assert len(view._runs) > before
        final = [run.run_id for run in view._runs]
        assert final == [8, 7, 6, 5, 4, 3, 2, 1]
        view.close()
    finally:
        stop_database(app, database)
