"""Tests for the registered-file table widget (offscreen Qt, no real data)."""

import pytest
from PySide6.QtWidgets import QAbstractItemView, QApplication

from hash_helper.file_list import HEADERS, UNVERIFIED, RegisteredFileTable, format_utc
from hash_helper.storage import RegisteredFile

ABC = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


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


def test_headers_and_empty_table(table):
    assert [table.horizontalHeaderItem(c).text() for c in range(table.columnCount())] == list(HEADERS)
    assert HEADERS[:4] == ("File name", "Full path", "Registered (UTC)", "Status")
    assert table.rowCount() == 0 and table.selected_record() is None and table.selected_id() is None


def test_load_shows_name_path_date_and_unverified(table):
    table.load([rec(1), rec(2)])
    assert table.rowCount() == 2
    assert table.cell_text(0, 0) == "file1.bin"
    assert table.cell_text(0, 1) == r"C:\data\file1.bin"
    assert table.cell_text(0, 2) == "2026-11-29 18:46:01"
    assert table.cell_text(0, 3) == UNVERIFIED == "UNVERIFIED"
    assert table.cell_text(0, 4) == "—"
    assert table.cell_text(1, 3) == "UNVERIFIED"


def test_cells_are_not_editable(table):
    table.load([rec(1)])
    assert table.editTriggers() == QAbstractItemView.EditTrigger.NoEditTriggers


@pytest.mark.parametrize("status", ["MATCH", "CHANGED", "MISSING", "INACCESSIBLE"])
def test_set_result_updates_only_that_row(table, status):
    table.load([rec(1), rec(2)])
    table.set_result(2, status, "2026-11-30 10:00:00")
    assert table.cell_text(1, 3) == status and table.cell_text(1, 4) == "2026-11-30 10:00:00"
    assert table.cell_text(0, 3) == "UNVERIFIED" and table.cell_text(0, 4) == "—"
    assert table.status_of(2) == status and table.status_of(1) == "UNVERIFIED"


def test_selection(table):
    table.load([rec(1), rec(2)])
    table.selectRow(1)
    assert table.selected_id() == 2 and table.selected_record().file_name == "file2.bin"
    table.clearSelection()
    assert table.selected_record() is None


def test_reload_keeps_selection_and_session_results(table):
    table.load([rec(1), rec(2)])
    table.select_id(2)
    table.set_result(2, "CHANGED", "t")
    table.load([rec(1), rec(2), rec(3)])  # e.g. after a new registration
    assert table.rowCount() == 3
    assert table.selected_id() == 2
    assert table.cell_text(1, 3) == "CHANGED" and table.cell_text(2, 3) == "UNVERIFIED"


def test_reload_drops_results_for_records_that_are_gone(table):
    table.load([rec(1), rec(2)])
    table.set_result(2, "MATCH", "t")
    table.load([rec(1)])
    table.load([rec(1), rec(2)])
    assert table.cell_text(1, 3) == "UNVERIFIED"  # an old result is not resurrected


def test_loading_nothing_empties_the_table(table):
    table.load([rec(1)])
    table.load([])
    assert table.rowCount() == 0 and table.selected_record() is None


def test_tooltip_explains_a_file_registered_without_a_baseline(table):
    no_baseline = RegisteredFile(7, r"C:\data\plain.bin", "plain.bin", 3, "2026-11-29T18:46:07+00:00", None, None)
    table.load([rec(1), no_baseline])
    assert table.cell_text(1, 3) == "UNVERIFIED"
    assert "without a baseline" in table.item(1, 3).toolTip()
    assert "without a baseline" not in table.item(0, 3).toolTip()
