"""The Indigo Studio page structure: cards, the navigation rail, the page header, wrapping rows, and the window that uses them."""

import pytest
from PySide6.QtCore import QRect, Qt
from PySide6.QtWidgets import QApplication, QPushButton, QWidget

from hash_helper.main_window import _PAGES, MainWindow
from hash_helper.storage import Store
from hash_helper.ui import tokens as tk
from hash_helper.ui.theme import ThemeMode
from hash_helper.ui.widgets import Card, CardHeading, FlowLayout, NavRail, PageHeader, SelectionBar
from ui_support import app, manager, system  # noqa: F401


def pixel(widget, x, y):
    return widget.grab().toImage().pixelColor(x, y).name().lower()


# -- Card ------------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("mode", [ThemeMode.LIGHT, ThemeMode.DARK], ids=["light", "dark"])
def test_a_card_is_a_bordered_surface_on_the_page_with_a_faint_shadow_below(app, manager, mode):
    manager.set_mode(mode)
    t = manager.tokens
    card = Card()
    card.resize(200, 100)
    card.show()
    QApplication.processEvents()
    assert pixel(card, 100, 50) == t.surface.lower()  # the body is the card surface
    assert pixel(card, 100, 1) == t.hairline.lower()  # a hairline border at the top edge
    # below the card (in the margin reserved for it) there is a shadow that fades out
    image = card.grab().toImage()
    under = [image.pixelColor(100, y) for y in range(card.height() - 5, card.height())]
    assert under[0] != under[-1] or under[0].alpha() > 0  # something is painted there, and it is not constant


def test_a_cards_content_lines_up_with_its_neighbours(app, manager):
    card = Card(padding=(0, 0, 0, 0))
    inner = QPushButton("x")
    card.body.addWidget(inner)
    card.resize(200, 100)
    card.show()
    QApplication.processEvents()
    assert inner.geometry().left() == 1 and inner.geometry().right() == 198  # one pixel for the border, no shadow margin at the sides


def test_a_card_follows_a_theme_change(app, manager):
    manager.set_mode(ThemeMode.LIGHT)
    card = Card()
    card.resize(120, 80)
    card.show()
    QApplication.processEvents()
    light = pixel(card, 60, 40)
    manager.set_mode(ThemeMode.DARK)
    QApplication.processEvents()
    assert pixel(card, 60, 40) != light and pixel(card, 60, 40) == tk.DARK.surface.lower()


def test_a_card_heading_has_a_title_a_note_and_room_for_actions(app, manager):
    heading = CardHeading("Single file", "Calculate a SHA-256.")
    button = QPushButton("Hide")
    heading.add_action(button)
    assert heading.title.text() == "Single file" and not heading.note.isHidden() and heading.title.property("role") == "card-title"
    assert CardHeading("Only a title").note.isHidden()


# -- FlowLayout ------------------------------------------------------------------------------------------------------------------


def test_a_flow_layout_wraps_instead_of_clipping(app, manager):
    host = QWidget()
    flow = FlowLayout(host, spacing=8)
    buttons = [QPushButton(f"Button number {i}") for i in range(5)]
    for b in buttons:
        flow.addWidget(b)
    width = buttons[0].sizeHint().width() * 2 + 12  # room for two per row
    host.resize(width, flow.heightForWidth(width))
    host.show()
    QApplication.processEvents()
    rows = sorted({b.geometry().top() for b in buttons})
    assert len(rows) == 3  # 2 + 2 + 1
    assert all(b.geometry().right() <= host.width() for b in buttons)  # nothing is cut off at the right
    assert flow.heightForWidth(width * 3) < flow.heightForWidth(width)  # a wider area needs fewer rows
    assert flow.minimumSize().width() >= max(b.minimumSizeHint().width() for b in buttons)


def test_a_flow_layout_skips_hidden_widgets(app, manager):
    host = QWidget()
    flow = FlowLayout(host)
    a, b = QPushButton("A"), QPushButton("B")
    flow.addWidget(a)
    flow.addWidget(b)
    b.hide()
    host.resize(400, 50)
    host.show()
    QApplication.processEvents()
    assert a.geometry().left() == 0 and flow.count() == 2


# -- NavRail ---------------------------------------------------------------------------------------------------------------------


def make_rail():
    rail = NavRail()
    for title, icon, _subtitle in _PAGES:
        rail.add_page(title, icon)
    rail.set_current(0)
    return rail


def test_the_rail_lists_the_pages_marks_the_current_one_and_reports_clicks(app, manager):
    rail = make_rail()
    rail.show()
    assert rail.count() == 3 and rail.width() == tk.RAIL_WIDTH
    assert [rail.button(i).text() for i in range(3)] == [p[0] for p in _PAGES]
    assert rail.button(0).isChecked() and not rail.button(1).isChecked()
    seen = []
    rail.pageSelected.connect(seen.append)
    rail.button(2).click()
    assert seen == [2]
    rail.set_current(2)
    assert rail.button(2).isChecked() and not rail.button(0).isChecked()


def test_the_rail_collapses_to_icons_with_tooltips_and_expands_again(app, manager):
    rail = make_rail()
    rail.show()
    rail.set_compact(True)
    assert rail.width() == tk.RAIL_COMPACT_WIDTH and rail.is_compact()
    assert [rail.button(i).text() for i in range(3)] == ["", "", ""]
    assert [rail.button(i).toolTip() for i in range(3)] == [p[0] for p in _PAGES]  # the name stays reachable
    assert all(not rail.button(i).icon().isNull() for i in range(3)) and rail.button(0).accessibleName() == _PAGES[0][0]
    rail.set_compact(False)
    assert rail.width() == tk.RAIL_WIDTH and rail.button(1).text() == _PAGES[1][0] and rail.button(1).toolTip() == ""


def test_the_current_page_icon_is_drawn_in_the_accent_and_the_others_in_secondary_text(app, manager):
    rail = make_rail()
    rail.set_current(1)

    def ink(button):
        image = button.icon().pixmap(18, 18).toImage()
        counts = {}
        for x in range(image.width()):
            for y in range(image.height()):
                c = image.pixelColor(x, y)
                if c.alpha() > 200:
                    counts[c.name()] = counts.get(c.name(), 0) + 1
        return max(counts, key=counts.get)

    assert ink(rail.button(1)) == tk.LIGHT.accent.lower() and ink(rail.button(0)) == tk.LIGHT.text_secondary.lower()
    manager.set_mode(ThemeMode.DARK)
    assert ink(rail.button(1)) == tk.DARK.accent.lower()


def test_the_rail_foot_reports_the_database_truthfully(app, manager):
    rail = make_rail()
    rail.set_footer("Database ready", "3 registered files")
    assert rail.footer() == ("Database ready", "3 registered files")
    rail.set_footer("Storage unavailable", "Registration is turned off.", ok=False)
    assert rail.footer()[0] == "Storage unavailable"


# -- PageHeader / SelectionBar ---------------------------------------------------------------------------------------------------


def test_the_page_header_shows_breadcrumb_title_and_subtitle_and_holds_actions(app, manager):
    header = PageHeader()
    header.set_page("Library", "Registered files", "Everything registered.")
    button = QPushButton("Select File…")
    header.add_action(button)
    assert (header.crumb(), header.title(), header.subtitle()) == ("Library", "Registered files", "Everything registered.")
    header.set_page("Library", "History", "")
    assert header._subtitle.isHidden()


def test_a_selection_bar_is_an_accent_tinted_strip(app, manager):
    bar = SelectionBar()
    bar.row.addWidget(QPushButton("Select All"))
    bar.resize(300, 44)
    bar.show()
    QApplication.processEvents()
    assert bar.objectName() == "SelectionBar" and pixel(bar, 5, 22) == tk.LIGHT.accent_tint.lower()


# -- the window ------------------------------------------------------------------------------------------------------------------


@pytest.fixture
def window(app, manager, tmp_path):
    store = Store.open(tmp_path / "s.db")
    w = MainWindow(store=store, theme=manager)
    w.show()
    yield w
    w.close()
    store.close()


def test_the_rail_and_the_page_area_stay_in_step_and_the_header_names_the_page(window):
    assert window._tabs.count() == window._rail.count() == 3
    for index, (title, _icon, subtitle) in enumerate(_PAGES):
        window._rail.button(index).click()
        assert window._tabs.currentIndex() == index and window._rail.current() == index
        assert (window._header.crumb(), window._header.title(), window._header.subtitle()) == ("Library", title, subtitle)
    window._tabs.setCurrentIndex(1)  # a programmatic change moves the rail too
    assert window._rail.button(1).isChecked() and window._header.title() == _PAGES[1][0]


def test_the_page_header_carries_the_two_global_entry_actions(window):
    actions = [window._header.actions.itemAt(i).widget() for i in range(window._header.actions.count())]
    assert actions == [window._select_button, window._discover_button]


def test_the_single_file_card_appears_only_when_it_has_something_to_do(window, tmp_path):
    assert window._single_card.isHidden() or not window._single_card.isVisible()  # nothing selected, nothing running
    path = tmp_path / "a.bin"
    path.write_bytes(b"abc")
    window.select_path(str(path))
    assert window._single_card.isVisibleTo(window)
    assert window._hash_button.isEnabled()


def test_the_details_fold_away_but_the_action_buttons_stay(window, tmp_path):
    path = tmp_path / "a.bin"
    path.write_bytes(b"abc")
    window.select_path(str(path))
    window._single_toggle.setChecked(True)
    assert window._single_body.isHidden() and window._single_toggle.text() == "Show details"
    assert window._hash_button.isVisibleTo(window)  # Calculate, Verify, Cancel and Register are still there
    window._single_toggle.setChecked(False)
    assert not window._single_body.isHidden() and window._single_toggle.text() == "Hide details"


def test_choosing_a_file_goes_to_the_page_that_shows_it(window, monkeypatch, tmp_path):
    from PySide6.QtWidgets import QFileDialog

    path = tmp_path / "b.bin"
    path.write_bytes(b"abc")
    window._tabs.setCurrentIndex(2)
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(path), ""))
    window.choose_file()
    assert window._tabs.currentIndex() == 0 and window._selected_path is not None


def test_the_status_and_progress_strip_is_on_every_page_not_inside_a_page(window):
    for index in range(3):
        window._tabs.setCurrentIndex(index)
        assert window._status.isVisibleTo(window)
    assert window._single_card.isAncestorOf(window._status) is False


def test_the_navigation_collapses_in_a_narrow_window_and_returns_when_wide(window):
    window.resize(1100, 800)
    QApplication.processEvents()
    assert not window._rail.is_compact()
    window.resize(tk.RAIL_COLLAPSE_BELOW - 100, 700)
    QApplication.processEvents()
    assert window._rail.is_compact() and window._rail.width() == tk.RAIL_COMPACT_WIDTH
    window.resize(1100, 800)
    QApplication.processEvents()
    assert not window._rail.is_compact()


def test_the_rail_foot_counts_the_registered_files(window):
    title, detail = window._rail.footer()
    assert title == "Database ready" and detail == "0 registered files"


def test_without_storage_the_rail_foot_says_so(app, manager):
    w = MainWindow(store=None, storage_problem="locked", theme=manager)
    try:
        assert w._rail.footer()[0] == "Storage unavailable"
    finally:
        w.close()


def test_the_status_and_hint_text_is_unchanged(window):
    assert "Select a file to review it." in window._status.text()
    assert any("Files are only ever read, never modified." in label.text() for label in window.findChildren(type(window._status)))
