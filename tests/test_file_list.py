"""Tests for the registered-file table widget (offscreen Qt, no real data)."""

import re
from datetime import datetime, timezone

import pytest
from PySide6.QtWidgets import QAbstractItemView, QApplication

from hash_helper import timefmt

from hash_helper.file_list import ATTEMPT, DEFINITIVE, HEADERS, NAME, PATH, REGISTERED, SIZE, RegisteredFileTable, format_utc
from hash_helper.file_list import HISTORY_UNAVAILABLE, NEVER_ATTEMPTED, NO_BASELINE
from hash_helper.storage import FileHistory, RegisteredFile, StoredResult

ABC = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
NOW = datetime(2026, 12, 1, 12, 0, 0, tzinfo=timezone.utc)  # the times below are stored as 2026-11-29 and 2026-11-30


@pytest.fixture(autouse=True)
def frozen_clock():
    """Relative ages depend on "now", so these tests use a fixed one."""
    timefmt.set_clock(lambda: NOW)
    yield
    timefmt.set_clock(None)


@pytest.fixture(scope="session")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def table(app):
    t = RegisteredFileTable()
    yield t
    t.deleteLater()


def rec(i, name=None):
    name = name or f"file{i}.bin"
    return RegisteredFile(i, rf"C:\data\{name}", name, 3, f"2026-11-29T18:46:{i:02d}+00:00", ABC,
                          f"2026-11-29T18:46:{i:02d}+00:00")


def test_format_utc():
    assert format_utc("2026-11-29T18:46:27+00:00") == "2026-11-29 18:46:27"


def result(run_id, outcome, at="2026-11-30T10:00:00+00:00", file_id=1, reason=None):
    sha = ABC if outcome in ("MATCH", "CHANGED") else None
    return StoredResult(run_id, run_id, file_id, 1, outcome, sha, 3 if sha else None, reason, None, at)


def history(file_id=1, *, attempt, at="2026-11-30T10:00:00+00:00", run_id=2, latest=None, definitive=None, reason=None):
    return FileHistory(file_id, run_id, attempt, at, reason, latest, definitive)


def test_headers_and_empty_table(table):
    assert [table.header_text(c) for c in range(table.columnCount())] == list(HEADERS)
    assert HEADERS == (
        "File name", "Full path", "Size", "Registered", "Latest attempt", "Last definitive verification"
    )
    assert table.rowCount() == 0 and table.selected_record() is None and table.selected_id() is None


def test_load_shows_name_path_date_and_never_attempted(table):
    table.load([rec(1), rec(2)])
    assert table.rowCount() == 2
    assert table.cell_text(0, 0) == "file1.bin"
    assert table.cell_text(0, 1) == r"C:\data\file1.bin"
    assert table.cell_text(0, REGISTERED) == "1 day ago"  # a relative age; the exact time is in the tooltip
    tooltip = table.cell_tooltip(0, REGISTERED).splitlines()
    assert re.fullmatch(r"\d{4}-\d\d-\d\d \d\d:\d\d:\d\d \(UTC[+-]\d\d:\d\d\)", tooltip[0])  # the local time, offset always shown
    assert tooltip[1] == "2026-11-29 18:46:01 UTC"  # and the exact UTC time, whatever zone this computer is in
    assert table.cell_text(0, ATTEMPT) == NEVER_ATTEMPTED == "UNVERIFIED (never attempted)"
    assert table.cell_text(0, DEFINITIVE) == "None yet"
    assert table.cell_text(1, ATTEMPT) == NEVER_ATTEMPTED


def test_cells_are_not_editable(table):
    table.load([rec(1)])
    assert table.editTriggers() == QAbstractItemView.EditTrigger.NoEditTriggers


@pytest.mark.parametrize("outcome", ["MATCH", "CHANGED", "MISSING", "INACCESSIBLE"])
def test_a_stored_result_is_always_timestamped_and_historical(table, outcome):
    r = result(2, outcome)
    table.load([rec(1), rec(2)], {2: history(2, attempt=outcome, run_id=2, latest=r, definitive=r)})
    assert table.cell_text(1, ATTEMPT) == f"{outcome}, 1 day ago"
    assert table.cell_text(1, DEFINITIVE) == f"{outcome}, historical, 1 day ago"  # marked historical before its age
    assert "does not show the file's current state" in table.cell_tooltip(1, DEFINITIVE)
    assert table.cell_text(0, ATTEMPT) == NEVER_ATTEMPTED  # the other row is untouched


def test_a_stored_match_is_never_drawn_in_a_reassuring_colour(table):
    r = result(1, "MATCH")
    table.load([rec(1)], {1: history(attempt="MATCH", latest=r, definitive=r)})
    for column in (ATTEMPT, DEFINITIVE):
        colour = table.cell_color(0, column)
        assert colour not in ("#1b7f3b", "#00ff00", "#008000"), colour  # no "all good" green for history


@pytest.mark.parametrize(
    "attempt, expected",
    [
        ("CANCELLED", "Cancelled, no result (started 1 day ago)"),
        ("ABORTED", "Aborted, no result (started 1 day ago)"),
        ("NO COMPLETION RECORDED", "No completion recorded (started 1 day ago)"),
        ("INCOMPLETE", "Could not be completed, 1 day ago"),
    ],
)
def test_a_newer_attempt_without_a_finding_is_shown_as_the_latest_attempt(table, attempt, expected):
    older = result(1, "MATCH", at="2026-11-29T09:00:00+00:00")
    h = history(attempt=attempt, run_id=2, latest=older, definitive=older)
    table.load([rec(1)], {1: h})
    assert table.cell_text(0, ATTEMPT) == expected  # the older MATCH does not stand in for the newest attempt
    assert table.cell_text(0, DEFINITIVE) == "MATCH, historical, older than the latest attempt, 2 days ago"


def test_the_definitive_result_of_the_latest_attempt_is_not_marked_older(table):
    r = result(2, "CHANGED")
    table.load([rec(1)], {1: history(attempt="CHANGED", run_id=2, latest=r, definitive=r)})
    assert "older than" not in table.cell_text(0, DEFINITIVE)


def test_no_completion_recorded_is_unclassified_and_never_called_interrupted(table):
    table.load([rec(1)], {1: history(attempt="NO COMPLETION RECORDED")})
    text = table.cell_text(0, ATTEMPT) + table.cell_text(0, DEFINITIVE) + table.cell_tooltip(0, ATTEMPT)
    assert "nterrupt" not in text and "abandon" not in text.lower()
    assert "another instance" in table.cell_tooltip(0, ATTEMPT)


def test_an_incomplete_result_is_not_a_definitive_verification(table):
    r = result(1, "INCOMPLETE", reason="changed")
    table.load([rec(1)], {1: history(attempt="INCOMPLETE", run_id=1, latest=r, definitive=None, reason="changed")})
    assert table.cell_text(0, DEFINITIVE) == "None yet"
    assert "Reason: changed" in table.cell_tooltip(0, ATTEMPT)


def test_history_that_could_not_be_loaded_is_not_shown_as_never_attempted(table):
    table.load([rec(1)], None)
    assert table.cell_text(0, ATTEMPT) == table.cell_text(0, DEFINITIVE) == HISTORY_UNAVAILABLE
    assert table.history_of(1) is None


def test_selection(table):
    table.load([rec(1), rec(2)])
    table.selectRow(1)
    assert table.selected_id() == 2 and table.selected_record().file_name == "file2.bin"
    table.clearSelection()
    assert table.selected_record() is None


def test_reload_keeps_selection_and_shows_the_history_it_is_given(table):
    r = result(2, "CHANGED")
    table.load([rec(1), rec(2)])
    table.select_id(2)
    table.load([rec(1), rec(2), rec(3)], {2: history(2, attempt="CHANGED", latest=r, definitive=r)})
    assert table.rowCount() == 3 and table.selected_id() == 2
    assert table.cell_text(1, ATTEMPT).startswith("CHANGED, ") and table.cell_text(2, ATTEMPT) == NEVER_ATTEMPTED


def test_reload_without_history_does_not_resurrect_an_old_result(table):
    r = result(2, "MATCH")
    table.load([rec(1), rec(2)], {2: history(2, attempt="MATCH", latest=r, definitive=r)})
    table.load([rec(1), rec(2)], {})
    assert table.cell_text(1, ATTEMPT) == NEVER_ATTEMPTED


def test_loading_nothing_empties_the_table(table):
    table.load([rec(1)])
    table.load([])
    assert table.rowCount() == 0 and table.selected_record() is None


def test_a_file_registered_without_a_baseline_says_so(table):
    no_baseline = RegisteredFile(7, r"C:\data\plain.bin", "plain.bin", 3, "2026-11-29T18:46:07+00:00", None, None)
    table.load([rec(1), no_baseline])
    assert table.cell_text(1, ATTEMPT) == table.cell_text(1, DEFINITIVE) == NO_BASELINE
    assert "without a baseline" in table.cell_tooltip(1, ATTEMPT)
    assert "without a baseline" not in table.cell_tooltip(0, ATTEMPT)


# -- multi-file runs: several selected rows, rows in progress, one row refreshed from the database -----------------------


def select_rows(table, *rows):
    model = table.selectionModel()
    table.clearSelection()
    for r in rows:
        model.select(table.model().index(r, 0), model.SelectionFlag.Select | model.SelectionFlag.Rows)


def test_several_rows_can_be_selected_and_single_row_helpers_need_exactly_one(table):
    table.load([rec(1), rec(2), rec(3)])
    select_rows(table, 2, 0)
    assert [r.id for r in table.selected_records()] == [1, 3]  # in list order, whatever the click order
    assert table.selected_count() == 2 and table.selected_ids() == [1, 3]
    assert table.selected_record() is None and table.selected_id() is None
    select_rows(table, 1)
    assert table.selected_record().id == 2 and table.selected_id() == 2 and table.selected_count() == 1


def test_a_reload_keeps_every_selected_row(table):
    table.load([rec(1), rec(2), rec(3)])
    select_rows(table, 0, 2)
    table.load([rec(1), rec(2), rec(3), rec(4)])
    assert table.selected_ids() == [1, 3]


def test_a_file_in_a_running_run_shows_in_progress_until_its_result_is_stored(table):
    older = result(1, "MATCH", at="2026-11-29T09:00:00+00:00")
    table.load([rec(1), rec(2)], {1: history(1, attempt="MATCH", run_id=1, latest=older, definitive=older)})
    table.set_pending([1, 2])
    assert table.cell_text(0, ATTEMPT) == "Verification in progress…" and table.cell_text(1, ATTEMPT) == "Verification in progress…"
    # the stored older result is still shown, and marked as older than the attempt that is running
    assert table.cell_text(0, DEFINITIVE) == "MATCH, historical, older than the latest attempt, 2 days ago"
    assert table.cell_text(1, DEFINITIVE) == "None yet"
    new = result(2, "CHANGED", at="2026-11-30 10:00:00".replace(" ", "T") + "+00:00")
    table.update_history(1, history(1, attempt="CHANGED", run_id=2, latest=new, definitive=new))
    assert table.cell_text(0, ATTEMPT).startswith("CHANGED, ") and table.cell_text(1, ATTEMPT) == "Verification in progress…"
    table.set_pending(())
    assert table.cell_text(1, ATTEMPT) == "UNVERIFIED (never attempted)"  # nothing was stored for it


def test_update_history_changes_only_its_row(table):
    r = result(1, "MATCH")
    table.load([rec(1), rec(2)])
    table.update_history(1, history(1, attempt="MATCH", latest=r, definitive=r))
    assert table.cell_text(0, ATTEMPT).startswith("MATCH, ") and table.cell_text(1, ATTEMPT) == NEVER_ATTEMPTED
    table.update_history(1, None)
    assert table.cell_text(0, ATTEMPT) == NEVER_ATTEMPTED
