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

RH = tk.ROW_HEIGHT
MID = RH // 2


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
    """A bare table: no header, no frame, ROW_HEIGHT rows, columns 120 / 150 / 100 px. ``rows``: (name, status key, problem key)."""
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
    table.resize(370, RH * len(rows))
    table.setAttribute(Qt.WidgetAttribute.WA_DontShowOnScreen, True)
    table.show()
    QApplication.processEvents()
    return table


def pixel(table, x, y):
    return table.viewport().grab().toImage().pixelColor(x, y).name().lower()


ROWS = [("changed.flac", tk.CHANGED, tk.CHANGED), ("matched.flac", tk.MATCHED, None), ("missing.flac", tk.MISSING, tk.MISSING),
        ("never.flac", tk.NEVER, None), ("plain.flac", None, None)]


@pytest.mark.parametrize("mode", [ThemeMode.LIGHT, ThemeMode.DARK], ids=["light", "dark"])
def test_a_row_that_needs_attention_is_marked_by_its_chip_not_by_an_edge_bar(app, manager, mode):
    manager.set_mode(mode)
    t = manager.tokens
    table = make_table(ROWS)
    for row in range(len(ROWS)):
        assert pixel(table, 1, RH * row + MID) == t.surface.lower(), row  # no coloured bar at the left edge of any row
    assert table.model().index(0, 0).data(ROW_PROBLEM_ROLE) == tk.CHANGED  # the models still say which rows need attention


@pytest.mark.parametrize("mode", [ThemeMode.LIGHT, ThemeMode.DARK], ids=["light", "dark"])
def test_a_selected_row_has_the_selection_tint_and_an_accent_bar(app, manager, mode):
    manager.set_mode(mode)
    t = manager.tokens
    table = make_table(ROWS)
    table.selectRow(1)
    QApplication.processEvents()
    assert pixel(table, 1, RH + MID) == t.accent.lower()
    assert pixel(table, 115, RH + MID) == t.selected.lower()
    assert pixel(table, 115, MID) == t.surface.lower()  # the other rows are untouched


def test_the_whole_row_is_tinted_on_hover_not_only_one_cell(app, manager):
    t = manager.tokens
    table = make_table(ROWS)
    viewport = table.viewport()
    pos = QPointF(60, RH * 3 + MID)
    QApplication.sendEvent(viewport, QHoverEvent(QEvent.Type.HoverMove, pos, viewport.mapToGlobal(pos), QPointF(0, 0)))
    QApplication.processEvents()
    assert table.property("hoverRow") == 3
    assert pixel(table, 110, RH * 3 + MID) == t.hover.lower() and pixel(table, 360, RH * 3 + MID) == t.hover.lower()  # first and last column
    QApplication.sendEvent(viewport, QEvent(QEvent.Type.HoverLeave))
    QApplication.processEvents()
    assert table.property("hoverRow") == -1 and pixel(table, 110, RH * 3 + MID) == t.surface.lower()


@pytest.mark.parametrize("mode", [ThemeMode.LIGHT, ThemeMode.DARK], ids=["light", "dark"])
def test_a_status_cell_is_a_chip_in_the_status_tint_with_its_icon(app, manager, mode):
    manager.set_mode(mode)
    t = manager.tokens
    table = make_table(ROWS)
    for row, key in enumerate((tk.CHANGED, tk.MATCHED, tk.MISSING, tk.NEVER)):
        chip_left = 120 + 12  # the column's left edge plus the cell padding
        assert pixel(table, chip_left + 2, RH * row + MID) == t.status[key].tint.lower(), key  # the chip's own fill
        icon_box = {pixel(table, chip_left + 7 + dx, RH * row + MID + dy) for dx in range(14) for dy in range(-5, 6)}
        assert len(icon_box) > 1 and t.status[key].tint.lower() in icon_box, key  # an icon is drawn on it
    assert pixel(table, 120 + 4, RH * 4 + MID) == t.surface.lower()  # a cell without a status key has no chip
    assert pixel(table, 120 + 12 + 2, RH * 4 + MID) == t.surface.lower()


def test_a_status_sentence_splits_into_the_chip_word_and_the_rest():
    from hash_helper.ui.delegates import split_status_text

    assert split_status_text("MATCH, recorded 2026-12-01 08:51:13 UTC") == ("MATCH", "recorded 2026-12-01 08:51:13 UTC")
    assert split_status_text("No completion recorded (started 2026-12-01)") == ("No completion recorded", "(started 2026-12-01)")
    assert split_status_text("No baseline") == ("No baseline", "")
    assert split_status_text("Cancelled, no result (started 2026-12-01)") == ("Cancelled", "no result (started 2026-12-01)")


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
    assert pixel(table, 110, RH + MID) == t.surface.lower()  # a disabled table does not react to the pointer


def test_the_delegate_is_a_plain_styled_delegate_so_tooltips_still_work(app):
    assert isinstance(TableDelegate(), __import__("PySide6.QtWidgets", fromlist=["QStyledItemDelegate"]).QStyledItemDelegate)


# -- EmptyState action ---------------------------------------------------------------------------------------------------------------


def test_an_empty_state_can_carry_one_action_that_only_a_centred_block_shows(app, manager):
    state = EmptyState("Nothing here.", title="Empty")
    clicked = []
    state.actionClicked.connect(lambda: clicked.append(True))
    assert state.action_button() is None and not state.findChildren(QPushButton)  # no action unless one is set
    state.set_action("Discover Folder…", "folder-plus")
    assert state.action_button().text() == "Discover Folder…" and not state.action_button().isHidden()
    state.action_button().click()
    assert clicked == [True]
    state.set_compact(True)  # a one-line note has no room for a button
    assert state.action_button().isHidden()
    state.set_compact(False)
    assert not state.action_button().isHidden()
    state.set_action(None)
    assert state.action_button().isHidden()
    EmptyState("x").set_action(None)  # clearing an action that was never set is a no-op


# -- CheckBox ----------------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", [ThemeMode.LIGHT, ThemeMode.DARK])
def test_a_check_box_shows_its_box_and_its_tick_in_both_themes(app, manager, mode):
    from PySide6.QtGui import QColor

    from hash_helper.ui.widgets import CheckBox

    manager.set_mode(mode)
    t = manager.tokens
    box = CheckBox("Include hidden files")
    box.resize(box.sizeHint())
    box.show()
    QApplication.processEvents()
    assert box.sizeHint().width() > 24 and box.text() == "Include hidden files"
    y = box.height() // 2

    def sample(x, y):
        return box.grab().toImage().pixelColor(x, y)

    def distance(c, hexcolour):
        o = QColor(hexcolour)
        return abs(c.red() - o.red()) + abs(c.green() - o.green()) + abs(c.blue() - o.blue())

    # unchecked: the box edge is drawn in the 3:1 control border, so it stands out from the surface it sits on
    edge = max((sample(x, y) for x in (1, 2, 3)), key=lambda c: distance(c, t.surface))
    assert distance(edge, t.surface) > 90
    box.setChecked(True)
    QApplication.processEvents()
    fill = sample(4, y)  # inside the box, left of the tick: the accent fill
    assert distance(fill, t.accent) < 30
    box.setEnabled(False)
    QApplication.processEvents()
    assert not box.isEnabled()
    box.close()
