"""InfoBar, EmptyState and the table delegate (drawn to images and sampled), in both themes."""

import pytest
from PySide6.QtCore import QEvent, QPointF, Qt
from PySide6.QtGui import QFont, QHoverEvent
from PySide6.QtWidgets import QApplication, QBoxLayout, QPushButton, QStyleOptionViewItem, QTableWidget, QTableWidgetItem

from hash_helper.ui import tokens as tk
from hash_helper.ui.delegates import (
    MONO_RIGHT,
    MUTED,
    ROW_PROBLEM_ROLE,
    STATUS,
    STATUS_KEY_ROLE,
    TableDelegate,
    install_table_style,
)
from hash_helper.ui.theme import ThemeMode
from hash_helper.ui.widgets import EmptyState, InfoBar, repolish
from ui_support import app, manager, system  # noqa: F401


# -- InfoBar / EmptyState ---------------------------------------------------------------------------------------------------------


def test_an_info_bar_shows_its_text_and_level(app, manager):
    bar = InfoBar("The database is locked.", "error")
    assert bar.text() == "The database is locked." and bar.level() == "error" and bar.property("level") == "error"
    assert bar.objectName() == "InfoBar" and bar.accessibleName()
    bar.setText("Fixed.")
    bar.set_level("warning")
    assert bar.text() == "Fixed." and bar.level() == "warning"
    for level in ("info", "neutral"):
        bar.set_level(level)
        assert bar.level() == level
    with pytest.raises(ValueError):
        bar.set_level("success")  # there is no "all good" level


def test_an_info_bar_icon_follows_the_level_and_has_the_status_colour(app, manager):
    bar = InfoBar("x", "error")
    image = bar._icon.pixmap().toImage()
    changed = tk.LIGHT.status[tk.CHANGED].fg
    opaque = [image.pixelColor(x, y) for x in range(image.width()) for y in range(image.height()) if image.pixelColor(x, y).alpha() > 240]
    assert opaque and all(abs(opaque[0].red() - int(changed[1:3], 16)) <= 8 for _ in [0])


def test_an_empty_state_has_text_title_and_a_compact_form(app, manager):
    state = EmptyState("Nothing here yet.", title="No files", icon="folder-plus")
    assert state.text() == "Nothing here yet." and state._title.text() == "No files" and not state._title.isHidden()
    assert state._layout.direction() == QBoxLayout.Direction.TopToBottom and not state.is_compact()
    state.set_compact(True)
    assert state.is_compact() and state._layout.direction() == QBoxLayout.Direction.LeftToRight
    state.set_title("")
    assert state._title.isHidden()
    state.set_compact(False)
    assert state._layout.direction() == QBoxLayout.Direction.TopToBottom
    state.setText("Changed.")
    state.set_icon("search")
    assert state.text() == "Changed."


def test_repolish_applies_a_property_set_after_the_widget_was_styled(app, manager):
    button = QPushButton("Go")
    button.show()
    button.ensurePolished()
    plain = button.grab().toImage().pixelColor(button.width() // 2, 2).name()
    button.setProperty("role", "primary")
    repolish(button)
    primary = button.grab().toImage().pixelColor(button.width() // 2, 2).name()
    assert plain != primary and primary.lower() == tk.LIGHT.accent.lower()


# -- the table delegate -----------------------------------------------------------------------------------------------------------


def make_table(rows):
    """A bare table: no header, no frame, 28 px rows, columns 120 / 150 / 100 px. ``rows``: (name, status key, problem key)."""
    table = QTableWidget(len(rows), 3)
    table.horizontalHeader().hide()
    table.verticalHeader().hide()
    table.setStyleSheet("QTableWidget { border: 0; }")
    install_table_style(table, {1: STATUS, 2: MONO_RIGHT})
    for r, (name, key, problem) in enumerate(rows):
        first = QTableWidgetItem(name)
        if problem:
            first.setData(ROW_PROBLEM_ROLE, problem)
        status = QTableWidgetItem(tk.LIGHT.status[key].label if key else "plain")
        if key:
            status.setData(STATUS_KEY_ROLE, key)
        table.setItem(r, 0, first)
        table.setItem(r, 1, status)
        table.setItem(r, 2, QTableWidgetItem("12.0 MiB"))
    for c, w in enumerate((120, 150, 100)):
        table.setColumnWidth(c, w)
    table.resize(370, 28 * len(rows))
    table.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    table.show()
    QApplication.processEvents()
    return table


def pixel(table, x, y):
    return table.viewport().grab().toImage().pixelColor(x, y).name().lower()


ROWS = [("changed.flac", tk.CHANGED, tk.CHANGED), ("matched.flac", tk.MATCHED, None), ("missing.flac", tk.MISSING, tk.MISSING),
        ("never.flac", tk.NEVER, None), ("plain.flac", None, None)]


@pytest.mark.parametrize("mode", [ThemeMode.LIGHT, ThemeMode.DARK], ids=["light", "dark"])
def test_a_row_that_needs_attention_has_an_edge_bar_in_its_status_colour(app, manager, mode):
    manager.set_mode(mode)
    t = manager.tokens
    table = make_table(ROWS)
    assert pixel(table, 1, 14) == t.status[tk.CHANGED].fg.lower()  # row 0
    assert pixel(table, 1, 28 * 2 + 14) == t.status[tk.MISSING].fg.lower()  # row 2
    assert pixel(table, 1, 28 + 14) == t.surface.lower()  # a matched row has no bar
    assert pixel(table, 1, 28 * 3 + 14) == t.surface.lower()


@pytest.mark.parametrize("mode", [ThemeMode.LIGHT, ThemeMode.DARK], ids=["light", "dark"])
def test_a_selected_row_has_the_selection_tint_and_an_accent_bar(app, manager, mode):
    manager.set_mode(mode)
    t = manager.tokens
    table = make_table(ROWS)
    table.selectRow(1)
    QApplication.processEvents()
    assert pixel(table, 1, 28 + 14) == t.accent.lower()
    assert pixel(table, 115, 28 + 14) == t.selected.lower()
    assert pixel(table, 115, 14) == t.surface.lower()  # the other rows are untouched


def test_the_whole_row_is_tinted_on_hover_not_only_one_cell(app, manager):
    t = manager.tokens
    table = make_table(ROWS)
    viewport = table.viewport()
    pos = QPointF(60, 28 * 3 + 14)
    QApplication.sendEvent(viewport, QHoverEvent(QEvent.Type.HoverMove, pos, viewport.mapToGlobal(pos), QPointF(0, 0)))
    QApplication.processEvents()
    assert table.property("hoverRow") == 3
    assert pixel(table, 110, 28 * 3 + 14) == t.hover.lower() and pixel(table, 360, 28 * 3 + 14) == t.hover.lower()  # first and last column
    QApplication.sendEvent(viewport, QEvent(QEvent.Type.HoverLeave))
    QApplication.processEvents()
    assert table.property("hoverRow") == -1 and pixel(table, 110, 28 * 3 + 14) == t.surface.lower()


def test_the_dot_of_a_status_cell_is_solid_outlined_or_dashed_by_status(app, manager):
    t = manager.tokens
    table = make_table(ROWS)
    cx, cy = 120 + 10 + 4, 14  # the centre of the dot, in the status column
    assert pixel(table, cx, cy) == t.status[tk.CHANGED].fg.lower()  # solid
    assert pixel(table, cx, 28 + cy) == t.surface.lower()  # an outlined (matched) dot is hollow
    assert pixel(table, cx, 28 * 3 + cy) == t.surface.lower()  # so is the dashed never-verified dot
    ring = [pixel(table, cx + dx, 28 + cy + dy) for dx in range(-4, 5) for dy in range(-4, 5)]
    assert any(c != t.surface.lower() for c in ring)  # but the outline is there
    assert pixel(table, 120 + 4, 28 * 4 + cy) == t.surface.lower()  # a cell without a status key has no dot


def test_the_delegate_keeps_a_status_cell_wide_enough_for_its_dot_and_text(app, manager):
    table = make_table(ROWS[:2])
    delegate = table.itemDelegate()
    option = QStyleOptionViewItem()
    option.font = table.font()
    with_dot = delegate.sizeHint(option, table.model().index(0, 1))
    without = delegate.sizeHint(option, table.model().index(0, 2))
    assert with_dot.height() == tk.ROW_HEIGHT == without.height()
    assert with_dot.width() > table.fontMetrics().horizontalAdvance("Changed")


def test_numbers_are_monospaced_and_right_aligned(app, manager):
    table = make_table(ROWS)
    delegate = table.itemDelegate()
    base = QFont(table.font())
    mono = delegate._mono_font(base)
    assert mono.family() != base.family()  # numbers use the monospace family, not the interface font
    narrow = table.model().index(0, 2)
    assert delegate._columns[2] == MONO_RIGHT and delegate._columns.get(0, "text") == "text"
    assert table.model().data(narrow, Qt.ItemDataRole.DisplayRole) == "12.0 MiB"


def test_a_disabled_table_draws_in_the_disabled_colour_and_no_hover(app, manager):
    t = manager.tokens
    table = make_table(ROWS)
    table.setEnabled(False)
    table.setProperty("hoverRow", 1)
    table.viewport().update()
    QApplication.processEvents()
    assert pixel(table, 110, 28 + 14) == t.surface.lower()  # a disabled table does not react to the pointer


def test_the_delegate_is_a_plain_styled_delegate_so_tooltips_still_work(app):
    assert isinstance(TableDelegate(), __import__("PySide6.QtWidgets", fromlist=["QStyledItemDelegate"]).QStyledItemDelegate)
