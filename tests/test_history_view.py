"""Verification History tab (Slice 11): the read-only queries, the view, and the proof that viewing writes nothing.

Synthetic files and disposable databases only.
"""

import sqlite3

import pytest
from PySide6.QtWidgets import QApplication, QPushButton, QAbstractItemView

from batch_support import StatementLog, check_integrity
from history_support import ABC, HELLO, full_dump, history_counts, open_runs, rows
from multi_support import ControlledHash, make_library, pump_until, wait_run
from hash_helper import history_view, main_window
from hash_helper.hashing import hash_file
from hash_helper.history_view import (
    NO_HISTORY,
    NO_STORAGE,
    PAGE_SIZE,
    VerificationHistoryView,
    breakdown_text,
    outcome_text,
    run_summary,
    standing_text,
    state_text,
)
from hash_helper.main_window import PAGE_FILES, MainWindow
from hash_helper.storage import (
    END_ABORTED,
    END_CANCELLED,
    RunDetailRow,
    StorageError,
    Store,
)

OTHER = "0" * 64


@pytest.fixture(scope="session")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "appdata" / "history_view.db"


@pytest.fixture
def store(db_path):
    s = Store.open(db_path)
    yield s
    s.close()


def lib(store, tmp_path, names=("a.bin", "b.bin", "c.bin")):
    data = {"a.bin": b"abc", "b.bin": b"hello", "c.bin": b"abc"}
    return make_library(store, tmp_path, [(n, data[n], True) for n in names])


def single(store, record, outcome, sha=None, size=None, reason=None, detail=None):
    run = store.begin_verification(record.id, record.baseline_sha256)
    store.record_verification_result(run, outcome, current_sha256=sha, current_size=size, reason=reason, detail=detail)
    return run


def multi(store, records):
    started = store.begin_multi_verification([r.id for r in records])
    return started


def build_every_kind(store, tmp_path):
    """One run of each kind: completed single, completed multi (with INCOMPLETE), cancelled partial, aborted partial, open."""
    files = lib(store, tmp_path)
    a, b, c = (files[n][0] for n in ("a.bin", "b.bin", "c.bin"))
    single(store, a, "MATCH", ABC, 3, detail="matches")  # run 1: completed, single file
    started = multi(store, [a, b, c])  # run 2: completed multi with an INCOMPLETE result
    t = started.targets
    store.record_verification_result(t[0].run, "MATCH", current_sha256=ABC, current_size=3, complete_run=False)
    store.record_verification_result(t[1].run, "INCOMPLETE", reason="changed", detail="changed while read", complete_run=False)
    store.record_verification_result(t[2].run, "CHANGED", current_sha256=OTHER, current_size=9, detail="differs")
    started = multi(store, [a, b, c])  # run 3: cancelled after one result
    store.record_verification_result(started.targets[0].run, "MATCH", current_sha256=ABC, current_size=3, complete_run=False)
    store.end_verification(started.targets[0].run, END_CANCELLED)
    started = multi(store, [a, b, c])  # run 4: aborted after one result
    store.record_verification_result(started.targets[0].run, "MISSING", reason="missing", complete_run=False)
    store.end_verification(started.targets[0].run, END_ABORTED, "result_not_saved")
    multi(store, [a, b])  # run 5: no end record
    return files


def all_text(view):
    """Every piece of text the view shows (cells, tooltips, summary, banner, placeholder)."""
    out = [view._banner.text(), view._placeholder.text(), view._summary.text(), view._summary_title.text(),
           view._counts_value.text(), view._started_value.text(), view._ended_value.text(), view._note.text()]
    for table in (view._runs_table, view._detail_table):
        for r in range(table.rowCount()):
            for c in range(table.columnCount()):
                item = table.item(r, c)
                if item:
                    out += [item.text(), item.toolTip()]
    return "\n".join(out)


# -- the read-only queries ---------------------------------------------------------------------------------------------------


def test_an_empty_history_lists_nothing(store):
    assert store.list_verification_runs() == [] and store.verification_run_detail(1) == []


def test_runs_come_newest_first_with_counts_states_and_scope(store, tmp_path):
    build_every_kind(store, tmp_path)
    runs = store.list_verification_runs()
    assert [r.run_id for r in runs] == [5, 4, 3, 2, 1]  # by id, newest first
    by = {r.run_id: r for r in runs}
    assert (by[1].scope, by[1].state, by[1].targets, by[1].counts) == ("single_file", "completed", 1, {"MATCH": 1})
    assert (by[2].scope, by[2].state, by[2].targets) == ("multi_file", "completed", 3)
    assert by[2].counts == {"MATCH": 1, "INCOMPLETE": 1, "CHANGED": 1} and by[2].without_result == 0
    assert (by[3].state, by[3].saved, by[3].without_result) == ("cancelled", 1, 2)
    assert (by[4].state, by[4].end_reason, by[4].saved, by[4].without_result) == ("aborted", "result_not_saved", 1, 2)
    assert (by[5].state, by[5].end_reason, by[5].ended_at, by[5].saved, by[5].without_result) == (None, None, None, 0, 2)
    assert by[1].ended_at is not None and by[1].started_at


def test_paging_uses_a_cursor_and_never_repeats_a_run(store, tmp_path):
    f = lib(store, tmp_path)["a.bin"][0]
    for _ in range(7):
        single(store, f, "MATCH", ABC, 3)
    first = store.list_verification_runs(limit=3)
    second = store.list_verification_runs(limit=3, before_id=first[-1].run_id)
    third = store.list_verification_runs(limit=3, before_id=second[-1].run_id)
    assert [r.run_id for r in first + second + third] == [7, 6, 5, 4, 3, 2, 1]
    assert store.list_verification_runs(limit=3, before_id=1) == []


def test_run_detail_lists_targets_in_processing_order_with_and_without_results(store, tmp_path):
    build_every_kind(store, tmp_path)
    detail = store.verification_run_detail(3)
    assert [d.file_name for d in detail] == ["a.bin", "b.bin", "c.bin"]
    assert detail[0].result.outcome == "MATCH" and detail[1].result is None and detail[2].result is None
    assert all(isinstance(d, RunDetailRow) for d in detail)
    first = detail[0]
    assert first.baseline_sha256 == ABC and first.baseline_origin == "initial_registration" and first.path.endswith("a.bin")


def test_the_run_detail_shows_the_baseline_the_run_recorded(store, tmp_path):
    files = lib(store, tmp_path)
    a = files["a.bin"][0]
    run = single(store, a, "MATCH", ABC, 3)
    row = store.verification_run_detail(run.run_id)[0]
    assert row.baseline_id == run.baseline_id and row.result.baseline_id == run.baseline_id


def test_a_filtered_overview_asks_in_batches_and_never_scans_everything(store, tmp_path):
    f = lib(store, tmp_path)["a.bin"][0]
    single(store, f, "MATCH", ABC, 3)
    log = StatementLog(store)
    overview = store.verification_overview(list(range(1, 1201)))  # 1,200 ids: three batches of at most 500
    log.restore()
    assert list(overview) == [f.id]
    assert log.count("SELECT t.file_id") == 3  # one filtered query per batch, not a full-history scan


# -- READ-ONLY: viewing writes nothing ---------------------------------------------------------------------------------------


READ_ONLY_ACTIONS = {sqlite3.SQLITE_READ, sqlite3.SQLITE_SELECT, sqlite3.SQLITE_FUNCTION}


class ReadOnlyProof:
    """While active: a SQLite authorizer refuses everything except reads, and the connection is query_only."""

    def __init__(self, store, db_path):
        self.store, self.db_path = store, db_path
        self.denied = []

    def __enter__(self):
        self.before = full_dump(self.db_path)
        self.changes = self.store._conn.total_changes
        self.store._conn.execute("PRAGMA query_only = ON")  # a write would raise even without the authorizer
        self.store._conn.set_authorizer(self._authorizer)  # and the authorizer refuses everything but reads
        return self

    def _authorizer(self, action, *args):
        if action in READ_ONLY_ACTIONS:
            return sqlite3.SQLITE_OK
        self.denied.append((action, args))
        return sqlite3.SQLITE_DENY

    def __exit__(self, *exc):
        self.store._conn.set_authorizer(None)
        self.store._conn.execute("PRAGMA query_only = OFF")
        return False

    def assert_nothing_was_written(self):
        assert self.denied == [], f"the view tried to do more than read: {self.denied}"
        assert self.store._conn.total_changes == self.changes
        assert full_dump(self.db_path) == self.before


def exercise_everything(view, store):
    """Every operation the view offers."""
    view.refresh()
    for row in range(view._runs_table.rowCount()):
        view._runs_table.selectRow(row)
    view.load_older()
    view.set_active_run(5)
    view.set_active_run(None)
    view.refresh()
    store.list_verification_runs(5)
    store.verification_run_detail(2)
    store.verification_overview()
    store.verification_overview([1, 2, 3])


def test_viewing_history_never_writes_to_the_database(app, store, db_path, tmp_path, monkeypatch):
    build_every_kind(store, tmp_path)
    for name in ("a.bin", "b.bin", "c.bin"):  # files that changed or vanished must not matter either
        (tmp_path / "lib" / name).write_bytes(b"completely different")
    (tmp_path / "lib" / "c.bin").unlink()

    def refuse(*a, **k):
        raise AssertionError("viewing history must never hash a file")

    monkeypatch.setattr(main_window, "hash_file", refuse)
    view = VerificationHistoryView(store)
    with ReadOnlyProof(store, db_path) as proof:
        exercise_everything(view, store)
    proof.assert_nothing_was_written()
    check_integrity(db_path)


def test_query_only_is_a_real_guard_not_just_a_test_convention(store, db_path, tmp_path):
    """Sanity check of the proof itself: with the same guards on, an actual write IS refused."""
    build_every_kind(store, tmp_path)
    with ReadOnlyProof(store, db_path) as proof:
        with pytest.raises(sqlite3.DatabaseError):
            store._conn.execute("INSERT INTO verification_runs (scope, started_at) VALUES ('single_file', 't')")
        assert proof.denied  # the authorizer saw it
    assert history_counts(db_path) == (5, 12, 6, 4)  # and it did not happen


def test_the_view_offers_no_way_to_change_anything(app, store, tmp_path):
    build_every_kind(store, tmp_path)
    view = VerificationHistoryView(store)
    view.refresh()
    assert sorted(b.text() for b in view.findChildren(QPushButton)) == ["Load Older Runs", "Refresh History"]
    for table in (view._runs_table, view._detail_table):
        assert table.editTriggers() == QAbstractItemView.EditTrigger.NoEditTriggers
        assert table.selectionMode() == QAbstractItemView.SelectionMode.SingleSelection


def test_viewing_does_not_touch_registrations_baselines_or_the_registered_files_list(app, store, db_path, tmp_path):
    build_every_kind(store, tmp_path)
    w = MainWindow(store=store)
    w.show()
    try:
        before_rows = [[w._list.cell_text(r, c) for c in range(5)] for r in range(w._list.rowCount())]
        tables = full_dump(db_path, ["registered_files", "baselines"])
        w._tabs.setCurrentWidget(w._history_view)
        w._history_view._runs_table.selectRow(0)
        w._tabs.setCurrentIndex(PAGE_FILES)
        assert [[w._list.cell_text(r, c) for c in range(5)] for r in range(w._list.rowCount())] == before_rows
        assert full_dump(db_path, ["registered_files", "baselines"]) == tables
    finally:
        w.close()


# -- the view ---------------------------------------------------------------------------------------------------------------


def test_empty_history_shows_a_clear_placeholder(app, store):
    view = VerificationHistoryView(store)
    view.refresh()
    assert view._placeholder.text() == NO_HISTORY == "No verification has been recorded yet."
    assert not view._master_detail.isVisibleTo(view) and view._runs_table.rowCount() == 0
    assert VerificationHistoryView(None)._placeholder.text() == NO_STORAGE


def test_the_banner_says_what_the_view_is(app, store):
    view = VerificationHistoryView(store)
    assert "recorded at the time" in view._banner.text() and "not the Registered files status" in view._banner.text()
    assert "changes nothing" in view._banner.text()


def test_the_runs_table_shows_every_kind_of_run_newest_first(app, store, tmp_path):
    build_every_kind(store, tmp_path)
    view = VerificationHistoryView(store)
    view.refresh()
    assert view._runs_table.rowCount() == 5
    states = [view.run_text(r, 2) for r in range(5)]
    assert states == ["No completion recorded", "Aborted", "Cancelled", "Completed", "Completed"]
    assert [view.run_text(r, 1) for r in range(5)] == ["Multiple files"] * 4 + ["Single file"]
    assert [view.run_text(r, 3) for r in range(5)] == ["2", "3", "3", "3", "1"]  # targets
    assert [view.run_text(r, 4) for r in range(5)] == ["0", "1", "1", "3", "1"]  # saved results
    assert [view.run_text(r, 5) for r in range(5)] == ["—", "1 MISSING", "1 MATCH", "1 MATCH, 1 CHANGED, 1 could not be completed", "1 MATCH"]
    assert [view.run_text(r, 6) for r in range(5)] == ["2", "2", "2", "0", "0"]  # without a result
    assert view.run_text(0, 7) == "—" and view.run_text(4, 7) != "—"  # an open run has no end time
    assert view._runs_table.item(0, 2).toolTip().startswith("A verification was started and no completion was recorded")
    assert view._runs_table.item(1, 2).toolTip() == "Aborted because a result could not be saved."


def test_the_view_never_claims_a_crash_or_an_interruption(app, store, tmp_path):
    build_every_kind(store, tmp_path)
    view = VerificationHistoryView(store)
    view.refresh()
    seen = []
    for row in range(5):
        view._runs_table.selectRow(row)
        seen.append(all_text(view))
    text = "\n".join(seen).lower()
    for word in ("crash", "interrupt", "abandon", "died", "killed"):
        assert word not in text, word


def test_an_open_run_shows_no_completion_recorded_and_its_targets_have_no_result(app, store, tmp_path):
    build_every_kind(store, tmp_path)
    view = VerificationHistoryView(store)
    view.refresh()
    view._runs_table.selectRow(0)
    assert "No completion recorded." in view._summary.text() and "cannot tell" in view._summary.text()
    assert [view.detail_text(r, 2) for r in range(2)] == ["No result recorded"] * 2
    assert [view.detail_text(r, 3) for r in range(2)] == ["—", "—"]  # no check time was invented


def test_a_run_this_window_is_running_is_labelled_in_progress_but_other_open_runs_are_not(app, store, tmp_path):
    build_every_kind(store, tmp_path)
    view = VerificationHistoryView(store)
    view.refresh()
    view.set_active_run(5)
    assert view.run_text(0, 2) == "In progress (this window)"
    view._runs_table.selectRow(0)
    assert "In progress in this window" in view._summary.text() and view.detail_text(0, 2) == "No result yet (run in progress)"
    view.set_active_run(None)
    assert view.run_text(0, 2) == "No completion recorded"


def test_cancelled_and_aborted_runs_show_saved_results_and_explicit_no_result_targets(app, store, tmp_path):
    build_every_kind(store, tmp_path)
    view = VerificationHistoryView(store)
    view.refresh()
    view._runs_table.selectRow(2)  # run 3: cancelled
    assert [view.detail_text(r, 2) for r in range(3)] == [
        "MATCH", "No result: not processed (run cancelled)", "No result: not processed (run cancelled)"
    ]
    assert "Cancelled:" in view._summary.text() and "2 without a result" in view._counts_value.text()
    view._runs_table.selectRow(1)  # run 4: aborted
    assert [view.detail_text(r, 2) for r in range(3)] == [
        "MISSING", "No result: not processed (run aborted)", "No result: not processed (run aborted)"
    ]
    assert "Aborted: the application stopped the run because a result could not be saved" in view._summary.text()


def test_a_completed_run_shows_every_target_and_incomplete_is_not_a_verification(app, store, tmp_path):
    build_every_kind(store, tmp_path)
    view = VerificationHistoryView(store)
    view.refresh()
    view._runs_table.selectRow(3)  # run 2
    assert [view.detail_text(r, 0) for r in range(3)] == ["a.bin", "b.bin", "c.bin"]
    assert [view.detail_text(r, 2) for r in range(3)] == ["MATCH", "Could not be completed (not a definitive result)", "CHANGED"]
    assert view.detail_text(1, 6).startswith("Superseded") or view.detail_text(1, 6) == "Latest attempt (not a definitive result)"
    assert "changed while read" in view.detail_text(1, 7) and "reason: changed" in view.detail_text(1, 7)
    assert view.detail_text(2, 7).startswith("differs")
    assert view.detail_text(0, 3) != "—" and view.detail_text(0, 1).endswith("a.bin")


def test_details_show_the_recorded_values_not_current_ones(app, store, tmp_path):
    files = lib(store, tmp_path)
    a = files["a.bin"][0]
    single(store, a, "CHANGED", OTHER, 9, detail="the recorded difference")
    files["a.bin"][1].write_bytes(b"abc")  # the file now matches its baseline again...
    files["a.bin"][1].unlink()  # ...and then vanishes: neither may change what was recorded
    view = VerificationHistoryView(store)
    view.refresh()
    view._runs_table.selectRow(0)
    assert view.detail_text(0, 2) == "CHANGED" and view.detail_text(0, 5) == OTHER[:12] + "…"
    assert view._detail_table.item(0, 5).toolTip() == OTHER  # the full recorded hash
    assert view.detail_text(0, 4).startswith(ABC[:12]) and "at registration" in view.detail_text(0, 4)
    assert "the recorded difference" in view.detail_text(0, 7)
    assert ABC in view._detail_table.item(0, 4).toolTip()


def test_selection_survives_a_refresh_and_new_runs_appear(app, store, tmp_path):
    files = lib(store, tmp_path)
    a = files["a.bin"][0]
    single(store, a, "MATCH", ABC, 3)
    single(store, a, "MATCH", ABC, 3)
    view = VerificationHistoryView(store)
    view.refresh()
    view._runs_table.selectRow(1)  # run 1
    assert view.selected_run_id() == 1
    single(store, a, "MATCH", ABC, 3)
    view.refresh()
    assert view._runs_table.rowCount() == 3 and view.selected_run_id() == 1 and view.run_text(0, 0)  # run 3 now on top


def test_older_runs_load_on_request(app, store, tmp_path):
    a = lib(store, tmp_path)["a.bin"][0]
    total = PAGE_SIZE + 5
    for _ in range(total):
        single(store, a, "MATCH", ABC, 3)
    view = VerificationHistoryView(store)
    view.refresh()
    assert view._runs_table.rowCount() == PAGE_SIZE and view._older_button.isEnabled()
    assert view.selected_run_id() is None
    view.load_older()
    assert view._runs_table.rowCount() == total and not view._older_button.isEnabled()
    ids = [view._runs[r].run_id for r in range(total)]
    assert ids == sorted(ids, reverse=True) and len(set(ids)) == total
    view.refresh()  # a refresh keeps as many runs as are already shown
    assert view._runs_table.rowCount() == total


def test_a_history_that_cannot_be_read_is_reported_not_shown_as_empty(app, store, tmp_path, monkeypatch):
    build_every_kind(store, tmp_path)
    view = VerificationHistoryView(store)
    monkeypatch.setattr(store, "list_verification_runs", lambda *a, **k: (_ for _ in ()).throw(StorageError("locked")))
    view.refresh()
    assert "could not be loaded: locked" in view._placeholder.text() and view._placeholder.text() != NO_HISTORY


# -- historical standing: latest attempt vs latest definitive ----------------------------------------------------------------


def detail_of(store, run_id):
    rows_ = store.verification_run_detail(run_id)
    return rows_[0], store.verification_overview([rows_[0].file_id]).get(rows_[0].file_id)


DEFINITIVE = [("MATCH", ABC, 3, None), ("CHANGED", OTHER, 9, None), ("MISSING", None, None, "missing"), ("INACCESSIBLE", None, None, "inaccessible")]


@pytest.mark.parametrize("older", DEFINITIVE, ids=[d[0] for d in DEFINITIVE])
@pytest.mark.parametrize("newer", ["cancelled", "aborted", "open", "incomplete"])
def test_an_older_definitive_result_is_marked_superseded_but_still_the_latest_definitive(store, tmp_path, older, newer):
    outcome, sha, size, reason = older
    a = lib(store, tmp_path)["a.bin"][0]
    first = single(store, a, outcome, sha, size, reason)
    if newer == "incomplete":
        single(store, a, "INCOMPLETE", reason="changed")
    else:
        run = store.begin_verification(a.id, ABC)
        if newer != "open":
            store.end_verification(run, END_CANCELLED if newer == "cancelled" else END_ABORTED)
    row, history = detail_of(store, first.run_id)
    label = {"cancelled": "cancelled", "aborted": "aborted", "open": "no completion recorded", "incomplete": "could not be completed"}[newer]
    assert standing_text(row, first.run_id, history) == (
        f"Superseded by a newer attempt (run #2: {label}); still the latest definitive verification"
    )


def test_a_newer_definitive_result_supersedes_the_older_one(store, tmp_path):
    a = lib(store, tmp_path)["a.bin"][0]
    first = single(store, a, "MATCH", ABC, 3)
    single(store, a, "CHANGED", OTHER, 9)
    row, history = detail_of(store, first.run_id)
    assert standing_text(row, first.run_id, history) == "Superseded by a newer attempt (run #2: CHANGED); a newer definitive result exists"


def test_the_newest_attempt_is_labelled_for_what_it_is(store, tmp_path):
    a = lib(store, tmp_path)["a.bin"][0]
    single(store, a, "MATCH", ABC, 3)
    last = single(store, a, "MATCH", ABC, 3)
    row, history = detail_of(store, last.run_id)
    assert standing_text(row, last.run_id, history) == "Latest attempt and latest definitive verification"
    inc = single(store, a, "INCOMPLETE", reason="changed")
    row, history = detail_of(store, inc.run_id)
    assert standing_text(row, inc.run_id, history) == "Latest attempt (not a definitive result)"
    cancelled = store.begin_verification(a.id, ABC)
    store.end_verification(cancelled, END_CANCELLED)
    row, history = detail_of(store, cancelled.run_id)
    assert row.result is None and standing_text(row, cancelled.run_id, history) == "Latest attempt (no result)"


def test_an_incomplete_result_is_never_called_definitive_even_when_superseded(store, tmp_path):
    a = lib(store, tmp_path)["a.bin"][0]
    inc = single(store, a, "INCOMPLETE", reason="changed")
    single(store, a, "MATCH", ABC, 3)
    row, history = detail_of(store, inc.run_id)
    text = standing_text(row, inc.run_id, history)
    assert text == "Superseded by a newer attempt (run #2: MATCH)" and "definitive" not in text


def test_the_view_shows_the_standing_for_every_row(app, store, tmp_path):
    a = lib(store, tmp_path)["a.bin"][0]
    single(store, a, "MATCH", ABC, 3)
    store.end_verification(store.begin_verification(a.id, ABC), END_CANCELLED)
    view = VerificationHistoryView(store)
    view.refresh()
    view._runs_table.selectRow(1)  # run 1, the older MATCH
    assert view.detail_text(0, 6) == "Superseded by a newer attempt (run #2: cancelled); still the latest definitive verification"
    view._runs_table.selectRow(0)  # run 2, the cancelled attempt
    assert view.detail_text(0, 6) == "Latest attempt (no result)"
    assert view.detail_text(0, 2) == "No result: not processed (run cancelled)"


def test_a_historical_result_never_looks_like_a_current_status(app, store, tmp_path):
    build_every_kind(store, tmp_path)
    view = VerificationHistoryView(store)
    view.refresh()
    view._runs_table.selectRow(3)
    assert "current" not in view.detail_text(0, 2).lower()
    assert "does not show the file's current state" in view._detail_table.item(0, 2).toolTip()
    headers = [view._detail_table.horizontalHeaderItem(c).text() for c in range(view._detail_table.columnCount())]
    assert "Recorded outcome" in headers and "Status" not in headers


def test_pure_text_helpers():
    assert breakdown_text({}) == "—" and breakdown_text({"MATCH": 2, "INCOMPLETE": 1}) == "2 MATCH, 1 could not be completed"
    assert history_view.reason_text("result_save_unconfirmed").endswith("read back to check")
    assert history_view.reason_text("something_new") == "something_new"  # an unknown reason is shown, never hidden
    assert history_view.short_hash(None) == "—" and history_view.short_hash("a" * 64) == "a" * 12 + "…"


# -- in the main window -----------------------------------------------------------------------------------------------------


@pytest.fixture
def hasher(monkeypatch):
    controlled = ControlledHash()
    monkeypatch.setattr(main_window, "hash_file", controlled)
    return controlled


def test_the_tab_is_the_third_one_and_refreshes_when_shown(app, store, tmp_path):
    build_every_kind(store, tmp_path)
    w = MainWindow(store=store)
    w.show()
    try:
        assert [w._tabs.tabText(i) for i in range(w._tabs.count())] == ["Dashboard", "Registered files", "Folder discovery", "Verification history", "Activity", "Backup", "Settings"]
        assert w._history_view._runs_table.rowCount() == 0  # not read until it is shown
        w._tabs.setCurrentWidget(w._history_view)
        assert w._history_view._runs_table.rowCount() == 5
    finally:
        w.close()


def test_a_window_without_storage_shows_the_unavailable_placeholder(app):
    w = MainWindow()
    w.show()
    try:
        assert w._history_view._placeholder.text() == NO_STORAGE
    finally:
        w.close()


def test_a_multi_file_run_in_progress_is_labelled_in_the_history_and_completed_afterwards(app, store, db_path, tmp_path, hasher):
    lib(store, tmp_path)
    w = MainWindow(store=store)
    w.show()
    try:
        hasher.block("b.bin")
        w.verify_all_registered()
        pump_until(app, lambda: hasher.started["b.bin"].is_set())
        w._tabs.setCurrentWidget(w._history_view)  # reading while the run is active is allowed
        view = w._history_view
        assert view.run_text(0, 2) == "In progress (this window)" and view.run_text(0, 4) == "1"
        view._runs_table.selectRow(0)
        assert [view.detail_text(r, 2) for r in range(3)][0] == "MATCH"
        assert view.detail_text(1, 2) == "No result yet (run in progress)"
        hasher.release("b.bin")
        wait_run(app, w)
        assert view.run_text(0, 2) == "Completed" and view.run_text(0, 4) == "3"  # refreshed when the run finished
        check_integrity(db_path)
    finally:
        w.close()


def test_a_single_file_verification_in_progress_is_labelled_too(app, store, tmp_path, hasher):
    files = lib(store, tmp_path)
    w = MainWindow(store=store)
    w.show()
    try:
        hasher.block("a.bin")
        w.select_path(str(files["a.bin"][1]))
        w.verify_selected()
        pump_until(app, lambda: hasher.started["a.bin"].is_set())
        w._tabs.setCurrentWidget(w._history_view)
        assert w._history_view.run_text(0, 1) == "Single file" and w._history_view.run_text(0, 2) == "In progress (this window)"
        hasher.release("a.bin")
        pump_until(app, lambda: w._thread is None)
        assert w._history_view.run_text(0, 2) == "Completed"
    finally:
        w.close()


def test_history_shows_a_cancelled_run_made_through_the_window(app, store, db_path, tmp_path, hasher):
    lib(store, tmp_path)
    w = MainWindow(store=store)
    w.show()
    try:
        w.verify_all_registered()
        w._cancel_hashing()
        wait_run(app, w)
        w._tabs.setCurrentWidget(w._history_view)
        view = w._history_view
        assert view.run_text(0, 2) == "Cancelled" and view.run_text(0, 4) == "0" and view.run_text(0, 6) == "3"
        view._runs_table.selectRow(0)
        assert [view.detail_text(r, 2) for r in range(3)] == ["No result: not processed (run cancelled)"] * 3
        check_integrity(db_path)
    finally:
        w.close()
