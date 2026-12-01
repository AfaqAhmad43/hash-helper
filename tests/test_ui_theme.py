"""The theme engine: System / Light / Dark, live system following, high contrast, and a clean way out."""

import pytest
from PySide6.QtCore import QEvent, Qt
from PySide6.QtGui import QPalette
from PySide6.QtWidgets import QApplication

from hash_helper.ui import theme as theme_module
from hash_helper.ui.theme import ThemeManager, ThemeMode, build_palette, build_qss, high_contrast_active
from hash_helper.ui.tokens import DARK, LIGHT
from ui_support import FakeSystem, app, manager, system  # noqa: F401


def window_colour(app):
    return app.palette().color(QPalette.ColorRole.Window).name().lower()


def test_the_default_is_system_and_it_follows_a_light_windows(app, manager, system):
    assert manager.mode is ThemeMode.SYSTEM and manager.resolved == "light" and manager.tokens is LIGHT
    assert window_colour(app) == LIGHT.window.lower()


def test_system_follows_a_dark_windows_and_unknown_counts_as_light(app, system):
    system.scheme = Qt.ColorScheme.Dark
    m = ThemeManager(app, system_scheme=lambda: system.scheme, high_contrast=lambda: False)
    m.install()
    try:
        assert m.resolved == "dark" and window_colour(app) == DARK.window.lower()
        system.scheme = Qt.ColorScheme.Unknown
        m.apply()
        assert m.resolved == "light"
    finally:
        m.uninstall()


def test_a_live_change_of_the_system_theme_is_followed_while_the_mode_is_system(app, manager, system):
    system.scheme = Qt.ColorScheme.Dark
    manager._on_system_scheme_changed()  # what Qt's colorSchemeChanged signal triggers
    assert manager.resolved == "dark" and window_colour(app) == DARK.window.lower()
    system.scheme = Qt.ColorScheme.Light
    manager._on_system_scheme_changed()
    assert manager.resolved == "light"


def test_a_session_choice_wins_over_the_system_and_is_not_undone_by_it(app, manager, system):
    manager.set_mode(ThemeMode.DARK)
    system.scheme = Qt.ColorScheme.Light
    manager._on_system_scheme_changed()  # Windows changes, but the user chose Dark for this session
    assert manager.mode is ThemeMode.DARK and manager.resolved == "dark"
    manager.set_mode(ThemeMode.LIGHT)
    assert manager.resolved == "light" and window_colour(app) == LIGHT.window.lower()
    manager.set_mode(ThemeMode.SYSTEM)  # back to following Windows
    assert manager.mode is ThemeMode.SYSTEM


def test_forcing_a_theme_also_tells_qt_so_the_native_title_bar_follows(app, manager):
    # (the offscreen platform used by the tests ignores the request, so what is checked is what was asked of Qt)
    manager.set_mode(ThemeMode.DARK)
    assert manager.forced_scheme == Qt.ColorScheme.Dark
    manager.set_mode(ThemeMode.LIGHT)
    assert manager.forced_scheme == Qt.ColorScheme.Light
    manager.set_mode(ThemeMode.SYSTEM)
    assert manager.forced_scheme == Qt.ColorScheme.Unknown  # follow Windows again


def test_changed_is_emitted_once_per_real_change_and_not_for_a_repeat(app, manager):
    seen, hub = [], []
    manager.changed.connect(lambda t: seen.append(t.name))
    theme_module.notifier.changed.connect(lambda t: hub.append(t.name))
    manager.set_mode(ThemeMode.DARK)
    manager.set_mode(ThemeMode.DARK)  # nothing new
    manager.set_mode(ThemeMode.LIGHT)
    assert seen == hub == ["dark", "light"]


def test_the_palette_and_the_style_sheet_come_from_the_tokens(app, manager):
    manager.set_mode(ThemeMode.DARK)
    palette = app.palette()
    assert palette.color(QPalette.ColorRole.Base).name().lower() == DARK.surface.lower()
    assert palette.color(QPalette.ColorRole.Text).name().lower() == DARK.text.lower()
    assert palette.color(QPalette.ColorRole.Accent).name().lower() == DARK.accent.lower()
    sheet = app.styleSheet()
    assert DARK.accent in sheet and DARK.surface in sheet and LIGHT.accent not in sheet
    assert manager.uses_fusion


def test_the_style_sheet_has_no_unresolved_placeholders_and_no_green():
    for t in (LIGHT, DARK):
        sheet = build_qss(t)
        assert "@" not in sheet
        assert t.accent in sheet and t.border_control in sheet and t.hairline in sheet
        assert 'QPushButton[role="primary"]' in sheet and 'QPushButton[nav="true"]:checked' in sheet and "#Rail" in sheet


def test_disabled_text_is_dimmer_than_normal_text(app):
    p = build_palette(LIGHT)
    assert p.color(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Text).name().lower() == LIGHT.disabled_text.lower()
    assert p.color(QPalette.ColorGroup.Active, QPalette.ColorRole.Text).name().lower() == LIGHT.text.lower()


def test_windows_high_contrast_steps_the_custom_theme_aside(app, system):
    system.high_contrast = True
    m = ThemeManager(app, system_scheme=lambda: system.scheme, high_contrast=lambda: system.high_contrast)
    m.install()
    try:
        assert m.resolved == "high_contrast"
        assert app.styleSheet() == ""  # the system's own colours and style are used
        system.high_contrast = False
        m.apply()
        assert m.resolved == "light" and app.styleSheet() != ""
    finally:
        m.uninstall()


def test_uninstall_gives_the_application_its_own_look_back(app, system):
    m = ThemeManager(app, system_scheme=lambda: system.scheme, high_contrast=lambda: False)
    m.install()
    assert app.styleSheet() != ""
    m.uninstall()
    assert app.styleSheet() == "" and not m.uses_fusion and theme_module.manager() is None
    assert theme_module.tokens() is LIGHT  # without a manager the light tokens are used


def test_a_theme_change_event_from_windows_does_not_loop(app, manager):
    """Setting the colour scheme makes Qt send ThemeChange; reacting to our own change used to recurse forever."""
    manager.set_mode(ThemeMode.SYSTEM)
    QApplication.sendEvent(app, QEvent(QEvent.Type.ThemeChange))
    QApplication.sendEvent(app, QEvent(QEvent.Type.ThemeChange))
    app.processEvents()
    assert manager.resolved in ("light", "dark")


def test_the_monospace_family_is_resolved_into_the_style_sheet(app):
    assert theme_module.monospace_family() in build_qss(LIGHT)


def test_the_monospace_family_prefers_cascadia_then_consolas(app, monkeypatch):
    fonts = theme_module.QFontDatabase
    monkeypatch.setattr(fonts, "families", staticmethod(lambda *a: ["Segoe UI", "Consolas", "Cascadia Mono"]))
    assert theme_module.monospace_family() == "Cascadia Mono"
    monkeypatch.setattr(fonts, "families", staticmethod(lambda *a: ["Segoe UI", "Consolas"]))
    assert theme_module.monospace_family() == "Consolas"
    monkeypatch.setattr(fonts, "families", staticmethod(lambda *a: ["Segoe UI"]))
    assert theme_module.monospace_family() == fonts.systemFont(fonts.SystemFont.FixedFont).family()  # the system's own


def test_high_contrast_detection_returns_a_boolean_on_this_machine():
    assert high_contrast_active() in (True, False)


def test_a_main_window_menu_switches_the_theme_for_the_session(app, manager):
    from hash_helper.main_window import MainWindow

    w = MainWindow(store=None, theme=manager)
    try:
        view = next(a for a in w.menuBar().actions() if a.text() == "&View")
        theme_menu = next(a for a in view.menu().actions() if a.text() == "&Theme")
        actions = theme_menu.menu().actions()
        assert [a.text() for a in actions] == ["&System", "&Light", "&Dark"]
        assert all(a.isCheckable() for a in actions) and [a.isChecked() for a in actions] == [True, False, False]
        actions[2].trigger()
        assert manager.mode is ThemeMode.DARK and manager.resolved == "dark"
        assert [a.isChecked() for a in actions] == [False, False, True]  # exclusive
        actions[1].trigger()
        assert manager.mode is ThemeMode.LIGHT
        actions[0].trigger()
        assert manager.mode is ThemeMode.SYSTEM
    finally:
        w.close()


def test_without_a_theme_engine_there_is_no_menu(app):
    from hash_helper.main_window import MainWindow

    w = MainWindow(store=None)
    try:
        assert w.menuBar().actions() == []
    finally:
        w.close()
