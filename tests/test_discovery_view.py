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
    assert HEADERS == ("File name", "Full path", "Size", "Outcome", "Accessibility / details", "Registration")


def test_found_files_and_skipped_entries_are_shown(table):
    table.show_result(result(), {})
    assert table.rowCount() == 3
    assert [table.cell_text(0, c) for c in range(6)] == ["a.txt", r"C:\lib\a.txt", "3 bytes", "Found", "No restrictions reported", NOT_REGISTERED]
    assert table.cell_text(1, 2) == "1,234 bytes"
    assert [table.cell_text(2, c) for c in range(6)] == ["locked", r"C:\lib\locked", "—", SKIPPED_DIRECTORY, "Access is denied", "—"]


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
