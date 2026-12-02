"""The Registered files list as a model/view (U1): population, sorting, search, status filter, selection, widths,
scale, keyboard, and the window around it.

Synthetic records and disposable databases only. The timing of very large libraries is measured by
``scripts/benchmark_registered_files.py`` (it reports numbers rather than asserting them, because they depend on
the machine); the tests here pin down the BEHAVIOUR and the structure that keeps it fast, deterministically:
no per-cell items, no column sized from its contents, one model reset per change, display text built lazily.
"""

import sqlite3

import pytest
from PySide6.QtCore import QPoint, Qt
from PySide6.QtGui import QKeySequence
from PySide6.QtTest import QSignalSpy, QTest
from PySide6.QtWidgets import QApplication, QHeaderView

from multi_support import ControlledHash, make_library, pump_until, rows_by_name, wait_run
from hash_helper import file_list, main_window, storage
from hash_helper.file_list import (
    ATTEMPT,
    CAT_CHANGED,
    CAT_MATCH,
    CAT_NEVER,
    CAT_NO_BASELINE,
    CAT_UNFINISHED,
    DEFINITIVE,
    HEADERS,
    NAME,
    PATH,
    REGISTERED,
    SIZE,
    STATUS_FILTERS,
    RegisteredFilesModel,
    RegisteredFileTable,
    format_size_compact,
)
from hash_helper.main_window import PAGE_FILES, PAGE_HISTORY, MainWindow
from hash_helper.storage import FileHistory, RegisteredFile, StoredResult, Store

ABC = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
T1, T2 = "2026-11-30T10:00:00+00:00", "2026-12-01T09:00:00+00:00"


@pytest.fixture(scope="session")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def table(app):
    t = RegisteredFileTable()
    t.resize(1100, 400)
    yield t
    t.deleteLater()


def rec(i, name=None, size=None, baseline=True, folder="Music"):
    name = name or f"file{i:03d}.flac"
    return RegisteredFile(
        i, rf"C:\{folder}\{name}", name, size if size is not None else i * 1000,
        f"2026-11-29T18:{i // 60 % 60:02d}:{i % 60:02d}+00:00", ABC if baseline else None, T1 if baseline else None,
    )


def result(file_id, outcome, run_id=1, at=T1):
    sha = ABC if outcome in ("MATCH", "CHANGED") else None
    return StoredResult(file_id * 10 + run_id, run_id, file_id, 1, outcome, sha, 3 if sha else None, None, None, at)


def hist(file_id, attempt, *, definitive=None, at=T1, run_id=1):
    latest = definitive
    return FileHistory(file_id, run_id, attempt, at, None, latest, definitive)


def names(table):
    return [table.cell_text(r, NAME) for r in range(table.rowCount())]


# -- population -------------------------------------------------------------------------------------------------------------


def test_the_table_is_a_model_view_with_no_per_cell_items(table):
    from PySide6.QtWidgets import QTableView, QTableWidget

    assert isinstance(table, QTableView) and not isinstance(table, QTableWidget)
    assert isinstance(table.model(), RegisteredFilesModel)


def test_default_order_is_registration_order_and_no_column_is_sorted(table):
    table.load([rec(3), rec(1), rec(2)])
    assert names(table) == ["file003.flac", "file001.flac", "file002.flac"]  # as loaded: id order from the database
    assert table.horizontalHeader().sortIndicatorSection() == -1


def test_the_size_column_is_short_and_the_exact_size_is_in_the_tooltip(table):
    table.load([rec(1, size=0), rec(2, size=1023), rec(3, size=1536), rec(4, size=5 * 1024 * 1024 + 300_000)])
    assert [table.cell_text(r, SIZE) for r in range(4)] == ["0 B", "1,023 B", "1.5 KiB", "5.3 MiB"]
    assert "1,536 bytes" in table.cell_tooltip(2, SIZE) and "registered" in table.cell_tooltip(2, SIZE)
    assert table.model().data(table.model().index(0, SIZE), Qt.ItemDataRole.TextAlignmentRole) & int(Qt.AlignmentFlag.AlignRight)
    assert format_size_compact(1024**3) == "1.0 GiB" and format_size_compact(3 * 1024**4) == "3.0 TiB"


def test_long_values_are_available_in_full_in_tooltips(table):
    long_name = "x" * 200 + ".flac"
    table.load([rec(1, name=long_name)])
    assert table.cell_tooltip(0, NAME) == long_name and table.cell_tooltip(0, PATH).endswith(long_name)


# -- sorting ----------------------------------------------------------------------------------------------------------------


def sorted_table(table):
    records = [
        rec(1, "Charlie.flac", size=300), rec(2, "alpha.flac", size=900), rec(3, "Bravo.flac", size=300),
        rec(4, "delta.flac", size=100, folder="Zeta"), rec(5, "echo.flac", size=900, folder="Alpha"),
    ]
    history = {
        1: hist(1, "MATCH", definitive=result(1, "MATCH", at="2026-11-30T10:00:03+00:00"), at="2026-11-30T10:00:03+00:00"),
        2: hist(2, "CHANGED", definitive=result(2, "CHANGED", at="2026-11-30T10:00:01+00:00"), at="2026-11-30T10:00:01+00:00"),
        3: hist(3, "CANCELLED", at=T2),
    }
    table.load(records, history)
    return records


def test_sorting_by_name_ignores_case_and_both_directions_work(table):
    sorted_table(table)
    table.sortByColumn(NAME, Qt.SortOrder.AscendingOrder)
    assert names(table) == ["alpha.flac", "Bravo.flac", "Charlie.flac", "delta.flac", "echo.flac"]
    table.sortByColumn(NAME, Qt.SortOrder.DescendingOrder)
    assert names(table) == ["echo.flac", "delta.flac", "Charlie.flac", "Bravo.flac", "alpha.flac"]


def test_sorting_by_size_keeps_registration_order_among_equal_sizes(table):
    sorted_table(table)
    table.sortByColumn(SIZE, Qt.SortOrder.AscendingOrder)
    assert names(table) == ["delta.flac", "Charlie.flac", "Bravo.flac", "alpha.flac", "echo.flac"]
    table.sortByColumn(SIZE, Qt.SortOrder.DescendingOrder)  # stable also when reversed: ties keep registration order
    assert names(table) == ["alpha.flac", "echo.flac", "Charlie.flac", "Bravo.flac", "delta.flac"]


def test_sorting_by_path_registered_attempt_and_definitive(table):
    sorted_table(table)
    table.sortByColumn(PATH, Qt.SortOrder.AscendingOrder)
    assert names(table)[0] == "echo.flac" and names(table)[-1] == "delta.flac"  # C:\Alpha... first, C:\Zeta... last
    table.sortByColumn(REGISTERED, Qt.SortOrder.DescendingOrder)
    assert names(table)[0] == "echo.flac"
    table.sortByColumn(ATTEMPT, Qt.SortOrder.AscendingOrder)  # never attempted (4, 5) first, then CANCELLED, CHANGED, MATCH
    assert names(table) == ["delta.flac", "echo.flac", "Bravo.flac", "alpha.flac", "Charlie.flac"]
    table.sortByColumn(DEFINITIVE, Qt.SortOrder.DescendingOrder)
    assert names(table)[:2] == ["Charlie.flac", "alpha.flac"]  # MATCH, then CHANGED, before files with no result


def test_a_third_click_returns_to_registration_order(table):
    sorted_table(table)
    registration = names(table)
    table.sortByColumn(NAME, Qt.SortOrder.AscendingOrder)
    assert names(table) != registration
    table.sortByColumn(-1, Qt.SortOrder.AscendingOrder)
    assert names(table) == registration


def test_clicking_a_header_sorts_with_the_real_mouse_and_a_third_click_clears_it(app, table):
    sorted_table(table)
    table.show()
    app.processEvents()
    header = table.horizontalHeader()
    registration = names(table)

    def click(column):
        x = header.sectionViewportPosition(column) + header.sectionSize(column) // 2
        QTest.mouseClick(header.viewport(), Qt.MouseButton.LeftButton, pos=QPoint(x, header.height() // 2))
        app.processEvents()

    click(NAME)
    assert names(table) == ["alpha.flac", "Bravo.flac", "Charlie.flac", "delta.flac", "echo.flac"]
    click(NAME)
    assert names(table)[0] == "echo.flac"
    click(NAME)
    assert names(table) == registration and header.sortIndicatorSection() == -1


def test_sorting_changes_only_the_order_never_a_record_and_keeps_the_selection(table):
    records = sorted_table(table)
    table.select_ids([2, 4])
    table.sortByColumn(NAME, Qt.SortOrder.DescendingOrder)
    assert sorted(table.selected_ids()) == [2, 4] and table.total_count() == 5
    assert [table.model().record_at(r) for r in range(5)] != records
    assert {table.model().record_at(r).id for r in range(5)} == {1, 2, 3, 4, 5}
    assert table.selected_records() == [r for r in (table.model().record_at(i) for i in range(5)) if r.id in (2, 4)]


def test_a_reload_keeps_the_sort_order(table):
    records = sorted_table(table)
    table.sortByColumn(SIZE, Qt.SortOrder.DescendingOrder)
    table.load(records + [rec(6, "foxtrot.flac", size=999)])
    assert names(table)[0] == "foxtrot.flac"


# -- search -----------------------------------------------------------------------------------------------------------------


def search_table(table):
    table.load([
        rec(1, "01 - Intro.flac", folder="Music\\Artist One"), rec(2, "02 - Outro.flac", folder="Music\\Artist One"),
        rec(3, "Intro (live).flac", folder="Music\\Artist Two"), rec(4, "Straße.flac", folder="Music\\Other"),
        rec(5, "100%[x].txt", folder="Docs"),
    ])


def test_search_is_case_insensitive_and_matches_names_and_paths(table):
    search_table(table)
    table.set_filter("INTRO")
    assert names(table) == ["01 - Intro.flac", "Intro (live).flac"]
    table.set_filter("artist two")  # a path term
    assert names(table) == ["Intro (live).flac"]


def test_every_word_must_match_and_the_order_of_words_does_not_matter(table):
    search_table(table)
    table.set_filter("flac intro")
    assert names(table) == ["01 - Intro.flac", "Intro (live).flac"]
    table.set_filter("intro artist one")
    assert names(table) == ["01 - Intro.flac"]
    table.set_filter("intro zzz")
    assert names(table) == [] and table.total_count() == 5


def test_search_text_is_literal_and_unicode_is_case_folded(table):
    search_table(table)
    table.set_filter("[x]")
    assert names(table) == ["100%[x].txt"]
    table.set_filter(".*")  # not a pattern
    assert names(table) == []
    table.set_filter("STRASSE")  # casefold: ß matches ss
    assert names(table) == ["Straße.flac"]


def test_clearing_the_search_restores_every_row_in_the_current_order(table):
    search_table(table)
    table.sortByColumn(NAME, Qt.SortOrder.DescendingOrder)
    ordered = names(table)
    table.set_filter("intro")
    table.set_filter("")
    assert names(table) == ordered


def test_search_applies_on_top_of_the_sort(table):
    search_table(table)
    table.sortByColumn(NAME, Qt.SortOrder.DescendingOrder)
    table.set_filter("intro")
    assert names(table) == ["Intro (live).flac", "01 - Intro.flac"]


# -- status filter ----------------------------------------------------------------------------------------------------------


def status_table(table):
    records = [
        rec(1), rec(2), rec(3), rec(4), rec(5), rec(6), rec(7, baseline=False), rec(8), rec(9),
    ]
    history = {
        1: hist(1, "MATCH", definitive=result(1, "MATCH")),
        2: hist(2, "CHANGED", definitive=result(2, "CHANGED")),
        3: hist(3, "MISSING", definitive=result(3, "MISSING")),
        4: hist(4, "INACCESSIBLE", definitive=result(4, "INACCESSIBLE")),
        5: hist(5, "INCOMPLETE", at=T2, run_id=2),  # attempted, no definitive result at all
        6: hist(6, "CANCELLED", definitive=result(6, "MATCH"), at=T2, run_id=2),  # older MATCH, newer attempt cancelled
        # 7: registered without a baseline; 8, 9: baseline, never attempted
    }
    table.load(records, history)


def ids_for(table, label):
    mask = dict(STATUS_FILTERS)[label]
    table.set_filter("", mask)
    return [table.model().record_at(r).id for r in range(table.rowCount())]


def test_each_status_choice_selects_the_stored_status_it_names(table):
    status_table(table)
    assert ids_for(table, "All files") == [1, 2, 3, 4, 5, 6, 7, 8, 9]
    assert ids_for(table, "Last result: Changed") == [2]
    assert ids_for(table, "Last result: Missing") == [3]
    assert ids_for(table, "Last result: Inaccessible") == [4]
    assert ids_for(table, "Last result: Match (historical)") == [1, 6]
    assert ids_for(table, "Never verified (has a baseline)") == [8, 9]
    assert ids_for(table, "No baseline") == [7]
    assert ids_for(table, "Latest attempt not finished") == [5, 6]


def test_a_file_whose_newest_attempt_did_not_finish_is_found_by_both_questions(table):
    status_table(table)
    # file 6: the last DEFINITIVE result is an old MATCH, but its newest attempt was cancelled
    assert 6 in ids_for(table, "Last result: Match (historical)")
    assert 6 in ids_for(table, "Latest attempt not finished")
    assert table.cell_text(table.model().rows_for_ids([6])[0], ATTEMPT).startswith("Cancelled")  # shown as what it was


def test_text_and_status_combine_and_filters_never_change_the_total(table):
    status_table(table)
    table.set_filter("file00", CAT_MATCH)
    assert [table.model().record_at(r).id for r in range(table.rowCount())] == [1, 6]
    table.set_filter("file006", CAT_MATCH)
    assert [table.model().record_at(r).id for r in range(table.rowCount())] == [6]
    assert table.total_count() == 9


def test_when_the_history_cannot_be_loaded_only_the_unfiltered_list_makes_sense(table):
    table.load([rec(1), rec(2)], None)  # None: the stored history could not be read
    assert table.cell_text(0, ATTEMPT) == file_list.HISTORY_UNAVAILABLE
    table.set_filter("", CAT_MATCH | CAT_CHANGED | CAT_NEVER | CAT_NO_BASELINE | CAT_UNFINISHED)
    assert table.rowCount() == 0  # nothing is claimed about files whose history is unknown
    table.set_filter("", 0)
    assert table.rowCount() == 2


# -- selection --------------------------------------------------------------------------------------------------------------


def test_the_selection_survives_a_reload_by_registration_not_by_row(table):
    records = [rec(i) for i in range(1, 6)]
    table.load(records)
    table.select_ids([2, 4])
    table.load([rec(0)] + records)  # a new first row: every row moves
    assert table.selected_ids() == [2, 4]


def test_filtering_drops_selected_rows_that_are_hidden_and_does_not_bring_them_back(table):
    search_table(table)
    table.select_ids([1, 2, 3])
    table.set_filter("intro")  # hides file 2
    assert table.selected_ids() == [1, 3]
    table.set_filter("")
    assert table.selected_ids() == [1, 3]  # a hidden row is not silently re-selected


def test_selection_helpers_follow_the_rows_shown(table):
    search_table(table)
    table.sortByColumn(NAME, Qt.SortOrder.DescendingOrder)
    table.select_ids([1, 3])
    assert [r.id for r in table.selected_records()] == [r.id for r in table.selected_records()]
    assert table.selected_count() == 2 and table.selected_record() is None and table.selected_id() is None
    table.select_id(4)
    assert table.selected_id() == 4 and table.selected_record().file_name == "Straße.flac"
    table.set_filter("zzz")
    assert table.selected_count() == 0 and table.selected_record() is None


def test_neighbouring_rows_are_selected_as_one_range(table):
    table.load([rec(i) for i in range(1, 11)])
    table.select_ids([2, 3, 4, 5, 8, 9])
    assert len(table.selectionModel().selection()) == 2
    assert table.selected_ids() == [2, 3, 4, 5, 8, 9]


def test_a_selection_of_too_many_separate_ranges_is_not_restored(table, monkeypatch):
    monkeypatch.setattr(file_list, "MAX_SELECTION_RANGES", 3)
    table.load([rec(i) for i in range(1, 21)])
    table.select_ids([1, 3, 5])
    assert table.selected_ids() == [1, 3, 5]
    table.select_ids([1, 3, 5, 7])  # four separate runs: over the limit, so nothing is selected rather than freezing
    assert table.selected_ids() == []


def test_the_selection_signal_fires_for_a_reload_a_sort_and_a_filter(table):
    table.load([rec(i) for i in range(1, 6)])
    seen = []
    table.itemSelectionChanged.connect(lambda: seen.append(1))
    table.load([rec(i) for i in range(1, 6)])
    table.sortByColumn(NAME, Qt.SortOrder.DescendingOrder)
    table.set_filter("file")
    assert len(seen) >= 3  # at least one per change (a sort may add one more)


# -- updates without reloading --------------------------------------------------------------------------------------------


def test_one_stored_result_changes_one_row_with_one_signal_and_no_reset(table):
    table.load([rec(1), rec(2), rec(3)])
    model = table.model()
    changed, reset = [], QSignalSpy(model.modelReset)
    model.dataChanged.connect(lambda first, last, *_: changed.append((first.row(), first.column(), last.row(), last.column())))
    table.update_history(2, hist(2, "MATCH", definitive=result(2, "MATCH")))
    assert changed == [(1, 0, 1, len(HEADERS) - 1)] and reset.count() == 0
    assert table.cell_text(1, ATTEMPT).startswith("MATCH, ") and table.cell_text(0, ATTEMPT) == file_list.NEVER_ATTEMPTED


def test_an_update_never_moves_a_row_until_the_next_reload_sort_or_filter(table):
    table.load([rec(1), rec(2), rec(3)])
    table.set_filter("", CAT_CHANGED)
    assert table.rowCount() == 0
    table.update_history(2, hist(2, "CHANGED", definitive=result(2, "CHANGED")))
    assert table.rowCount() == 0  # not re-filtered while rows are updated
    table.set_filter("", CAT_CHANGED)  # the same choice again changes nothing
    assert table.rowCount() == 0
    table.set_filter("", 0)
    table.set_filter("", CAT_CHANGED)
    assert [table.model().record_at(r).id for r in range(table.rowCount())] == [2]


def test_updating_a_hidden_or_unknown_row_is_harmless(table):
    table.load([rec(1), rec(2)])
    table.set_filter("file001")
    changed = QSignalSpy(table.model().dataChanged)
    table.update_history(2, hist(2, "MATCH", definitive=result(2, "MATCH")))  # hidden
    table.update_history(99, hist(99, "MATCH", definitive=result(99, "MATCH")))  # not registered
    assert changed.count() == 0 and table.history_of(2) is not None


def test_pending_rows_change_with_one_signal_and_are_released_by_their_result(table):
    table.load([rec(1), rec(2), rec(3)])
    changed = QSignalSpy(table.model().dataChanged)
    table.set_pending([1, 2])
    assert changed.count() == 1
    assert table.cell_text(0, ATTEMPT) == file_list.IN_PROGRESS and table.cell_text(2, ATTEMPT) == file_list.NEVER_ATTEMPTED
    table.update_history(1, hist(1, "MATCH", definitive=result(1, "MATCH")))
    assert table.cell_text(0, ATTEMPT).startswith("MATCH") and table.cell_text(1, ATTEMPT) == file_list.IN_PROGRESS


# -- the structure that keeps it fast --------------------------------------------------------------------------------------


def test_no_column_is_sized_from_its_contents_and_rows_have_a_fixed_height(table):
    header = table.horizontalHeader()
    for column in range(len(HEADERS)):
        assert header.sectionResizeMode(column) != QHeaderView.ResizeMode.ResizeToContents
    assert header.sectionResizeMode(PATH) == QHeaderView.ResizeMode.Stretch
    assert table.verticalHeader().sectionResizeMode(0) == QHeaderView.ResizeMode.Fixed
    assert not table.verticalHeader().isVisible() or table.verticalHeader().isHidden()


def test_the_header_has_its_own_empty_selection_model_so_select_all_stays_cheap(table):
    # A header asks its selection model whether each whole column is selected every time it paints, and that
    # question walks every row: with the list's own selection model, Select All on 100,000 rows took 11 s a repaint.
    table.load([rec(i) for i in range(1, 301)])
    table.selectAll()
    header_selection = table.horizontalHeader().selectionModel()
    assert header_selection is not table.selectionModel() and not header_selection.hasSelection()
    assert table.selected_count() == 300


def test_a_load_is_one_model_reset_and_a_sort_or_filter_is_one_too(table):
    model = table.model()
    reset = QSignalSpy(model.modelReset)
    inserted = QSignalSpy(model.rowsInserted)
    table.load([rec(i) for i in range(1, 2001)])
    assert reset.count() == 1 and inserted.count() == 0
    table.sortByColumn(SIZE, Qt.SortOrder.DescendingOrder)
    assert reset.count() == 2
    table.set_filter("file00")
    assert reset.count() == 3
    table.set_filter("file00")  # no change: nothing happens
    assert reset.count() == 3


def test_display_text_is_built_only_for_rows_that_are_drawn(app, table, monkeypatch):
    built = []
    original = file_list._Row.__init__

    def counting(self, *args, **kwargs):
        built.append(1)
        original(self, *args, **kwargs)

    monkeypatch.setattr(file_list._Row, "__init__", counting)
    table.show()
    table.load([rec(i) for i in range(1, 5001)])
    app.processEvents()
    assert 0 < len(built) < 500  # roughly the rows on screen, never the 5,000 loaded
    table.sortByColumn(NAME, Qt.SortOrder.DescendingOrder)  # sorting needs no display text at all
    table.sortByColumn(SIZE, Qt.SortOrder.AscendingOrder)
    app.processEvents()
    assert len(built) < 1000


def test_widths_chosen_by_the_user_survive_reloads_sorts_and_filters(app, table):
    table.show()
    table.load([rec(i) for i in range(1, 50)])
    app.processEvents()
    table.horizontalHeader().resizeSection(NAME, 333)
    table.load([rec(i) for i in range(1, 50)])
    table.sortByColumn(SIZE, Qt.SortOrder.DescendingOrder)
    table.set_filter("file01")
    assert table.horizontalHeader().sectionSize(NAME) == 333


def test_column_widths_can_be_read_and_set_and_the_path_column_is_left_to_stretch(table):
    widths = table.column_widths()
    assert PATH not in widths and set(widths) == {NAME, SIZE, REGISTERED, ATTEMPT, DEFINITIVE}
    table.set_column_widths({NAME: 250, PATH: 999, 77: 5, SIZE: -3})
    assert table.horizontalHeader().sectionSize(NAME) == 250
    assert table.horizontalHeader().sectionSize(SIZE) == widths[SIZE]  # a nonsense width is ignored


def test_the_default_widths_leave_the_path_room_and_need_no_horizontal_scrollbar_at_the_default_window_width(app):  # noqa: E501
    t = RegisteredFileTable()
    char = t.fontMetrics().averageCharWidth()
    t.resize(150 * char, 400)  # the table of the default window (1280 px less the navigation rail) is about this wide
    t.show()
    t.load([rec(i) for i in range(1, 40)])
    app.processEvents()
    assert not t.horizontalScrollBar().isVisible()
    assert t.horizontalHeader().sectionSize(PATH) > 20 * char  # the status columns are wide; the path still gets room
    t.deleteLater()


# -- scale (correctness only; the timings are in scripts/benchmark_registered_files.py) -----------------------------------


def test_twenty_thousand_rows_sort_filter_and_select_correctly(table):
    n = 20_000
    records = [rec(i, f"track {i:05d}.flac", size=(i * 7919) % 10_007) for i in range(1, n + 1)]
    history = {i: hist(i, "MATCH", definitive=result(i, "MATCH")) for i in range(1, n + 1, 2)}
    table.load(records, history)
    assert table.rowCount() == n == table.total_count()

    table.sortByColumn(SIZE, Qt.SortOrder.AscendingOrder)
    sizes = [table.model().record_at(r).size_bytes for r in range(n)]
    assert sizes == sorted(sizes)

    table.set_filter("track 0001")  # two words: a name or path containing "track" AND "0001"
    expected = sorted(r.id for r in records if "track" in r.file_name and "0001" in r.file_name)
    assert sorted(table.model().record_at(r).id for r in range(table.rowCount())) == expected

    table.set_filter("", CAT_MATCH)
    assert table.rowCount() == n // 2 and all(table.model().record_at(r).id % 2 == 1 for r in range(table.rowCount()))
    table.set_filter("", CAT_NEVER)
    assert table.rowCount() == n // 2

    table.set_filter("")
    table.selectAll()
    assert table.selected_count() == n and len(table.selectionModel().selection()) == 1
    table.load(records, history)
    assert table.selected_count() == n  # one range: restored at once


def test_selecting_every_row_then_filtering_keeps_exactly_the_rows_that_remain(table):
    records = [rec(i, f"song {i:04d}.flac") for i in range(1, 3001)]
    table.load(records)
    table.selectAll()
    table.set_filter("song 000")  # names containing "song" and "000": 0001-0009 and 1000, 2000, 3000
    assert table.rowCount() == 12 and table.selected_count() == 12


# -- keyboard ---------------------------------------------------------------------------------------------------------------


def test_the_arrow_keys_and_select_all_work_on_the_list(app, table):
    table.show()
    table.load([rec(i) for i in range(1, 8)])
    table.setFocus()
    app.processEvents()
    QTest.keyClick(table, Qt.Key.Key_Down)
    assert table.selected_count() <= 1
    table.selectRow(0)
    QTest.keyClick(table, Qt.Key.Key_Down)
    assert table.selected_id() == 2
    QTest.keyClick(table, Qt.Key.Key_Down, Qt.KeyboardModifier.ShiftModifier)
    assert table.selected_ids() == [2, 3]
    QTest.keyClick(table, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    assert table.selected_count() == 7
    QTest.keyClick(table, Qt.Key.Key_Up)  # a plain arrow key goes back to one selected row
    assert table.selected_id() == 2


def test_select_all_covers_only_the_rows_the_filter_shows(app, table):
    table.show()
    search_table(table)
    table.set_filter("intro")
    table.setFocus()
    QTest.keyClick(table, Qt.Key.Key_A, Qt.KeyboardModifier.ControlModifier)
    assert sorted(table.selected_ids()) == [1, 3]


# -- storage: the listing query ---------------------------------------------------------------------------------------------


def test_the_listing_query_gives_every_registration_with_its_baseline_or_none(tmp_path):
    store = Store.open(tmp_path / "list.db")
    try:
        files = []
        for i in range(60):
            p = tmp_path / f"f{i}.bin"
            p.write_bytes(bytes([i]) * 5)
            files.append(p)
        from hash_helper.hashing import hash_file

        for i, p in enumerate(files):
            if i % 3 == 0:
                store.add_registration_without_baseline(p, 5)
            else:
                store.add_registration(hash_file(p))
        records = store.list_registered()
        assert [r.id for r in records] == sorted(r.id for r in records) and len(records) == 60
        assert [r.baseline_sha256 is None for r in records] == [i % 3 == 0 for i in range(60)]
        assert all(r.baseline_created_at for r in records if r.baseline_sha256)
        # the same rows as the single-file lookup gives
        for record in records[:5] + records[-5:]:
            assert store.get_by_path(record.path) == record
    finally:
        store.close()


def test_the_listing_query_has_no_per_file_lookup(tmp_path):
    store = Store.open(tmp_path / "plan.db")
    try:
        plan = " ".join(row[3] for row in store._conn.execute("EXPLAIN QUERY PLAN " + storage._SELECT_ALL + " ORDER BY f.id"))
        assert "CORRELATED" not in plan  # a lookup per file would make the listing grow with the square of the library
    finally:
        store.close()


def test_the_overview_shares_one_object_for_one_stored_result(tmp_path):
    from hash_helper.hashing import hash_file

    store = Store.open(tmp_path / "ov.db")
    try:
        p = tmp_path / "a.bin"
        p.write_bytes(b"abc")
        record = store.add_registration(hash_file(p))
        run = store.begin_verification(record.id, ABC)
        store.record_verification_result(run, "MATCH", current_sha256=ABC, current_size=3)
        history = store.verification_overview()[record.id]
        assert history.definitive is history.latest_result  # the same immutable row, built once
        assert history.definitive.outcome == "MATCH" and history.attempt_state == "MATCH"
    finally:
        store.close()


# -- the window around the list ---------------------------------------------------------------------------------------------


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "appdata" / "list.db"


@pytest.fixture
def store(db_path):
    s = Store.open(db_path)
    yield s
    s.close()


@pytest.fixture
def window(app, store):
    w = MainWindow(store=store)
    w._tabs.setCurrentIndex(PAGE_FILES)  # these tests are about the Registered files page; the app opens on the Dashboard
    w.show()
    yield w
    w.close()


@pytest.fixture
def hasher(monkeypatch):
    controlled = ControlledHash()
    monkeypatch.setattr(main_window, "hash_file", controlled)
    return controlled


def three_files(store, tmp_path):
    return make_library(
        store, tmp_path,
        [("alpha.bin", b"abc", True), ("bravo.bin", b"hello", True), ("charlie.bin", b"abc", False)],
    )


def type_search(app, window, text):
    window._list_search.clear()
    QTest.keyClicks(window._list_search, text)
    pump_until(app, lambda: not window._list_filter_timer.isActive())


def test_the_search_box_and_status_choice_filter_the_list_and_say_how_many_are_shown(app, window, store, tmp_path):
    three_files(store, tmp_path)
    window.refresh_list()
    assert window._list.rowCount() == 3 and window._list_count.text() == "3 registered files"
    type_search(app, window, "ALPHA")
    assert [window._list.cell_text(r, NAME) for r in range(window._list.rowCount())] == ["alpha.bin"]
    assert window._list_count.text() == "Showing 1 of 3 registered files"
    window._list_search.clear()
    pump_until(app, lambda: window._list.rowCount() == 3)
    window._list_status_filter.setCurrentIndex(window._list_status_filter.findData(CAT_NO_BASELINE))
    assert [window._list.cell_text(r, NAME) for r in range(window._list.rowCount())] == ["charlie.bin"]
    assert window._list_count.text() == "Showing 1 of 3 registered files"


def test_typing_waits_for_a_pause_before_filtering(app, window, store, tmp_path):
    three_files(store, tmp_path)
    window.refresh_list()
    window._list_search.clear()
    QTest.keyClicks(window._list_search, "zz")
    assert window._list.rowCount() == 3 and window._list_filter_timer.isActive()  # not yet applied
    pump_until(app, lambda: window._list.rowCount() == 0)


def test_when_nothing_matches_the_list_says_so_and_the_files_are_still_registered(app, window, store, tmp_path):
    three_files(store, tmp_path)
    window.refresh_list()
    type_search(app, window, "no such file")
    assert window._list.rowCount() == 0 and window._list_count.text() == "Showing 0 of 3 registered files"
    assert window._list_note.isVisible() and "still covers all of them" in window._list_note.text()
    assert window._list.isVisible() and window._list_filter_bar.isVisible()
    window._list_search.clear()
    pump_until(app, lambda: window._list.rowCount() == 3)
    assert not window._list_note.isVisible()


def test_with_no_registrations_there_is_no_filter_bar(window):
    assert not window._list_filter_bar.isVisible() and window._list_count.text() == ""


def test_verify_all_covers_every_registered_file_whatever_the_filter_shows(app, window, store, db_path, tmp_path, hasher):
    three_files(store, tmp_path)
    window.refresh_list()
    type_search(app, window, "alpha")
    assert window._list.rowCount() == 1
    window.verify_all_registered()
    wait_run(app, window)
    assert hasher.calls == ["alpha.bin", "bravo.bin"]  # charlie has no baseline: skipped, as before; nothing hidden was skipped
    assert sqlite3.connect(db_path).execute("SELECT count(*) FROM verification_run_targets").fetchone()[0] == 2
    assert "Skipped 1 file with no trusted baseline" in window._status.text()


def test_verify_all_stays_available_when_the_filter_shows_no_rows(app, window, store, db_path, tmp_path, hasher):
    three_files(store, tmp_path)
    window.refresh_list()
    type_search(app, window, "nothing matches this")
    assert window._list.rowCount() == 0
    assert window._list_verify_all_button.isEnabled()  # it depends on the registered files, not on the rows shown
    window.verify_all_registered()
    wait_run(app, window)
    assert hasher.calls == ["alpha.bin", "bravo.bin"]


def test_verify_selected_acts_only_on_the_selected_rows_that_are_shown(app, window, store, tmp_path, hasher):
    three_files(store, tmp_path)
    window.refresh_list()
    window._list.selectAll()
    type_search(app, window, "bravo")  # hides alpha and charlie, which were selected
    assert window._list.selected_count() == 1
    window.verify_selected_files()
    wait_run(app, window)
    assert hasher.calls == ["bravo.bin"]


def test_the_two_verification_columns_stay_distinct_and_the_filters_follow_them(app, window, store, tmp_path, hasher):
    lib = three_files(store, tmp_path)
    window.refresh_list()
    window.verify_all_registered()
    wait_run(app, window)
    alpha = lib["alpha.bin"][0]
    run = store.begin_verification(alpha.id, ABC)  # a newer attempt for alpha ...
    store.end_verification(run, "cancelled")  # ... that was cancelled
    window.refresh_list()
    row = rows_by_name(window)["alpha.bin"]
    assert row[0].startswith("Cancelled, no result") and "older than the latest attempt" in row[1] and row[1].startswith("MATCH")
    window._list_status_filter.setCurrentIndex(window._list_status_filter.findData(CAT_UNFINISHED))
    assert [window._list.cell_text(r, NAME) for r in range(window._list.rowCount())] == ["alpha.bin"]
    window._list_status_filter.setCurrentIndex(window._list_status_filter.findData(CAT_MATCH))
    assert sorted(window._list.cell_text(r, NAME) for r in range(window._list.rowCount())) == ["alpha.bin", "bravo.bin"]


def test_a_run_keeps_updating_rows_in_place_while_a_filter_is_active(app, window, store, tmp_path, hasher):
    three_files(store, tmp_path)
    window.refresh_list()
    window._list_status_filter.setCurrentIndex(window._list_status_filter.findData(CAT_NEVER))
    assert window._list.rowCount() == 2
    window.verify_all_registered()
    wait_run(app, window)  # the run ends with a reload: the rows now follow the filter again
    assert window._list.rowCount() == 0 and window._list_count.text() == "Showing 0 of 3 registered files"


def test_ctrl_f_goes_to_the_search_box_and_escape_clears_it_and_returns_to_the_list(app, window, store, tmp_path):
    three_files(store, tmp_path)
    window.refresh_list()
    window.activateWindow()
    QTest.qWaitForWindowActive(window)
    window._tabs.setCurrentIndex(PAGE_HISTORY)
    QTest.keySequence(window, QKeySequence(QKeySequence.StandardKey.Find))
    app.processEvents()
    assert window._tabs.currentIndex() == PAGE_FILES and window._list_search.hasFocus()
    QTest.keyClicks(window._list_search, "alpha")
    pump_until(app, lambda: window._list.rowCount() == 1)
    QTest.keyClick(window._list_search, Qt.Key.Key_Escape)
    pump_until(app, lambda: window._list.rowCount() == 3)
    assert window._list_search.text() == "" and window._list.hasFocus()


def test_the_tab_order_runs_search_then_status_then_list(window):
    chain, widget = [], window._list_search
    for _ in range(24):  # the chain also holds widgets that never take focus (labels, cards)
        chain.append(widget)
        widget = widget.nextInFocusChain()
    positions = [chain.index(w) for w in (window._list_search, window._list_status_filter, window._list)]
    assert positions == sorted(positions) and len(set(positions)) == 3
    # nothing that can take keyboard focus sits between the status filter and the list
    between = chain[positions[1] + 1 : positions[2]]
    assert not [w for w in between if w.focusPolicy() != Qt.FocusPolicy.NoFocus and w.isVisibleTo(window)], between
    assert window._list_search.accessibleName() and window._list_status_filter.accessibleName()


def test_the_registered_list_is_still_locked_while_an_operation_runs(app, window, store, tmp_path, hasher):
    three_files(store, tmp_path)
    window.refresh_list()
    hasher.block("alpha.bin")
    window._list.selectAll()
    window.verify_selected_files()
    pump_until(app, lambda: hasher.started["alpha.bin"].is_set())
    assert not window._list.isEnabled()  # no conflicting operation while one is running
    window._cancel_hashing()
    wait_run(app, window)
    assert window._list.isEnabled()
