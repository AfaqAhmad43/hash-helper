"""Tests for the discovery preview table (offscreen Qt, no real data)."""

import pytest
from PySide6.QtWidgets import QAbstractItemView, QApplication

from hash_helper.discovery import (
    SKIPPED_DIRECTORY,
    DiscoveredFile,
    DiscoveryResult,
    SkippedEntry,
)
from hash_helper.discovery_view import (
    HEADERS,
    NOT_REGISTERED,
    DiscoveredFileTable,
    format_bytes,
    registration_text,
)
from hash_helper.storage import RegisteredFile, path_key

ABC = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


@pytest.fixture(scope="session")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def table(app):
    t = DiscoveredFileTable()
    yield t
    t.deleteLater()


def result():
    return DiscoveryResult(
        root=r"C:\lib",
        files=[DiscoveredFile("a.txt", r"C:\lib\a.txt", 3, "No restrictions reported"), DiscoveredFile("b", r"C:\lib\sub\b", 1234, "read-only attribute")],
        skipped=[SkippedEntry(r"C:\lib\locked", SKIPPED_DIRECTORY, "Access is denied")],
    )


def record(path, baseline=True):
    return RegisteredFile(1, path, "x", 3, "2026-01-01T00:00:00+00:00", ABC if baseline else None, "t" if baseline else None)


def test_headers(table):
    assert [table.horizontalHeaderItem(c).text() for c in range(table.columnCount())] == list(HEADERS)
    assert HEADERS == ("File name", "Full path", "Size", "Outcome", "Accessibility / details", "Registration", "Batch result")


def test_found_files_and_skipped_entries_are_shown(table):
    table.show_result(result(), {})
    assert table.rowCount() == 3
    assert [table.cell_text(0, c) for c in range(7)] == ["a.txt", r"C:\lib\a.txt", "3 bytes", "Found", "No restrictions reported", NOT_REGISTERED, "—"]
    assert table.cell_text(1, 2) == "1,234 bytes"
    assert [table.cell_text(2, c) for c in range(7)] == ["locked", r"C:\lib\locked", "—", SKIPPED_DIRECTORY, "Access is denied", "—", "—"]


def test_cells_are_read_only(table):
    table.show_result(result(), {})
    assert table.editTriggers() == QAbstractItemView.EditTrigger.NoEditTriggers


def test_only_found_files_can_be_selected_for_registration(table):
    table.show_result(result(), {})
    assert table.selected_file() is None
    table.selectRow(1)
    assert table.selected_file().name == "b" and table.selected_registration_text() == NOT_REGISTERED
    table.selectRow(2)  # a skipped entry
    assert table.selected_file() is None and table.selected_registration_text() is None


def test_registration_state_from_the_library(table):
    known = {path_key(r"C:\lib\a.txt"): record(r"C:\lib\a.txt", baseline=True),
             path_key(r"C:\lib\sub\b"): record(r"C:\lib\sub\b", baseline=False)}
    table.show_result(result(), known)
    assert table.cell_text(0, 5) == "Registered, with baseline"
    assert table.cell_text(1, 5) == "Registered, no baseline"
    assert registration_text(None) == NOT_REGISTERED


def test_mark_registered_updates_only_the_matching_row(table):
    table.show_result(result(), {})
    table.mark_registered(r"C:\lib\sub\b", record(r"C:\lib\sub\b", baseline=False))
    assert table.cell_text(1, 5) == "Registered, no baseline" and table.cell_text(0, 5) == NOT_REGISTERED
    table.mark_registered(r"C:\elsewhere\z", record(r"C:\elsewhere\z"))  # not listed: nothing happens
    assert table.rowCount() == 3


def test_clear_and_reload(table):
    table.show_result(result(), {})
    table.clear_result()
    assert table.rowCount() == 0 and table.selected_file() is None
    table.show_result(DiscoveryResult(root="x"), {})
    assert table.rowCount() == 0


def test_format_bytes():
    assert format_bytes(0) == "0 bytes" and format_bytes(1234567) == "1,234,567 bytes"


# -- selection API used by batch registration ------------------------------------------------------------------------------


def many_files():
    return DiscoveryResult(
        root=r"C:\lib",
        files=[DiscoveredFile(f"f{i}.txt", rf"C:\lib\f{i}.txt", i, "No restrictions reported") for i in range(5)],
        skipped=[SkippedEntry(r"C:\lib\locked", SKIPPED_DIRECTORY, "Access is denied")],
    )


def test_counts_with_nothing_selected(table):
    known = {path_key(r"C:\lib\f0.txt"): record(r"C:\lib\f0.txt")}  # f0 is already registered
    table.show_result(many_files(), known)
    assert (table.selected_count(), table.eligible_count(), table.selected_eligible_files()) == (0, 4, [])


def test_several_rows_can_be_selected(table):
    table.show_result(many_files(), {})
    assert table.selectionMode() == QAbstractItemView.SelectionMode.ExtendedSelection
    table.selectionModel().select(table.model().index(1, 0), table.selectionModel().SelectionFlag.Select | table.selectionModel().SelectionFlag.Rows)
    table.selectionModel().select(table.model().index(3, 0), table.selectionModel().SelectionFlag.Select | table.selectionModel().SelectionFlag.Rows)
    assert table.selected_count() == 2
    assert [f.name for f in table.selected_eligible_files()] == ["f1.txt", "f3.txt"]  # in list order
    assert table.selected_file() is None  # "the one selected file" needs exactly one


def test_select_all_picks_only_eligible_files(table):
    known = {path_key(r"C:\lib\f0.txt"): record(r"C:\lib\f0.txt"), path_key(r"C:\lib\f2.txt"): record(r"C:\lib\f2.txt", baseline=False)}
    table.show_result(many_files(), known)
    table.select_all_eligible()
    assert [f.name for f in table.selected_eligible_files()] == ["f1.txt", "f3.txt", "f4.txt"]
    assert table.selected_count() == 3  # the registered files and the skipped folder were not selected
    table.clear_selection()
    assert table.selected_count() == 0 and table.selected_eligible_files() == []


def test_a_selected_row_that_becomes_registered_is_no_longer_eligible(table):
    table.show_result(many_files(), {})
    table.select_all_eligible()
    assert len(table.selected_eligible_files()) == 5
    table.mark_registered(r"C:\lib\f2.txt", record(r"C:\lib\f2.txt"))
    assert table.selected_count() == 5 and len(table.selected_eligible_files()) == 4 and table.eligible_count() == 4


def test_a_selected_skipped_entry_is_not_a_file_and_never_eligible(table):
    table.show_result(many_files(), {})
    table.selectRow(5)  # the skipped folder
    assert table.selected_count() == 0 and table.selected_eligible_files() == [] and table.selected_file() is None


def test_batch_results_are_shown_per_file(table):
    table.show_result(many_files(), {})
    table.set_batch_outcome(r"C:\lib\f1.txt", "Missing", "The file was not found.")
    assert table.cell_text(1, 6) == "Missing" and table.item(1, 6).toolTip() == "The file was not found."
    assert table.cell_text(0, 6) == "—"
    table.set_batch_outcome(r"C:\elsewhere\z", "Missing")  # not listed: ignored
    assert table.rowCount() == 6


# -- status chips and row height -------------------------------------------------------------------------------------------------------


def test_the_registration_column_is_drawn_as_a_chip_with_its_word_and_the_rows_are_38_px(table):
    from hash_helper.ui import tokens as tk
    from hash_helper.ui.delegates import STATUS_KEY_ROLE, split_status_text

    assert tk.ROW_HEIGHT == 38 and table.verticalHeader().defaultSectionSize() == 38
    table.show_result(
        DiscoveryResult(root="r", files=[DiscoveredFile("a.txt", "r/a.txt", 1, "ok")], folders_scanned=1),
        {},
    )
    cell = table.item(0, 5)
    assert cell.text() == "Not registered" and cell.data(STATUS_KEY_ROLE) == tk.UNFINISHED  # the word is always there
    from hash_helper.discovery_view import _REGISTRATION_STATUS

    for text, key in (("Registered, with baseline", tk.NEVER), ("Registered, no baseline", tk.NO_BASELINE)):
        assert split_status_text(text)[0] == "Registered"  # the chip says "Registered"; the rest follows in muted text
        assert _REGISTRATION_STATUS[text] == key and key != tk.MATCHED  # never drawn as a verified match
