"""The Dashboard (U7): the landing page. Its numbers and what they mean, its states, its navigation, and that it only reads.

Synthetic files and disposable databases only."""

import time

import pytest
from PySide6.QtWidgets import QApplication

from history_support import ABC
from test_history_view import build_every_kind, lib, single
from hash_helper.dashboard import ATTENTION_LIMIT, DISCLAIMER, DashboardView, compute_stats
from hash_helper.dbcommands import ListRuns, LoadList
from hash_helper.dbthread import ExecutorHooks, InlineDatabase
from hash_helper.main_window import PAGE_DASHBOARD, PAGE_DISCOVERY, PAGE_FILES, PAGE_HISTORY, MainWindow
from hash_helper.storage import (
    ATTEMPT_ABORTED,
    ATTEMPT_CANCELLED,
    ATTEMPT_NO_COMPLETION,
    END_CANCELLED,
    FileHistory,
    StorageError,
    RegisteredFile,
    RunOverview,
    StoredResult,
    Store,
)
from hash_helper.ui import tokens as tk


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "appdata" / "dashboard.db"


@pytest.fixture
def store(db_path):
    s = Store.open(db_path)
    yield s
    s.close()


# -- the numbers: built from plain records, no database --------------------------------------------------------------------------------


def record(file_id, baseline=True, name=None):
    return RegisteredFile(
        file_id, f"C:\\lib\\{name or f'f{file_id}.bin'}", name or f"f{file_id}.bin", 3, "2026-12-01T00:00:00+00:00",
        ABC if baseline else None, "2026-12-01T00:00:00+00:00" if baseline else None, 3 if baseline else None,
    )


def result(file_id, run_id, outcome, at="2026-12-02T10:00:00+00:00"):
    return StoredResult(run_id * 100 + file_id, run_id, file_id, 1, outcome, None, None, None, None, at)


def history(file_id, run_id, state, definitive=None, at="2026-12-02T10:00:00+00:00"):
    """A file's stored history: its newest attempt (``state``, in ``run_id``) and its newest definitive result, if any."""
    return FileHistory(file_id, run_id, state, at, None, definitive, definitive)


def test_every_file_is_counted_exactly_once_and_the_counts_add_up_to_the_total():
    records = [record(i) for i in range(1, 10)] + [record(10, baseline=False)]
    hist = {
        1: history(1, 5, "MATCH", result(1, 5, "MATCH")),
        2: history(2, 5, "CHANGED", result(2, 5, "CHANGED")),
        3: history(3, 5, "MISSING", result(3, 5, "MISSING")),
        4: history(4, 5, "INACCESSIBLE", result(4, 5, "INACCESSIBLE")),
        5: history(5, 6, ATTEMPT_CANCELLED, result(5, 3, "MATCH")),  # a newer attempt that produced nothing
        6: history(6, 6, "INCOMPLETE", None),
        # 7, 8, 9: no history at all (they have baselines); 10: registered without a baseline
    }
    stats = compute_stats(records, hist)
    assert stats.total == 10 and stats.counted == 10
    assert (stats.changed, stats.missing, stats.inaccessible, stats.matched) == (1, 1, 1, 1)
    assert stats.not_finished == 2 and stats.never_verified == 3 and stats.no_baseline == 1


def test_never_verified_means_no_attempt_was_ever_recorded_and_excludes_any_file_with_a_result():
    records = [record(1), record(2), record(3), record(4, baseline=False)]
    hist = {
        2: history(2, 1, "MATCH", result(2, 1, "MATCH")),  # has a recorded result
        3: history(3, 2, ATTEMPT_CANCELLED, None),  # attempted, nothing recorded: not "never"
    }
    stats = compute_stats(records, hist)
    assert stats.never_verified == 1  # file 1 only
    assert stats.matched == 1 and stats.not_finished == 1 and stats.no_baseline == 1


def test_a_newer_unfinished_attempt_is_never_hidden_behind_an_older_definitive_result():
    records = [record(1), record(2), record(3), record(4)]
    hist = {
        1: history(1, 7, ATTEMPT_CANCELLED, result(1, 2, "MATCH")),
        2: history(2, 7, ATTEMPT_ABORTED, result(2, 2, "CHANGED")),
        3: history(3, 7, "INCOMPLETE", result(3, 2, "MISSING")),
        4: history(4, 7, ATTEMPT_NO_COMPLETION, result(4, 2, "INACCESSIBLE")),
    }
    stats = compute_stats(records, hist)
    assert (stats.matched, stats.changed, stats.missing, stats.inaccessible) == (0, 0, 0, 0)  # none is shown as its old result
    assert stats.not_finished == 4
    assert (stats.not_finished_with_older_match, stats.not_finished_with_older_problem) == (1, 3)
    older = {item.file_id: item for item in stats.attention}
    assert set(older) == {2, 3, 4} and all(item.older_than_latest_attempt for item in older.values())
    assert older[2].latest_attempt == ATTEMPT_ABORTED  # and the newer attempt is named


def test_changed_missing_and_inaccessible_stay_distinct_and_order_by_kind_then_recency():
    records = [record(i) for i in range(1, 6)]
    hist = {
        1: history(1, 3, "MISSING", result(1, 3, "MISSING", "2026-12-02T09:00:00+00:00")),
        2: history(2, 3, "CHANGED", result(2, 3, "CHANGED", "2026-12-01T09:00:00+00:00")),
        3: history(3, 3, "INACCESSIBLE", result(3, 3, "INACCESSIBLE", "2026-12-02T08:00:00+00:00")),
        4: history(4, 3, "CHANGED", result(4, 3, "CHANGED", "2026-12-02T07:00:00+00:00")),
        5: history(5, 3, "MATCH", result(5, 3, "MATCH")),
    }
    stats = compute_stats(records, hist)
    assert [(item.file_id, item.outcome) for item in stats.attention] == [
        (4, "CHANGED"), (2, "CHANGED"), (1, "MISSING"), (3, "INACCESSIBLE"),
    ]  # Changed (newest first), then Missing, then Inaccessible; a MATCH is never an issue
    assert (stats.changed, stats.missing, stats.inaccessible) == (2, 1, 1)


def test_the_most_recent_verification_result_is_the_newest_definitive_check_of_any_outcome():
    records = [record(1), record(2), record(3)]
    hist = {
        1: history(1, 2, "MATCH", result(1, 2, "MATCH", "2026-12-01T10:00:00+00:00")),
        2: history(2, 2, "CHANGED", result(2, 2, "CHANGED", "2026-12-02T12:30:00+00:00")),  # the newest check, and a CHANGED
        3: history(3, 9, "INCOMPLETE", None, "2026-12-03T00:00:00+00:00"),  # a newer attempt, but not a result
    }
    stats = compute_stats(records, hist)
    assert stats.last_result_at == "2026-12-02T12:30:00+00:00" and stats.last_result_outcome == "CHANGED"
    assert compute_stats([record(1)], {}).last_result_at is None  # nothing recorded: no time is made up


# -- the view: states ----------------------------------------------------------------------------------------------------------------


def tile_values(view):
    return {key: tile.number.text() for key, tile in view.tiles.items()}


def test_the_view_starts_in_the_loading_state_and_has_distinct_states_for_the_rest(app):
    view = DashboardView()
    assert view.kind() == view.LOADING and view._state._title.text() == "Loading the Dashboard…"
    view.set_unavailable()
    assert view.kind() == view.UNAVAILABLE and view._state._title.text() == "Storage is unavailable"
    view.set_failed("locked")
    assert view.kind() == view.FAILED and "locked" in view._state.text() and "none are assumed" in view._state.text()
    view.set_library([], {})
    assert view.kind() == view.EMPTY and view._state._title.text() == "No files are registered yet"
    assert view._state.action_button().text() == "Discover Folder…"
    titles = set()
    for state in (view.set_loading, view.set_unavailable, lambda: view.set_failed("x"), lambda: view.set_library([], {})):
        state()
        titles.add(view._state._title.text())
        assert not view._disclaimer.isVisibleTo(view)  # no figures, so nothing to qualify
        assert view.stats() is None
    assert len(titles) == 4


def test_a_library_with_no_verification_history_is_a_normal_dashboard_with_its_own_wording(app):
    view = DashboardView()
    view.set_library([record(1), record(2), record(3, baseline=False)], {})
    view.set_latest_run(None)
    assert view.kind() == view.CONTENT
    assert tile_values(view)["total"] == "3" and tile_values(view)["never_verified"] == "2" and tile_values(view)["no_baseline"] == "1"
    assert tile_values(view)["matched"] == "0"
    assert "No verification has been recorded yet" in view._run_empty.text()
    assert "No file has a recorded verification result yet" in view._last_result.text()
    assert "No file has a recorded Changed, Missing or Inaccessible result" in view._attention_empty.text()
    assert not view.open_files_button.isEnabled()


def test_unreadable_history_shows_the_total_and_unavailable_never_zero(app):
    view = DashboardView()
    view.set_library([record(1), record(2)], None, "The database is locked.")
    values = tile_values(view)
    assert values["total"] == "2"
    assert all(values[k] == "—" for k in values if k != "total")  # not "0": unknown is not none
    assert not view._problem.isHidden() and "could not be loaded: The database is locked." in view._problem.text()
    assert "not as zero" in view._problem.text()
    assert "could not be worked out" in view._attention_empty.text().replace("It could not be worked out", "could not be worked out")
    assert not view.open_files_button.isEnabled() and view.stats() is None


def test_the_latest_run_is_read_separately_and_its_failure_does_not_blank_the_rest(app):
    view = DashboardView()
    hist = {1: history(1, 2, "CHANGED", result(1, 2, "CHANGED"))}
    view.set_library([record(1), record(2)], hist)
    assert "Reading the latest run" in view._run_empty.text()  # not known yet: say so, show no run
    view.set_latest_run(None, "The database is locked.")
    assert "could not be read: The database is locked." in view._run_empty.text()
    assert tile_values(view)["changed"] == "1" and tile_values(view)["never_verified"] == "1"  # the other figures are still there
    assert not view._run_box.isVisibleTo(view)


def run(run_id=3, state=None, ended=None, scope="multi_file", targets=5, counts=None):
    return RunOverview(run_id, scope, "2026-12-02T08:00:00+00:00", state, None, ended, targets, counts or {})


def test_the_latest_run_card_uses_the_recorded_state_and_never_invents_a_completion(app):
    view = DashboardView()
    view.set_library([record(1)], {})
    view.set_latest_run(run(state=None))
    assert view._run_heading.text() == "Run #3 · Multiple files" and view._run_chip.label() == "No completion recorded"
    assert view._run_chip.status_key() == tk.NEVER and "cannot tell" in view._run_tail.text()
    view.set_active_run(3)
    assert view._run_chip.label() == "In progress (this window)"
    view.set_active_run(None)
    view.set_latest_run(run(state=END_CANCELLED, ended="2026-12-02T09:00:00+00:00", counts={"MATCH": 2}))
    assert view._run_chip.label() == "Cancelled" and view._run_counts.text() == "5 files targeted · 2 with a saved result · 3 without a result"
    assert "UTC" in view._run_started.toolTip()


def test_the_historical_notice_is_always_shown_with_the_figures_and_never_uses_success_styling(app):
    view = DashboardView()
    view.set_library([record(1)], {1: history(1, 1, "MATCH", result(1, 1, "MATCH"))})
    assert view._disclaimer.text() == DISCLAIMER and not view._disclaimer.isHidden()
    for phrase in ("RECORDED", "not a check made now", "not a fresh verification", "Verify All Registered Files"):
        assert phrase in DISCLAIMER
    matched = view.tiles["matched"]
    assert matched.label == "Matched (recorded)" and matched.chip.status_key() == tk.MATCHED  # the muted, neutral style
    assert "not a fresh check" in matched.caption.text() and "History" in matched.caption.text()
    assert "green" not in {s for s in dir(tk) if s.lower() == "green"}  # there is no success colour to use
    assert not any(word in view.tiles["changed"].caption.text().lower() for word in ("corrupt", "tamper"))
    assert not any(word in DISCLAIMER.lower() for word in ("corrupt", "tamper", "healthy", "safe"))


# -- needs attention -----------------------------------------------------------------------------------------------------------------


def test_needs_attention_is_compact_marks_older_results_and_navigates(app):
    records = [record(i) for i in range(1, 11)]
    hist = {i: history(i, 4, "CHANGED", result(i, 4, "CHANGED")) for i in range(1, 9)}
    hist[9] = history(9, 6, ATTEMPT_CANCELLED, result(9, 2, "MISSING"))
    view = DashboardView()
    view.set_library(records, hist)
    table = view._attention_table
    assert table.rowCount() == ATTENTION_LIMIT and view._attention_count.text() == "9 files"
    assert "3 more are in the Registered files page" in view._attention_more.text()
    assert view.tiles["changed"].number.text() == "8"
    seen = []
    view.showFiles.connect(seen.append)
    view._attention_table.cellDoubleClicked.emit(0, 0)
    assert seen == [(view._attention_ids[0],)]  # one file
    view.open_files_button.click()
    assert seen[1] == tuple(item.file_id for item in view.stats().attention) and len(seen[1]) == 9  # every one, not only the rows shown
    older = DashboardView()
    older.set_library([record(1)], {1: history(1, 6, ATTEMPT_CANCELLED, result(1, 2, "MISSING"))})
    cell = older._attention_table.item(0, 0)
    assert cell.text() == "Missing, older than the latest attempt" and "newer attempt" in cell.toolTip()
    assert "not the file's current state" in cell.toolTip()


# -- the window: startup, navigation, actions and reads ----------------------------------------------------------------------------------


class Recorder:
    def __init__(self):
        self.types = []

    def __call__(self, command):
        self.types.append(type(command))


def recording_window(store):
    recorder = Recorder()
    database = InlineDatabase(store, hooks=ExecutorHooks(before=recorder))
    window = MainWindow(database=database)
    window.show()
    return window, recorder


def test_the_application_opens_on_the_dashboard_and_navigation_stays_consistent(app, store, tmp_path):
    build_every_kind(store, tmp_path)
    window = MainWindow(store=store)
    window.show()
    try:
        assert window._tabs.currentIndex() == PAGE_DASHBOARD and window._rail.current() == PAGE_DASHBOARD
        assert window._header.title() == "Dashboard" and window._tabs.currentWidget() is window._dashboard
        assert [window._rail.button(i).text() for i in range(7)] == ["Dashboard", "Registered files", "Folder discovery", "Verification history", "Activity", "Backup", "Settings"]
        for page in (PAGE_FILES, PAGE_DISCOVERY, PAGE_HISTORY, PAGE_DASHBOARD):
            window._rail.button(page).click()
            assert window._tabs.currentIndex() == page and window._rail.current() == page
        window._tabs.setCurrentIndex(PAGE_HISTORY)  # a programmatic change moves the rail too
        assert window._rail.current() == PAGE_HISTORY and window._header.title() == "Verification history"
    finally:
        window.close()


def test_the_window_feeds_the_dashboard_from_the_stored_history(app, store, tmp_path):
    build_every_kind(store, tmp_path)
    window = MainWindow(store=store)
    try:
        view = window._dashboard
        stats = view.stats()
        assert view.kind() == view.CONTENT and stats.total == 3 and stats.counted == 3
        # a: MISSING in run 4, then attempted again in run 5 (no end record); b: INCOMPLETE only; c: CHANGED, then runs with no result
        assert (stats.not_finished, stats.never_verified, stats.matched, stats.changed) == (3, 0, 0, 0)
        assert (stats.not_finished_with_older_match, stats.not_finished_with_older_problem) == (0, 2)
        assert [(i.file_name, i.outcome, i.older_than_latest_attempt) for i in stats.attention] == [
            ("c.bin", "CHANGED", True), ("a.bin", "MISSING", True),
        ]
        assert view._run_heading.text() == "Run #5 · Multiple files" and view._run_chip.label() == "No completion recorded"
        assert stats.last_result_outcome in ("MATCH", "CHANGED", "MISSING") and stats.last_result_at is not None
    finally:
        window.close()


def test_opening_the_dashboard_reads_only_and_starts_nothing(app, store, tmp_path):
    build_every_kind(store, tmp_path)
    window, recorder = recording_window(store)
    try:
        window._tabs.setCurrentIndex(PAGE_FILES)
        window._tabs.setCurrentIndex(PAGE_DASHBOARD)
        window._dashboard.set_active_run(None)
        QApplication.processEvents()
        assert recorder.types and set(recorder.types) <= {LoadList, ListRuns}  # the two existing reads; nothing else exists
        assert not window._busy() and window._thread is None and window._batch is None and window._verifier is None
        assert window._verify_run is None and window._db_ops == 0
    finally:
        window.close()


def test_the_dashboard_adds_no_database_writes_and_leaves_every_stored_row_alone(app, store, tmp_path, db_path):
    from history_support import HISTORY_TABLES, full_dump

    build_every_kind(store, tmp_path)
    tables = ["registered_files", "baselines", *HISTORY_TABLES]
    before = full_dump(db_path, tables)
    window = MainWindow(store=store)
    try:
        window._dashboard.open_files_button.click()
        window._dashboard.open_history_button.click()
        window._tabs.setCurrentIndex(PAGE_DASHBOARD)
        QApplication.processEvents()
    finally:
        window.close()
    assert full_dump(db_path, tables) == before


def test_the_dashboard_buttons_navigate_only(app, store, tmp_path):
    files = build_every_kind(store, tmp_path)
    window = MainWindow(store=store)
    window.show()
    try:
        window._dashboard.open_history_button.click()
        assert window._tabs.currentIndex() == PAGE_HISTORY
        window._tabs.setCurrentIndex(PAGE_DASHBOARD)
        window._dashboard.open_files_button.click()  # the files that need attention, looked at in the Registered files page
        assert window._tabs.currentIndex() == PAGE_FILES
        assert sorted(r.file_name for r in window._list.selected_records()) == ["a.bin", "c.bin"]
        assert window._list_status_filter.currentIndex() == 0 and window._list_search.text() == ""  # nothing is hidden by a filter
        assert not window._busy()
    finally:
        window.close()


def test_the_existing_actions_are_the_headers_and_run_their_original_workflows(app, store, tmp_path, monkeypatch):
    calls = []
    monkeypatch.setattr(MainWindow, "verify_all_registered", lambda self: calls.append("verify all"))
    monkeypatch.setattr(MainWindow, "choose_file", lambda self: calls.append("select file"))
    monkeypatch.setattr(MainWindow, "choose_folder", lambda self: calls.append("discover folder"))
    window = MainWindow(store=store)
    window.show()
    try:
        assert window._tabs.currentIndex() == PAGE_DASHBOARD
        actions = [window._header.actions.itemAt(i).widget() for i in range(window._header.actions.count())]
        assert actions == [window._select_button, window._discover_button, window._list_verify_all_button]
        assert window._list_verify_all_button.isVisibleTo(window) and window._list_verify_all_button.property("role") == "primary"
        window._select_button.click()
        window._discover_button.click()
        lib(store, tmp_path)  # a registered library, so that Verify All is enabled
        window.refresh_list()
        QApplication.processEvents()
        window._list_verify_all_button.click()
        window._dashboard.discoverRequested.emit()  # the empty state's action is the same workflow
        assert calls == ["select file", "discover folder", "verify all", "discover folder"]
    finally:
        window.close()


def test_an_empty_library_and_an_unavailable_database_have_their_own_dashboard_states(app, store):
    window = MainWindow(store=store)
    try:
        assert window._dashboard.kind() == DashboardView.EMPTY
    finally:
        window.close()
    plain = MainWindow()
    try:
        assert plain._dashboard.kind() == DashboardView.UNAVAILABLE and plain._tabs.currentIndex() == PAGE_DASHBOARD
    finally:
        plain.close()


def test_a_history_that_cannot_be_read_does_not_make_the_dashboard_look_complete(app, store, tmp_path, monkeypatch):
    lib(store, tmp_path)
    monkeypatch.setattr(store, "verification_overview", lambda *a, **k: (_ for _ in ()).throw(StorageError("locked")))
    window = MainWindow(store=store)
    try:
        view = window._dashboard
        assert view.kind() == view.CONTENT and view.stats() is None
        assert tile_values(view)["total"] == "3" and tile_values(view)["never_verified"] == "—"
        assert not view._problem.isHidden()
    finally:
        window.close()


def test_a_list_that_cannot_be_read_gives_the_failed_state_not_zeros(app, store, monkeypatch):

    monkeypatch.setattr(store, "list_registered", lambda *a, **k: (_ for _ in ()).throw(StorageError("locked")))
    window = MainWindow(store=store)
    try:
        assert window._dashboard.kind() == DashboardView.FAILED and window._dashboard.stats() is None
        assert "locked" in window._dashboard._state.text()
    finally:
        window.close()


def test_the_dashboard_follows_a_new_verification_result(app, store, tmp_path):
    files = lib(store, tmp_path)
    window = MainWindow(store=store)
    try:
        assert window._dashboard.stats().never_verified == 3
        a = files["a.bin"][0]
        single(store, a, "CHANGED", "f" * 64, 9)  # a result recorded behind the window's back, then the usual refresh
        window.refresh_list()
        QApplication.processEvents()
        stats = window._dashboard.stats()
        assert (stats.changed, stats.never_verified, stats.counted) == (1, 2, 3)
        assert [i.file_name for i in stats.attention] == ["a.bin"]
    finally:
        window.close()
