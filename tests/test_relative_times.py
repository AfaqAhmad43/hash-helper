"""U4: relative ages in the Registered files list, the file panel and the Verification history.

The stored times, the sort order and the status-line messages are not affected; only how a time is shown. Synthetic
records and disposable databases only; the clock is injected, so nothing here depends on today's date.
"""

from datetime import timedelta

import pytest
from PySide6.QtCore import QAbstractItemModel, Qt
from PySide6.QtTest import QSignalSpy
from PySide6.QtWidgets import QApplication

from hash_helper import history_view, timefmt
from hash_helper.file_list import ATTEMPT, DEFINITIVE, HEADERS, NAME, REGISTERED, RegisteredFilesModel, RegisteredFileTable
from hash_helper.history_view import RUN_HEADERS, DETAIL_HEADERS, VerificationHistoryView, run_summary
from hash_helper.main_window import AGE_REFRESH_MS, MainWindow
from hash_helper.storage import FileHistory, RegisteredFile, RunOverview, StoredResult, Store
from history_support import ABC
from multi_support import make_library
from time_support import AGE, NOW, freeze, is_age, unfreeze
from ui_support import app, manager, system  # noqa: F401

import re

T = "2026-11-30T10:00:00+00:00"  # a day (and two hours) before NOW


@pytest.fixture(autouse=True)
def frozen_clock(request):
    """Tests with fixed stored times use a fixed "now". Tests that read a real database use the real clock, because the
    times a database stores are the real ones."""
    if "store" in request.fixturenames:
        unfreeze()
    else:
        freeze()
    yield
    unfreeze()


def rec(i, registered=T, name=None):
    name = name or f"file{i:04d}.flac"
    return RegisteredFile(i, rf"C:\Music\{name}", name, 100 + i, registered, ABC, registered)


def result(file_id, outcome="MATCH", at=T, run_id=1):
    sha = ABC if outcome in ("MATCH", "CHANGED") else None
    return StoredResult(file_id * 10 + run_id, run_id, file_id, 1, outcome, sha, 3 if sha else None, None, None, at)


def hist(file_id, attempt="MATCH", at=T, run_id=1, definitive=None):
    return FileHistory(file_id, run_id, attempt, at, None, definitive, definitive)


# -- the list ----------------------------------------------------------------------------------------------------------------------------


def test_the_registered_column_shows_an_age_and_its_header_no_longer_claims_utc(app, manager):
    assert HEADERS[REGISTERED] == "Registered"
    table = RegisteredFileTable()
    table.load([rec(1)])
    assert table.cell_text(0, REGISTERED) == "1 day ago"
    lines = table.cell_tooltip(0, REGISTERED).splitlines()
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \(UTC[+-]\d\d:\d\d\)", lines[0]) and lines[1] == "2026-11-30 10:00:00 UTC"


def test_attempt_and_definitive_cells_carry_ages_the_historical_marker_and_exact_times_in_tooltips(app, manager):
    table = RegisteredFileTable()
    r = result(1, "CHANGED")
    table.load([rec(1)], {1: hist(1, "CHANGED", definitive=r)})
    assert table.cell_text(0, ATTEMPT) == "CHANGED, 1 day ago"
    assert table.cell_text(0, DEFINITIVE) == "CHANGED, historical, 1 day ago"  # latest attempt and last definitive stay distinct
    for column in (ATTEMPT, DEFINITIVE):
        tip = table.cell_tooltip(0, column)
        assert "2026-11-30 10:00:00 UTC" in tip and "(UTC" in tip, column


def test_a_cancelled_attempt_and_the_older_match_keep_their_own_times(app, manager):
    table = RegisteredFileTable()
    older = result(1, "MATCH", at="2026-11-28T10:00:00+00:00")
    table.load([rec(1)], {1: FileHistory(1, 2, "CANCELLED", T, None, older, older)})
    assert table.cell_text(0, ATTEMPT) == "Cancelled, no result (started 1 day ago)"
    assert table.cell_text(0, DEFINITIVE) == "MATCH, historical, older than the latest attempt, 3 days ago"
    assert "2026-11-28 10:00:00 UTC" in table.cell_tooltip(0, DEFINITIVE) and "2026-11-30 10:00:00 UTC" in table.cell_tooltip(0, ATTEMPT)


def test_a_file_never_attempted_has_no_time_to_show(app, manager):
    table = RegisteredFileTable()
    table.load([rec(1)])
    assert table.cell_text(0, DEFINITIVE) == "None yet" and "UTC" not in table.cell_tooltip(0, ATTEMPT)


def test_unreadable_stored_times_show_as_time_unknown_and_never_raise(app, manager):
    table = RegisteredFileTable()
    broken = result(1, "MATCH", at="garbage")
    table.load([rec(1, registered="not a time")], {1: hist(1, "MATCH", at="also bad", definitive=broken)})
    assert table.cell_text(0, REGISTERED) == "time unknown"
    assert table.cell_text(0, ATTEMPT) == "MATCH, time unknown"
    assert table.cell_text(0, DEFINITIVE) == "MATCH, historical, time unknown"
    assert table.cell_tooltip(0, REGISTERED) == "time unknown"  # nothing is invented in the tooltip either
    assert table.facts_for(1) is not None


def test_a_time_in_the_future_is_flagged_not_called_an_age(app, manager):
    table = RegisteredFileTable()
    later = (NOW + timedelta(days=2)).isoformat()
    table.load([rec(1, registered=later)])
    assert table.cell_text(0, REGISTERED) == "in the future"


def test_sorting_follows_the_stored_times_and_the_state_never_the_displayed_text(app, manager):
    """Alphabetically "10 days ago" < "2 days ago", but the older file must sort first by its time."""
    table = RegisteredFileTable()
    ages = {1: 2, 2: 10, 3: 35, 4: 1}  # days old
    table.load([rec(i, registered=(NOW - timedelta(days=d)).isoformat()) for i, d in ages.items()])
    table.sortByColumn(REGISTERED, Qt.SortOrder.AscendingOrder)
    ascending = [table.cell_text(r, NAME) for r in range(4)]
    assert ascending == ["file0003.flac", "file0002.flac", "file0001.flac", "file0004.flac"]  # oldest first
    texts = [table.cell_text(r, REGISTERED) for r in range(4)]
    assert texts == ["35 days ago", "10 days ago", "2 days ago", "1 day ago"] and texts != sorted(texts)
    timefmt.set_clock(lambda: NOW + timedelta(days=400))  # ages move on: "35 days ago" becomes "14 months ago"...
    table.refresh_ages()
    assert [table.cell_text(r, NAME) for r in range(4)] == ascending  # ...and the order does not budge


def test_sorting_the_attempt_column_is_by_state_and_time_not_by_text(app, manager):
    table = RegisteredFileTable()
    a, b = hist(1, "MATCH", at="2026-11-01T00:00:00+00:00"), hist(2, "MATCH", at="2026-11-29T00:00:00+00:00")
    table.load([rec(1), rec(2)], {1: a, 2: b})
    table.sortByColumn(ATTEMPT, Qt.SortOrder.AscendingOrder)
    assert [table.cell_text(r, NAME) for r in range(2)] == ["file0001.flac", "file0002.flac"]  # 30 days before 2 days, by time
    assert table.cell_text(0, ATTEMPT) == "MATCH, 30 days ago" and table.cell_text(1, ATTEMPT) == "MATCH, 2 days ago"


# -- refreshing the ages: only what is on screen ----------------------------------------------------------------------------------------


def test_a_refresh_moves_the_visible_ages_on_without_reloading_resetting_or_re_sorting(app, manager):
    table = RegisteredFileTable()
    table.resize(900, 200)
    table.show()
    table.load([rec(i, registered=(NOW - timedelta(hours=i)).isoformat()) for i in range(1, 6)])
    app.processEvents()
    assert table.cell_text(0, REGISTERED) == "1 hour ago"
    model = table.model()
    resets = QSignalSpy(model.modelReset)
    layouts = QSignalSpy(model.layoutChanged)
    changes = QSignalSpy(model.dataChanged)
    timefmt.set_clock(lambda: NOW + timedelta(hours=2))
    table.refresh_ages()
    assert table.cell_text(0, REGISTERED) == "3 hours ago" and table.cell_text(4, REGISTERED) == "7 hours ago"
    assert resets.count() == 0 and layouts.count() == 0 and changes.count() == 1  # one change notice, no reload, no re-sort
    first, last = changes.at(0)[0], changes.at(0)[1]
    assert first.column() == REGISTERED and last.column() == DEFINITIVE  # only the time-dependent columns


def test_a_refresh_with_a_huge_list_notifies_only_the_rows_on_screen_and_does_no_per_row_work(app, manager):
    table = RegisteredFileTable()
    table.resize(900, 300)
    table.show()
    n = 100_000
    table.load([rec(i) for i in range(1, n + 1)])
    app.processEvents()
    model = table._model
    built = QSignalSpy(model.dataChanged)
    table.refresh_ages()
    assert built.count() == 1
    first, last = built.at(0)[0].row(), built.at(0)[1].row()
    assert last - first < 40 and last < n // 100  # a screenful, not the library
    assert model._cache == {}  # the built row text is forgotten in one step; rows rebuild lazily when drawn
    import time as _time

    start = _time.perf_counter()
    for _ in range(50):
        table.refresh_ages()
    assert (_time.perf_counter() - start) / 50 < 0.02  # well under 20 ms each, at 100,000 rows


def test_rows_scrolled_into_view_after_a_refresh_are_built_with_the_current_clock(app, manager):
    table = RegisteredFileTable()
    table.resize(900, 200)
    table.show()
    table.load([rec(i, registered=(NOW - timedelta(hours=1)).isoformat()) for i in range(1, 200)])
    table.cell_text(150, REGISTERED)  # build a row that is not on screen
    timefmt.set_clock(lambda: NOW + timedelta(hours=5))
    table.refresh_ages()
    assert table.cell_text(150, REGISTERED) == "6 hours ago"  # not the stale "1 hour ago"


def test_an_empty_list_refreshes_without_error(app, manager):
    table = RegisteredFileTable()
    table.show()
    table.refresh_ages()
    assert table.rowCount() == 0


# -- the file panel ----------------------------------------------------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path):
    s = Store.open(tmp_path / "rt.db")
    yield s
    s.close()


@pytest.fixture
def window(app, manager, store):
    w = MainWindow(store=store, theme=manager)
    w.resize(1400, 820)
    w.show()
    app.processEvents()
    yield w
    w.close()


def test_the_panel_shows_ages_with_exact_local_times_and_utc_in_tooltips(window, store, tmp_path):
    make_library(store, tmp_path, [("alpha.bin", b"abc", True)])
    window.refresh_list()
    window._list.selectRow(0)
    view = window._panel.selected_view
    registered = view.value("Registered")
    assert is_age(registered.split(" · ")[0]) and re.search(r"\(UTC[+-]\d\d:\d\d\)$", registered)  # an age, then the exact time
    assert "UTC" in view._values["Registered"].toolTip().splitlines()[1]
    assert view.attempt.exact_text() == "" and view.definitive.exact_text() == ""  # never verified: no time to show


def test_the_panel_follows_the_clock_on_a_refresh(window):
    freeze()  # the list is loaded with fixed stored times, not the database's
    window._list.load([rec(1, registered=(NOW - timedelta(hours=1)).isoformat())], {})
    window._list.selectRow(0)
    window._refresh_details()
    assert window._panel.selected_view.value("Registered").startswith("1 hour ago")
    timefmt.set_clock(lambda: NOW + timedelta(hours=4))
    window.refresh_ages()
    assert window._panel.selected_view.value("Registered").startswith("5 hours ago")


def test_the_panel_survives_unreadable_times(window):
    window._list.load([rec(1, registered="junk")], {1: hist(1, "MATCH", at="junk", definitive=result(1, at="junk"))})
    window._list.selectRow(0)
    window._refresh_details()
    view = window._panel.selected_view
    assert view.value("Registered") == "time unknown · time unknown"
    assert view.attempt.exact_text() == "time unknown"


# -- the window's refresh ----------------------------------------------------------------------------------------------------------------


def test_a_minute_timer_refreshes_the_ages_and_stops_with_the_window(app, manager, store):
    assert AGE_REFRESH_MS == 60_000
    w = MainWindow(store=store, theme=manager)
    w.show()
    assert w._age_timer.isActive() and w._age_timer.interval() == 60_000
    w.close()
    assert not w._age_timer.isActive()


def test_the_refresh_leaves_the_selection_the_filter_and_the_sort_alone(window):
    freeze()
    window._list.load([rec(i, registered=(NOW - timedelta(days=i)).isoformat()) for i in range(1, 6)], {})
    window._list.sortByColumn(REGISTERED, Qt.SortOrder.AscendingOrder)
    window._list.selectRow(2)
    before = (window._list.selected_ids(), [window._list.cell_text(r, NAME) for r in range(5)])
    timefmt.set_clock(lambda: NOW + timedelta(days=3))
    window.refresh_ages()
    assert (window._list.selected_ids(), [window._list.cell_text(r, NAME) for r in range(5)]) == before
    assert window._list.cell_text(0, REGISTERED) == "8 days ago"


def test_the_refresh_does_nothing_for_a_minimised_or_closing_window(window, monkeypatch):
    calls = []
    monkeypatch.setattr(window._list, "refresh_ages", lambda: calls.append(1))
    monkeypatch.setattr(window, "isMinimized", lambda: True)
    window.refresh_ages()
    monkeypatch.setattr(window, "isMinimized", lambda: False)
    window._closing = True
    window.refresh_ages()
    assert calls == []


def test_status_line_and_review_messages_keep_their_exact_utc_wording(window, store, tmp_path):
    """Decision: operation and single-file messages stay exact UTC; only tables, panel and History show ages."""
    import hash_helper.main_window as mw

    assert mw.format_utc("2026-11-30T10:00:00+00:00") == "2026-11-30 10:00:00"
    source = open(mw.__file__, encoding="utf-8").read()
    assert source.count("(UTC)") >= 6 and "Registered on {record.registered_at} (UTC)" in source


# -- the history -----------------------------------------------------------------------------------------------------------------------


def test_the_history_headers_drop_utc_and_the_tables_show_ages(app, manager, store, tmp_path):
    from test_history_view import build_every_kind

    build_every_kind(store, tmp_path)
    assert RUN_HEADERS[0] == "Started" and RUN_HEADERS[-1] == "Ended" and DETAIL_HEADERS[3] == "Checked"
    view = VerificationHistoryView(store)
    view.refresh()
    runs = view._runs_table
    for row in range(runs.rowCount()):
        assert is_age(runs.item(row, 0).text()) or runs.item(row, 0).text() == "just now"
        assert runs.item(row, 0).toolTip().count("UTC") >= 2  # the exact local time with its offset, and the UTC time
    ended = [runs.item(r, 7).text() for r in range(runs.rowCount())]
    assert "—" in ended and any(is_age(t) for t in ended)  # a run with no end record shows a dash, never an age


def test_the_history_detail_and_summary_give_exact_local_times_and_utc_in_the_tooltip(app, manager, store, tmp_path):
    from test_history_view import build_every_kind

    build_every_kind(store, tmp_path)
    view = VerificationHistoryView(store)
    view.refresh()
    view._runs_table.selectRow(1)
    app.processEvents()
    assert is_age(view._started_value.text())  # the summary card says how long ago ...
    tip = view._started_value.toolTip().splitlines()  # ... and the tooltip the exact local time, with its UTC offset, then UTC
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \(UTC[+-]\d\d:\d\d\)", tip[0]) and tip[1].endswith(" UTC")
    detail = view._detail_table
    checked = [detail.item(r, 3).text() for r in range(detail.rowCount())]
    assert any(is_age(t) for t in checked)
    baseline = detail.item(0, 4)
    assert re.search(r", (just now|\d+ \w+ ago)\)$", baseline.text()) and "Created" in baseline.toolTip()


def test_the_history_refresh_rereads_ages_without_asking_the_database_again(app, manager, store, tmp_path, monkeypatch):
    from test_history_view import build_every_kind

    build_every_kind(store, tmp_path)
    view = VerificationHistoryView(store)
    view.refresh()
    view._runs_table.selectRow(1)
    app.processEvents()
    first_age = view._runs_table.item(0, 0).text()
    timefmt.set_clock(lambda: NOW + timedelta(days=400))  # a long time later
    asked = []
    for name in ("verification_run_detail", "verification_overview", "verification_runs"):
        if hasattr(store, name):
            original = getattr(store, name)
            monkeypatch.setattr(store, name, lambda *a, _o=original, _n=name, **k: (asked.append(_n), _o(*a, **k))[1])
    view.refresh_ages()
    assert asked == []  # nothing was read from the database
    assert view._runs_table.item(0, 0).text() != first_age and "ago" in view._runs_table.item(0, 0).text()


def test_a_run_summary_with_an_unreadable_start_time_does_not_raise():
    run = RunOverview(7, "multi_file", "garbage", None, None, None, 3, {})
    text = run_summary(run)
    assert "started at an unknown time. 3 files targeted" in text
