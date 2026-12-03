"""The Settings page (U8): three everyday preferences kept in settings.json beside the database.

Temporary directories and synthetic data only. Nothing here reads or writes the real user-data folder."""

import json
import os
from pathlib import Path

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from history_support import HISTORY_TABLES, full_dump
from test_history_view import build_every_kind
from ui_support import app, manager, system  # noqa: F401
from hash_helper import settings as S
from hash_helper.dbthread import ExecutorHooks, InlineDatabase
from hash_helper.main_window import (
    PAGE_DASHBOARD,
    PAGE_DISCOVERY,
    PAGE_FILES,
    PAGE_ACTIVITY,
    PAGE_BACKUP,
    PAGE_HISTORY,
    PAGE_SETTINGS,
    MainWindow,
)
from hash_helper.settings import Settings, SettingsStore, settings_path_for
from hash_helper.settings_view import SettingsView
from hash_helper.storage import Store
from hash_helper.ui.theme import ThemeMode


@pytest.fixture
def settings_file(tmp_path):
    return tmp_path / "data" / "settings.json"


def make_store(path, **kwargs):
    store = SettingsStore(path, **kwargs)
    store.load()
    return store


# -- the file: defaults, round trip, damage, versions --------------------------------------------------------------------------------


def test_the_defaults_for_all_three_settings():
    assert Settings() == Settings(include_hidden=False, start_page="dashboard", theme="system")


def test_a_missing_file_gives_the_defaults_and_is_not_a_problem(settings_file):
    store = make_store(settings_file)
    assert store.settings == Settings() and store.load_problem is None and not settings_file.exists()


def test_the_file_lives_beside_the_database(tmp_path):
    database = tmp_path / "somewhere" / "hash-helper.db"
    assert settings_path_for(database) == database.parent / "settings.json"
    store = SettingsStore.for_database(database)
    assert store.path == database.parent / "settings.json" and store.database_path == database


def test_a_change_is_written_and_read_back(settings_file):
    store = make_store(settings_file)
    assert store.update(include_hidden=True, start_page="files", theme="dark") is True
    assert store.save_problem is None
    again = make_store(settings_file)
    assert again.settings == Settings(include_hidden=True, start_page="files", theme="dark") and again.load_problem is None
    document = json.loads(settings_file.read_text(encoding="utf-8"))
    assert document == {
        "version": S.FORMAT_VERSION, "include_hidden": True, "start_page": "files", "theme": "dark",
        "auto_backup_enabled": False, "auto_backup_interval_days": 7, "retention_keep_count": 10, "retention_keep_days": 90}
    assert not settings_file.with_name("settings.json.tmp").exists()


@pytest.mark.parametrize("content", [b"", b"{not json", b"[1, 2]", b'"text"', b"\xff\xfe\x00", b"{}", b'{"version": "1"}', b'{"version": true}'])
def test_a_damaged_or_unversioned_file_gives_the_defaults_and_a_notice(settings_file, content):
    settings_file.parent.mkdir(parents=True)
    settings_file.write_bytes(content)
    store = make_store(settings_file)
    assert store.settings == Settings() and store.load_problem
    assert settings_file.read_bytes() == content  # reading never changes the file


def test_an_unreadable_file_gives_the_defaults_and_a_notice(settings_file, monkeypatch):
    settings_file.parent.mkdir(parents=True)
    settings_file.write_text("{}", encoding="utf-8")
    real = type(settings_file).read_bytes

    def refuse(self):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(type(settings_file), "read_bytes", refuse)
    store = make_store(settings_file)
    monkeypatch.setattr(type(settings_file), "read_bytes", real)
    assert store.settings == Settings() and "could not be read" in store.load_problem


def test_unknown_keys_and_values_of_the_wrong_type_are_ignored_one_by_one(settings_file):
    settings_file.parent.mkdir(parents=True)
    document = {"version": 1, "include_hidden": "yes", "start_page": "settings", "theme": "dark", "colour": "pink", "extra": [1]}
    settings_file.write_text(json.dumps(document), encoding="utf-8")
    store = make_store(settings_file)
    # the valid theme is kept; the bad boolean and the (not allowed) Settings start page fall back to their defaults
    assert store.settings == Settings(include_hidden=False, start_page="dashboard", theme="dark") and store.load_problem is None


@pytest.mark.parametrize("start", ["settings", "history", "", 3, None, ["files"]])
def test_settings_can_never_be_the_start_page(settings_file, start):
    settings_file.parent.mkdir(parents=True)
    settings_file.write_text(json.dumps({"version": 1, "start_page": start}), encoding="utf-8")
    assert make_store(settings_file).settings.start_page == "dashboard"
    assert "settings" not in S.START_PAGES


def test_a_file_from_a_newer_version_is_read_for_what_is_known_and_reported(settings_file):
    settings_file.parent.mkdir(parents=True)
    settings_file.write_text(json.dumps({"version": S.FORMAT_VERSION + 1, "theme": "light", "future": True}), encoding="utf-8")
    store = make_store(settings_file)
    assert store.settings.theme == "light" and "newer version" in store.load_problem


def test_a_successful_save_replaces_a_damaged_file_and_clears_the_notice(settings_file):
    settings_file.parent.mkdir(parents=True)
    settings_file.write_bytes(b"{broken")
    store = make_store(settings_file)
    assert store.load_problem
    assert store.update(theme="light") and store.load_problem is None
    assert make_store(settings_file).settings.theme == "light"


def test_a_failed_write_leaves_the_previous_valid_file_intact_and_says_so(settings_file, monkeypatch):
    store = make_store(settings_file)
    store.update(theme="dark")
    before = settings_file.read_bytes()

    def refuse(src, dst):
        raise PermissionError(13, "Access is denied")

    monkeypatch.setattr(os, "replace", refuse)
    assert store.update(theme="light") is False
    assert settings_file.read_bytes() == before  # the old file is untouched
    assert not settings_file.with_name("settings.json.tmp").exists()  # and no temporary file is left behind
    assert "could not be saved" in store.save_problem and "will not be remembered" in store.save_problem
    assert store.settings.theme == "light"  # still in effect for this session


def test_a_failed_write_to_the_temporary_file_is_reported_too(settings_file, monkeypatch):
    store = make_store(settings_file)
    real_open = open

    def refuse(path, *args, **kwargs):
        if str(path).endswith(".tmp"):
            raise OSError(28, "No space left on device")
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", refuse)
    assert store.update(include_hidden=True) is False and "could not be saved" in store.save_problem
    assert not settings_file.exists()


def test_a_store_without_a_file_never_writes_and_says_changes_last_only_for_the_session(tmp_path):
    store = SettingsStore()
    assert not store.persistent and store.update(theme="dark") is False
    assert "only until Hash-Helper closes" in store.save_problem and store.settings.theme == "dark"
    assert list(tmp_path.iterdir()) == []


def test_the_default_location_is_the_data_folder_of_the_database(tmp_path, monkeypatch):
    from hash_helper.storage import default_database_path

    monkeypatch.setenv("HASH_HELPER_DATA_DIR", str(tmp_path / "portable"))
    assert settings_path_for(default_database_path()) == tmp_path / "portable" / "settings.json"


# -- the page ---------------------------------------------------------------------------------------------------------------------------


def test_the_page_shows_the_settings_and_changes_apply_and_save_immediately(app, settings_file):
    store = make_store(settings_file)
    view = SettingsView(store)
    seen = []
    view.changed.connect(seen.append)
    assert not view.hidden_checkbox.isChecked() and view.start_combo.currentData() == "dashboard" and view.theme_combo.currentData() == "system"
    view.hidden_checkbox.setChecked(True)
    view.start_combo.setCurrentIndex(view.start_combo.findData("files"))
    view.theme_combo.setCurrentIndex(view.theme_combo.findData("dark"))
    assert [s.include_hidden for s in seen] == [True, True, True] and seen[-1] == Settings(True, "files", "dark")
    assert make_store(settings_file).settings == Settings(True, "files", "dark")  # already on disk: no Save button
    assert view._saved_label.text() == "Saved." and not view._save_notice.isVisibleTo(view)


def test_the_start_choices_never_include_settings(app, settings_file):
    view = SettingsView(make_store(settings_file))
    assert [view.start_combo.itemData(i) for i in range(view.start_combo.count())] == ["dashboard", "files"]


def test_the_page_reports_a_damaged_file_and_a_failed_save(app, settings_file, monkeypatch):
    settings_file.parent.mkdir(parents=True)
    settings_file.write_bytes(b"nonsense")
    view = SettingsView(make_store(settings_file))
    view.show()
    assert view._load_notice.isVisibleTo(view) and "defaults are in use" in view._load_notice.text()
    monkeypatch.setattr(os, "replace", lambda a, b: (_ for _ in ()).throw(PermissionError(13, "Access is denied")))
    view.theme_combo.setCurrentIndex(view.theme_combo.findData("light"))
    assert view._save_notice.isVisibleTo(view) and "will not be remembered" in view._save_notice.text()
    assert view._saved_label.text() == ""  # never claims "Saved." for a change that was not saved
    view.close()


def test_the_storage_section_shows_the_two_locations_and_nothing_to_click(app, tmp_path, settings_file):
    database = tmp_path / "data" / "hash-helper.db"
    view = SettingsView(make_store(settings_file, database_path=database))
    assert view.database_text.text() == str(database) and view.settings_text.text() == str(settings_file)
    assert view.database_text.isReadOnly() and view.settings_text.isReadOnly()
    from PySide6.QtWidgets import QPushButton

    assert view.findChildren(QPushButton) == []  # no reset, no database management


# -- the window ---------------------------------------------------------------------------------------------------------------------------


def test_navigation_order_and_page_constants(app):
    assert (PAGE_DASHBOARD, PAGE_FILES, PAGE_DISCOVERY, PAGE_HISTORY, PAGE_ACTIVITY, PAGE_BACKUP, PAGE_SETTINGS) == (0, 1, 2, 3, 4, 5, 6)
    window = MainWindow()
    try:
        assert [window._tabs.tabText(i) for i in range(7)] == [
            "Dashboard", "Registered files", "Folder discovery", "Verification history", "Activity", "Backup", "Settings"]
        assert window._tabs.widget(PAGE_SETTINGS) is window._settings_view
        assert window._rail.button(PAGE_SETTINGS).text() == "Settings"
    finally:
        window.close()


def test_the_default_is_to_open_on_the_dashboard(app):
    window = MainWindow()
    try:
        assert window._tabs.currentIndex() == PAGE_DASHBOARD and window._rail.current() == PAGE_DASHBOARD
    finally:
        window.close()


@pytest.mark.parametrize("start, page", [("dashboard", PAGE_DASHBOARD), ("files", PAGE_FILES)])
def test_the_start_page_preference_is_respected_at_the_next_start(app, settings_file, start, page):
    first = make_store(settings_file)
    first.update(start_page=start)
    window = MainWindow(settings_store=make_store(settings_file))  # a new start reads the file once
    try:
        assert window._tabs.currentIndex() == page and window._rail.current() == page
    finally:
        window.close()


def test_changing_the_start_page_does_not_move_the_current_page(app, settings_file):
    window = MainWindow(settings_store=make_store(settings_file))
    try:
        window._tabs.setCurrentIndex(PAGE_SETTINGS)
        view = window._settings_view
        view.start_combo.setCurrentIndex(view.start_combo.findData("files"))
        assert window._tabs.currentIndex() == PAGE_SETTINGS  # it applies at the next start
    finally:
        window.close()


def test_settings_is_never_the_start_page_even_from_a_hand_edited_file(app, settings_file):
    settings_file.parent.mkdir(parents=True)
    settings_file.write_text(json.dumps({"version": 1, "start_page": "settings"}), encoding="utf-8")
    window = MainWindow(settings_store=make_store(settings_file))
    try:
        assert window._tabs.currentIndex() == PAGE_DASHBOARD
    finally:
        window.close()


def test_the_discovery_checkbox_starts_from_the_saved_preference_and_a_per_scan_change_is_not_saved(app, settings_file):
    make_store(settings_file).update(include_hidden=True)
    window = MainWindow(settings_store=make_store(settings_file))
    try:
        assert window._hidden_checkbox.isChecked()
        window._hidden_checkbox.setChecked(False)  # this scan only
        assert make_store(settings_file).settings.include_hidden is True  # the saved preference is not changed
        assert window._settings_view.hidden_checkbox.isChecked()
    finally:
        window.close()
    plain = MainWindow(settings_store=make_store(settings_file.with_name("other.json")))
    try:
        assert not plain._hidden_checkbox.isChecked()  # off by default
    finally:
        plain.close()


def test_changing_the_setting_gives_the_discovery_box_its_new_starting_state(app, settings_file):
    window = MainWindow(settings_store=make_store(settings_file))
    try:
        window._settings_view.hidden_checkbox.setChecked(True)
        assert window._hidden_checkbox.isChecked()
        assert make_store(settings_file).settings.include_hidden is True
    finally:
        window.close()


def test_a_scan_uses_the_box_for_that_scan_not_the_saved_value(app, settings_file, tmp_path, monkeypatch):
    from hash_helper import main_window

    (tmp_path / "scan").mkdir()
    asked = []
    real = main_window.DiscoveryWorker

    def spy(path, include_hidden):
        asked.append(include_hidden)
        return real(path, include_hidden)

    monkeypatch.setattr(main_window, "DiscoveryWorker", spy)
    make_store(settings_file).update(include_hidden=True)
    window = MainWindow(settings_store=make_store(settings_file))
    try:
        window._hidden_checkbox.setChecked(False)  # this scan only
        window.discover_folder(str(tmp_path / "scan"))
        for _ in range(300):
            QApplication.processEvents()
            if not window._busy():
                break
        assert asked == [False]  # the box decided, not the saved value
        assert make_store(settings_file).settings.include_hidden is True  # and the scan did not change the saved value
    finally:
        window.close()


def test_a_theme_change_applies_immediately_including_to_the_settings_page(app, manager, system, settings_file):
    window = MainWindow(theme=manager, settings_store=make_store(settings_file))
    try:
        window._tabs.setCurrentIndex(PAGE_SETTINGS)
        assert manager.mode is ThemeMode.SYSTEM and manager.resolved == "light"
        view = window._settings_view
        view.theme_combo.setCurrentIndex(view.theme_combo.findData("dark"))
        assert manager.mode is ThemeMode.DARK and manager.resolved == "dark"
        assert QApplication.palette().color(QApplication.palette().ColorRole.Window).lightness() < 128  # the whole application, Settings included
        assert make_store(settings_file).settings.theme == "dark"
        view.theme_combo.setCurrentIndex(view.theme_combo.findData("light"))
        assert manager.mode is ThemeMode.LIGHT and manager.resolved == "light"
    finally:
        window.close()


def test_follow_system_follows_the_system_and_a_fixed_theme_does_not(app, manager, system, settings_file):
    window = MainWindow(theme=manager, settings_store=make_store(settings_file))
    try:
        assert manager.mode is ThemeMode.SYSTEM
        system.scheme = Qt.ColorScheme.Dark
        manager._on_system_scheme_changed()
        assert manager.resolved == "dark"
        window._settings_view.theme_combo.setCurrentIndex(window._settings_view.theme_combo.findData("light"))
        system.scheme = Qt.ColorScheme.Dark
        manager._on_system_scheme_changed()
        assert manager.resolved == "light"  # the user chose Light: Windows no longer decides
        window._settings_view.theme_combo.setCurrentIndex(window._settings_view.theme_combo.findData("system"))
        assert manager.mode is ThemeMode.SYSTEM and manager.resolved == "dark"  # back to following Windows
    finally:
        window.close()


def test_the_saved_theme_is_applied_at_startup(app, manager, settings_file):
    make_store(settings_file).update(theme="dark")
    window = MainWindow(theme=manager, settings_store=make_store(settings_file))
    try:
        assert manager.mode is ThemeMode.DARK and window._settings_view.theme_combo.currentData() == "dark"
        checked = [a.data() for a in window._theme_actions.actions() if a.isChecked()]
        assert checked == ["dark"]
    finally:
        window.close()


def test_the_view_menu_and_the_settings_page_share_one_preference(app, manager, settings_file):
    window = MainWindow(theme=manager, settings_store=make_store(settings_file))
    try:
        light = next(a for a in window._theme_actions.actions() if a.data() == "light")
        light.trigger()
        assert manager.mode is ThemeMode.LIGHT and window._settings_view.theme_combo.currentData() == "light"
        assert make_store(settings_file).settings.theme == "light"
        window._settings_view.theme_combo.setCurrentIndex(window._settings_view.theme_combo.findData("dark"))
        assert [a.data() for a in window._theme_actions.actions() if a.isChecked()] == ["dark"]
    finally:
        window.close()


# -- safety: no database commands, nothing else touched ----------------------------------------------------------------------------------


class Recorder:
    def __init__(self):
        self.types = []

    def __call__(self, command):
        self.types.append(type(command))


def test_changing_settings_issues_no_database_command_and_starts_nothing(app, manager, tmp_path, settings_file):
    db_path = tmp_path / "appdata" / "settings-safety.db"
    store = Store.open(db_path)
    try:
        build_every_kind(store, tmp_path)
        recorder = Recorder()
        window = MainWindow(database=InlineDatabase(store, hooks=ExecutorHooks(before=recorder)), theme=manager,
                            settings_store=make_store(settings_file))
        window.show()
        QApplication.processEvents()
        try:
            recorder.types.clear()  # what the window read at startup is not under test
            window._tabs.setCurrentIndex(PAGE_SETTINGS)
            view = window._settings_view
            view.hidden_checkbox.setChecked(True)
            view.start_combo.setCurrentIndex(view.start_combo.findData("files"))
            view.theme_combo.setCurrentIndex(view.theme_combo.findData("dark"))
            view.theme_combo.setCurrentIndex(view.theme_combo.findData("system"))
            QApplication.processEvents()
            assert recorder.types == []
            assert not window._busy() and window._thread is None and window._batch is None and window._verifier is None
            assert window._verify_run is None and window._db_ops == 0
        finally:
            window.close()
    finally:
        store.close()


def test_settings_operations_leave_the_database_and_registered_files_unchanged(app, manager, tmp_path, settings_file):
    db_path = tmp_path / "appdata" / "settings-rows.db"
    store = Store.open(db_path)
    try:
        library = build_every_kind(store, tmp_path)
        tables = ["registered_files", "baselines", *HISTORY_TABLES]
        before = full_dump(db_path, tables)
        paths = [Path(record.path) for record, *_rest in library.values()]
        files = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in paths}
        window = MainWindow(database=InlineDatabase(store), theme=manager, settings_store=make_store(settings_file))
        try:
            view = window._settings_view
            view.hidden_checkbox.setChecked(True)
            view.start_combo.setCurrentIndex(view.start_combo.findData("files"))
            view.theme_combo.setCurrentIndex(view.theme_combo.findData("dark"))
        finally:
            window.close()
        assert full_dump(db_path, tables) == before
        assert files and all((p.read_bytes(), p.stat().st_mtime_ns) == state for p, state in files.items())
        assert sorted(p.name for p in settings_file.parent.iterdir()) == ["settings.json"]  # its own file, nothing else beside it
    finally:
        store.close()


def test_the_settings_module_only_touches_its_own_file(settings_file, tmp_path):
    other = settings_file.parent / "hash-helper.db"
    other.parent.mkdir(parents=True)
    other.write_bytes(b"database bytes")
    store = make_store(settings_file, database_path=other)
    store.update(theme="dark", include_hidden=True)
    assert other.read_bytes() == b"database bytes"
    assert sorted(p.name for p in other.parent.iterdir()) == ["hash-helper.db", "settings.json"]


def test_the_backup_destination_is_saved_with_the_other_preferences_and_is_optional(settings_file):
    store = make_store(settings_file)
    assert store.settings.backup_destination is None
    store.update(theme="dark")
    assert "backup_destination" not in json.loads(settings_file.read_text(encoding="utf-8"))  # absent until one is chosen
    store.update(backup_destination="E:/Backups")
    again = make_store(settings_file)
    assert again.settings.backup_destination == "E:/Backups" and again.settings.theme == "dark"


@pytest.mark.parametrize("value", [5, True, [], "", None, "x" * 5000])
def test_an_invalid_backup_destination_in_the_file_is_ignored(settings_file, value):
    settings_file.parent.mkdir(parents=True)
    settings_file.write_text(json.dumps({"version": 1, "theme": "dark", "backup_destination": value}), encoding="utf-8")
    store = make_store(settings_file)
    assert store.settings.backup_destination is None and store.settings.theme == "dark" and store.load_problem is None
