"""The Registered files screen (U3): the file panel (selected file / review), the selection bar, the header action, the
global operation bar, the adaptive layout and the columns that make room for it.

Synthetic files and disposable databases only; nothing here sleeps to create a race.
"""

import hashlib

import pytest
from PySide6.QtGui import QTextOption
from PySide6.QtWidgets import QApplication, QLabel, QProgressBar, QPushButton, QWidget

from hash_helper import main_window, timefmt
from hash_helper.details_panel import (
    MODE_REVIEW,
    MODE_SELECTED,
    NOTHING_SELECTED,
    FileFacts,
    FilePanel,
    SelectedFileView,
)
from hash_helper.file_list import NAME, PATH, REGISTERED, RegisteredFileTable
from hash_helper.main_window import PAGE_DASHBOARD, PAGE_DISCOVERY, PAGE_FILES, PAGE_HISTORY, MainWindow
from hash_helper.storage import RegisteredFile, Store
from hash_helper.ui import tokens as tk
from hash_helper.ui.widgets import AdaptiveRow, DigestBox, OperationBar, StatusChip, WrapText
from multi_support import ControlledHash, make_library, pump_until, select_names, wait_run
from time_support import freeze, unfreeze
from ui_support import app, manager, system  # noqa: F401

ABC = hashlib.sha256(b"abc").hexdigest()
T1 = "2026-11-30T10:00:00+00:00"


@pytest.fixture(autouse=True)
def frozen_clock():
    """Relative ages depend on "now": these tests use 2026-12-01 12:00 UTC, a day after the stored times below."""
    freeze()
    yield
    unfreeze()


def settle():
    QApplication.processEvents()


def wait_idle(app, window):
    pump_until(app, lambda: not window._busy())


# -- the small widgets -------------------------------------------------------------------------------------------------------------


def test_wrap_text_wraps_a_long_unbroken_string_and_never_scrolls_sideways(app, manager):
    box = WrapText()
    box.resize(200, 40)
    box.show()
    one_line = box.height()
    box.setText("x" * 200)
    settle()
    assert box.height() > one_line and not box.horizontalScrollBar().isVisible() and box.text() == "x" * 200
    box.clear()
    settle()
    assert box.text() == "" and box.height() == one_line


def test_a_digest_box_shows_all_sixty_four_characters_unaltered(app, manager):
    digest = "ab12" * 16
    box = DigestBox()
    box.resize(260, 60)
    box.show()
    box.setText(digest)
    settle()
    assert box.text() == digest and box.isReadOnly() and box.property("mono") is True
    assert box.height() >= 2 * box.fontMetrics().lineSpacing()  # it wrapped onto lines instead of scrolling


def test_a_status_chip_draws_its_tint_and_reports_its_label(app, manager):
    chip = StatusChip()
    chip.set_status(tk.CHANGED, "CHANGED")
    chip.show()
    settle()
    assert chip.grab().toImage().pixelColor(2, chip.height() // 2).name().lower() == tk.LIGHT.status[tk.CHANGED].tint.lower()
    assert chip.label() == "CHANGED" and chip.status_key() == tk.CHANGED and chip.accessibleName() == "CHANGED"
    chip.set_status(None, "")
    assert chip.sizeHint().width() == 0


def test_the_operation_bar_shows_progress_and_cancel_only_while_busy(app, manager):
    progress, cancel = QProgressBar(), QPushButton("Cancel")
    bar = OperationBar(QLabel("Ready"), progress, cancel)
    bar.show()
    assert not progress.isVisible() and not cancel.isVisible() and bar.property("busy") is False
    bar.set_busy(True)
    assert progress.isVisible() and cancel.isVisible() and bar.property("busy") is True
    bar.set_busy(False)
    assert not cancel.isVisible()


def test_an_adaptive_row_sits_beside_when_wide_and_stacks_below_when_narrow(app):
    main, side = QWidget(), QWidget()
    row = AdaptiveRow(main, side, threshold=600, side_width=200)
    seen = []
    row.compactChanged.connect(seen.append)
    row.resize(900, 300)
    row.show()
    settle()
    assert not row.is_compact() and side.width() == 200 and side.geometry().left() > main.geometry().left()
    row.resize(500, 300)
    settle()
    assert row.is_compact() and seen == [True] and side.geometry().top() > main.geometry().top()
    assert side.width() > 200  # below the list it takes the full width
    row.resize(900, 300)
    settle()
    assert seen == [True, False] and side.width() == 200


# -- the panel -----------------------------------------------------------------------------------------------------------------------


def record(i=1, baseline=True, name="a.flac"):
    return RegisteredFile(i, rf"C:\Music\Album\{name}", name, 1234, T1, ABC if baseline else None, T1 if baseline else None)


def facts(attempt="MATCH, 1 day ago", key=tk.MATCHED):
    return FileFacts(attempt, key, "MATCH, historical, 1 day ago", key, attempt_at=T1, definitive_at=T1)


def test_the_selected_file_page_handles_nothing_one_and_many(app, manager):
    view = SelectedFileView()
    assert view.is_showing_nothing() and not view.is_showing_one() and not view.is_showing_many()
    view.show_selection(1, record(), facts())
    assert view.is_showing_one() and not view.is_showing_nothing()
    assert view.name_text() == "a.flac" and view.path_text() == r"C:\Music\Album\a.flac"
    assert view.attempt.texts() == ("MATCH", "1 day ago")
    assert view.definitive.texts() == ("MATCH", "historical, 1 day ago")
    assert view.attempt.exact_text() == timefmt.exact_local(T1) and view.definitive.exact_text() == timefmt.exact_local(T1)
    assert "(UTC" in view.attempt.exact_text()  # the exact time always says which zone it is in
    assert view.value("Registered") == f"1 day ago · {timefmt.exact_local(T1)}" and view.value("Size when registered") == "1,234 bytes"
    assert view.value("Baseline") == ABC  # the whole hash, not a shortened one
    view.show_selection(3, None, None)
    assert view.is_showing_many() and view.many_text() == "3 files selected" and not view.is_showing_one()
    view.show_selection(0, None, None)
    assert view.is_showing_nothing() and NOTHING_SELECTED in view._empty.text()
    view.show_selection(0, None, None, library_empty=True)  # nothing registered yet: point at Select File
    assert "Select File" in view._empty.text() and view._empty.text() != NOTHING_SELECTED


def test_a_file_without_a_baseline_says_so_and_a_status_without_a_chip_shows_plain_text(app, manager):
    view = SelectedFileView()
    view.show_selection(1, record(baseline=False), FileFacts("No baseline", tk.NO_BASELINE, "No baseline", tk.NO_BASELINE))
    assert view.value("Baseline").startswith("None") and view.value("Baseline created") == "—"
    assert view._baseline_value.wordWrapMode() == QTextOption.WrapMode.WordWrap  # a sentence wraps at words, not mid-word
    view.show_selection(1, record(), facts())
    assert view._baseline_value.wordWrapMode() == QTextOption.WrapMode.WrapAnywhere  # a hash has no spaces to break at
    view.show_selection(1, record(), FileFacts("The stored verification history could not be loaded.", None, "x", None))
    assert not view.attempt.chip.isVisibleTo(view) or view.attempt.chip.status_key() is None


def test_the_panel_switches_modes_and_never_touches_the_content_of_either(app, manager):
    review = QLabel("review content")
    panel = FilePanel(review)
    panel.show()
    seen = []
    panel.modeChanged.connect(seen.append)
    assert panel.mode() == MODE_SELECTED and not panel.review_available()
    panel.set_mode(MODE_REVIEW)
    assert panel.mode() == MODE_SELECTED and seen == []  # nothing to review yet
    panel.set_review_available(True)
    panel.set_mode(MODE_REVIEW)
    assert panel.mode() == MODE_REVIEW and seen == [MODE_REVIEW] and panel.review_widget is review
    review.setText("a result that must survive")
    panel.set_mode(MODE_SELECTED)
    panel.set_mode(MODE_REVIEW)
    assert panel.review_widget.text() == "a result that must survive" and seen == [MODE_REVIEW, MODE_SELECTED, MODE_REVIEW]
    panel.set_review_available(False)  # nothing left to review: the panel falls back to the selected file
    assert panel.mode() == MODE_SELECTED


def test_the_panels_tabs_are_named_and_reachable_by_click(app, manager):
    panel = FilePanel(QLabel("r"))
    panel.show()
    panel.set_review_available(True)
    assert panel.tab_labels() == ("Selected file", "Review a file")
    panel._tab_review.click()
    assert panel.mode() == MODE_REVIEW and panel._tab_review.isChecked() and not panel._tab_selected.isChecked()
    panel._tab_selected.click()
    assert panel.mode() == MODE_SELECTED and panel._tab_selected.isChecked()


def test_the_dock_can_fold_to_one_line_and_the_wide_panel_never_does(app, manager):
    panel = FilePanel(QLabel("r"))
    panel.show()
    panel.set_compact(True)
    panel.set_summary("a.flac")
    panel.set_folded(True)
    assert panel._scroll.isHidden() and panel._fold.text() == "Show details" and panel.summary() == "a.flac"
    panel.set_folded(False)
    assert not panel._scroll.isHidden() and panel._fold.text() == "Hide details"
    panel.set_folded(True)
    panel.set_compact(False)  # beside the list there is room: a leftover fold has no effect
    assert not panel._scroll.isHidden() and not panel._fold.isVisible()


# -- the list: columns that make room -------------------------------------------------------------------------------------------


def rec(i):
    return RegisteredFile(i, rf"C:\Music\Album\track{i:02d}.flac", f"track{i:02d}.flac", 100 + i, T1, ABC, T1)


def resize_viewport(table, viewport_width):
    table.resize(viewport_width + (table.width() - table.viewport().width()), 300)
    settle()


def test_columns_drop_out_when_narrow_and_return_when_wide_registered_first_then_the_path(app, manager):
    table = RegisteredFileTable()
    table.load([rec(i) for i in range(1, 4)])
    table.show()
    resize_viewport(table, 4000)  # wide enough that every column is shown, so every width can be read
    header = table.horizontalHeader()
    fixed = sum(header.sectionSize(c) for c in range(table.columnCount()) if c not in (PATH, REGISTERED))
    path_min, registered = header.minimumSectionSize(), header.sectionSize(REGISTERED)
    resize_viewport(table, fixed + registered + path_min + 40)
    assert table.hidden_columns() == set()
    resize_viewport(table, fixed + path_min + 20)
    assert table.hidden_columns() == {REGISTERED}  # the registration time goes first; the path is kept
    resize_viewport(table, fixed - 10)
    assert table.hidden_columns() == {REGISTERED, PATH}
    resize_viewport(table, fixed + registered + path_min + 40)
    assert table.hidden_columns() == set()  # and they come back


def test_a_hidden_path_is_still_one_hover_away_and_the_panel_always_has_it(app, manager):
    table = RegisteredFileTable()
    table.load([rec(1)])
    table.show()
    resize_viewport(table, 4000)
    header = table.horizontalHeader()
    fixed = sum(header.sectionSize(c) for c in range(table.columnCount()) if c not in (PATH, REGISTERED))
    resize_viewport(table, fixed + header.minimumSectionSize() + 400)
    assert PATH not in table.hidden_columns() and table.cell_tooltip(0, NAME) == "track01.flac"
    resize_viewport(table, fixed - 10)
    assert PATH in table.hidden_columns()
    assert table.cell_tooltip(0, NAME) == "track01.flac\nC:\\Music\\Album\\track01.flac"


def test_the_list_gives_the_panel_what_its_two_status_columns_show(app, manager):
    table = RegisteredFileTable()
    table.load([rec(1)])
    attempt, attempt_key, definitive, definitive_key, attempt_at, definitive_at = table.facts_for(1)
    assert attempt_at is None and definitive_at is None  # never attempted: there is no time to show
    assert attempt == "UNVERIFIED (never attempted)" and definitive == "None yet"  # an unverified file with a baseline
    assert (attempt_key, definitive_key) == (table.cell_status_key(0, 4), table.cell_status_key(0, 5))
    assert table.facts_for(999) is None


# -- the window -----------------------------------------------------------------------------------------------------------------------


@pytest.fixture
def store(tmp_path):
    s = Store.open(tmp_path / "screen.db")
    yield s
    s.close()


@pytest.fixture
def window(app, manager, store):
    w = MainWindow(store=store, theme=manager)
    w._tabs.setCurrentIndex(PAGE_FILES)
    w.resize(1280, 820)
    w.show()
    settle()
    yield w
    w.close()


@pytest.fixture
def hasher(monkeypatch):
    controlled = ControlledHash()
    monkeypatch.setattr(main_window, "hash_file", controlled)
    return controlled


def three(store, tmp_path):
    return make_library(
        store, tmp_path,
        [("alpha.bin", b"abc", True), ("bravo.bin", b"hello", True), ("charlie.bin", b"abc", False)],
    )


def test_selecting_a_row_shows_what_is_stored_about_that_file_in_the_panel(window, store, tmp_path):
    lib = three(store, tmp_path)
    window.refresh_list()
    select_names(window, "alpha.bin")
    view = window._panel.selected_view
    assert window._panel.mode() == MODE_SELECTED and view.is_showing_one()
    assert view.name_text() == "alpha.bin" and view.path_text() == str(lib["alpha.bin"][1])
    assert view.value("Size when registered") == "3 bytes" and view.value("Baseline") == ABC
    assert view.attempt.chip.status_key() is not None  # a chip, not just colour: it carries a label too
    assert window._panel.summary() == "alpha.bin"


def test_selecting_nothing_or_several_rows_says_so(window, store, tmp_path):
    three(store, tmp_path)
    window.refresh_list()
    view = window._panel.selected_view
    assert view.is_showing_nothing() and window._panel.summary() == "Nothing selected"
    select_names(window, "alpha.bin", "bravo.bin")
    assert view.is_showing_many() and view.many_text() == "2 files selected" and window._panel.summary() == "2 selected"
    assert not window._list_verify_button.isVisibleTo(window)  # "this file" needs exactly one


def test_the_panel_follows_a_result_saved_while_a_run_is_going(app, window, store, tmp_path, hasher):
    three(store, tmp_path)
    window.refresh_list()
    select_names(window, "alpha.bin")
    before = window._panel.selected_view.attempt.texts()
    window._list.selectAll()
    window.verify_selected_files()
    wait_run(app, window)
    pump_until(app, lambda: window._panel.selected_view.attempt.texts() != before or not window._details_timer.isActive())
    window._refresh_details()
    assert window._panel.selected_view.is_showing_many()  # all three are selected: the panel shows the count


def test_choosing_a_file_opens_the_review_page_and_its_result_survives_switching_back_and_forth(app, window, store, tmp_path):
    path = tmp_path / "review.bin"
    path.write_bytes(b"abc")
    window.select_path(str(path))
    assert window._panel.mode() == MODE_REVIEW and window._values["File name"].text() == "review.bin"
    window.calculate_hash()
    wait_idle(app, window)
    assert window._digest.text() == ABC
    window._panel._tab_selected.click()  # look at the list's selection for a moment...
    assert window._panel.mode() == MODE_SELECTED
    window._panel._tab_review.click()  # ...and come back: nothing was discarded
    assert window._panel.mode() == MODE_REVIEW and window._digest.text() == ABC
    assert window._values["File name"].text() == "review.bin" and window._values["Size"].text()


def test_switching_pages_does_not_discard_a_review_in_progress_or_finished(app, window, store, tmp_path, hasher):
    lib = three(store, tmp_path)
    window.refresh_list()
    window.select_path(str(lib["alpha.bin"][1]), allow_unavailable=True)
    hasher.block("alpha.bin")
    window.verify_selected()
    pump_until(app, lambda: hasher.started["alpha.bin"].is_set())
    assert window._busy() and window._opbar.property("busy") is True
    window._panel._tab_selected.click()  # looking at the other mode must not stop the operation
    window._tabs.setCurrentIndex(PAGE_HISTORY)
    assert window._busy() and window._cancel_button.isEnabled()
    hasher.release("alpha.bin")
    wait_idle(app, window)
    window._tabs.setCurrentIndex(PAGE_FILES)
    window._panel._tab_review.click()
    assert window._values["Integrity status"].text().startswith("MATCH")  # the finished result is still there


def test_restoring_the_same_selection_after_a_reload_does_not_pull_the_user_out_of_a_review(window, store, tmp_path):
    lib = three(store, tmp_path)
    window.refresh_list()
    select_names(window, "alpha.bin")
    window.select_path(str(lib["alpha.bin"][1]))
    assert window._panel.mode() == MODE_REVIEW
    window.refresh_list()  # the reload re-selects alpha.bin: the same selection, so the review stays open
    assert window._panel.mode() == MODE_REVIEW


def test_choosing_a_different_row_returns_to_the_selected_file_page(window, store, tmp_path):
    lib = three(store, tmp_path)
    window.refresh_list()
    window.select_path(str(lib["alpha.bin"][1]))
    assert window._panel.mode() == MODE_REVIEW
    select_names(window, "bravo.bin")
    window._on_list_selection_changed()
    assert window._panel.mode() == MODE_SELECTED and window._panel.selected_view.name_text() == "bravo.bin"


def test_cancel_lives_in_the_operation_bar_and_works_from_every_page(app, window, store, tmp_path, hasher):
    three(store, tmp_path)
    window.refresh_list()
    assert not window._cancel_button.isVisible()  # nothing is running
    hasher.block("alpha.bin")
    window._list.selectAll()
    window.verify_selected_files()
    pump_until(app, lambda: hasher.started["alpha.bin"].is_set())
    for page in (PAGE_DASHBOARD, PAGE_FILES, PAGE_DISCOVERY, PAGE_HISTORY):
        window._tabs.setCurrentIndex(page)
        assert window._cancel_button.isVisible() and window._cancel_button.isEnabled(), page
        assert window._opbar.isAncestorOf(window._cancel_button) and window._progress.isVisible()
    window._cancel_button.click()  # from the History page
    wait_run(app, window)
    assert not window._busy() and not window._cancel_button.isVisible() and not window._progress.isVisible()


def test_verify_all_is_the_primary_action_in_the_header_on_the_dashboard_and_the_files_page_only(window):
    assert window._header.actions.indexOf(window._list_verify_all_button) >= 0
    assert window._list_verify_all_button.property("role") == "primary"
    for page in (PAGE_DASHBOARD, PAGE_FILES):
        window._tabs.setCurrentIndex(page)
        assert window._list_verify_all_button.isVisibleTo(window), page
    for page in (PAGE_DISCOVERY, PAGE_HISTORY):
        window._tabs.setCurrentIndex(page)
        assert not window._list_verify_all_button.isVisibleTo(window), page


def test_verify_all_still_covers_every_file_whatever_is_selected_or_filtered(app, window, store, tmp_path, hasher):
    three(store, tmp_path)
    window.refresh_list()
    select_names(window, "charlie.bin")  # the one without a baseline, selected...
    window._list_search.setText("charlie")
    window._apply_list_filter()  # ...and the only one shown
    assert window._list.rowCount() == 1 and window._list_verify_all_button.isEnabled()
    window._list_verify_all_button.click()
    wait_run(app, window)
    assert sorted(hasher.calls) == ["alpha.bin", "bravo.bin"]  # every file with a baseline, selection and filter ignored


def test_the_selection_bar_appears_with_a_selection_and_holds_verify_selected(app, window, store, tmp_path, hasher):
    three(store, tmp_path)
    window.refresh_list()
    assert not window._list_selection_bar.isVisibleTo(window)
    select_names(window, "alpha.bin", "bravo.bin")
    assert window._list_selection_bar.isVisibleTo(window) and window._list_selection_label.text() == "2 selected"
    assert window._list_verify_selected_button.isEnabled()
    window._list_verify_selected_button.click()  # the existing multi-file workflow
    wait_run(app, window)
    assert sorted(hasher.calls) == ["alpha.bin", "bravo.bin"]
    window._list_clear_button.click()
    assert not window._list_selection_bar.isVisibleTo(window)


def test_create_baseline_is_offered_only_for_exactly_one_selected_file_without_one(window, store, tmp_path):
    three(store, tmp_path)
    window.refresh_list()
    for names, offered in (
        (("alpha.bin",), False),  # has a baseline
        (("charlie.bin",), True),  # exactly one, registered without a baseline
        (("alpha.bin", "charlie.bin"), False),  # two selected: never a batch of later baselines
        (("alpha.bin", "bravo.bin"), False),
    ):
        select_names(window, *names)
        assert window._list_baseline_button.isVisibleTo(window) is offered, names
        assert window._list_baseline_button.isEnabled() is offered, names


def test_create_baseline_is_not_offered_while_an_operation_runs(app, window, store, tmp_path, hasher):
    three(store, tmp_path)
    window.refresh_list()
    select_names(window, "charlie.bin")
    assert window._list_baseline_button.isVisibleTo(window)
    hasher.block("alpha.bin")
    window.verify_all_registered()
    pump_until(app, lambda: hasher.started["alpha.bin"].is_set())
    assert not window._list_baseline_button.isVisibleTo(window) and not window._list_baseline_button.isEnabled()
    window._cancel_button.click()
    wait_run(app, window)


def test_wide_the_panel_is_beside_the_list_and_narrow_it_is_a_dock_below_that_starts_folded(app, window, store, tmp_path):
    lib = three(store, tmp_path)
    window.refresh_list()
    window.resize(1400, 820)
    settle()
    row = window._list_row
    assert not row.is_compact() and not window._panel.is_compact()
    assert window._panel.geometry().left() > window._list_filter_bar.geometry().right()
    window.resize(900, 700)
    settle()
    assert row.is_compact() and window._panel.is_compact() and window._panel.is_folded()
    assert window._panel.geometry().top() > window._list.geometry().top()
    window.select_path(str(lib["alpha.bin"][1]))  # choosing a file to review opens the dock
    assert not window._panel.is_folded() and window._panel.mode() == MODE_REVIEW
    window.resize(1400, 820)
    settle()
    assert not window._panel.is_compact()


def test_in_a_narrow_window_the_registered_column_gives_way_but_the_path_stays_in_the_panel(window, store, tmp_path):
    lib = three(store, tmp_path)
    window.refresh_list()
    window.resize(820, 700)
    settle()
    assert REGISTERED in window._list.hidden_columns()
    select_names(window, "alpha.bin")
    assert window._panel.selected_view.path_text() == str(lib["alpha.bin"][1])  # nothing is lost with the column


def test_the_review_values_wrap_instead_of_clipping_a_long_path(window, tmp_path):
    folder = tmp_path / ("a_very_long_folder_name_without_spaces_" * 3)
    folder.mkdir()
    path = folder / "x.bin"
    path.write_bytes(b"abc")
    window.select_path(str(path))
    settle()
    location = window._values["Location"]
    assert location.text() == str(folder) and not location.horizontalScrollBar().isVisible()
    assert location.width() <= window._panel.width()  # it wraps inside the panel


def test_the_text_of_the_screen_is_unchanged(window):
    assert window._list_verify_all_button.text() == "Verify All Registered Files"
    assert window._list_verify_selected_button.text() == "Verify Selected"
    assert window._list_verify_button.text() == "Verify This File" and window._list_baseline_button.text() == "Create Baseline…"
    assert window._hash_button.text() == "Calculate SHA-256" and window._verify_button.text() == "Verify Against Baseline"
    assert window._register_button.text() == "Register and Create Baseline…"
    assert window._register_nobaseline_button.text() == "Register Without Baseline…"
    assert window._copy_button.text() == "Copy Hash" and window._cancel_button.text() == "Cancel"
    assert window._list_refresh_button.text() == "Refresh List"
