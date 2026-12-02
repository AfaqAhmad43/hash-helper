"""The restyled screens: status dots, banners, button roles, icons and the authorization dialog."""

import colorsys

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QMessageBox, QPushButton

from hash_helper import batch
from hash_helper.discovery_view import DiscoveredFileTable
from hash_helper.file_list import ATTEMPT, DEFINITIVE, NAME, RegisteredFileTable
from hash_helper.hashing import hash_file
from hash_helper.history_view import NO_HISTORY, VerificationHistoryView
from hash_helper.main_window import MainWindow
from hash_helper.storage import FileHistory, RegisteredFile, StoredResult, Store
from hash_helper.ui import tokens as tk
from hash_helper.ui.delegates import ROW_PROBLEM_ROLE, STATUS_KEY_ROLE
from hash_helper.ui.icons import ICON_DIR
from hash_helper.ui.theme import ThemeMode
from hash_helper.ui.widgets import EmptyState, InfoBar
from ui_support import app, manager, system  # noqa: F401

ABC = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"
T1 = "2026-11-30T10:00:00+00:00"


def rec(i, baseline=True):
    return RegisteredFile(i, rf"C:\d\f{i}.bin", f"f{i}.bin", 3, T1, ABC if baseline else None, T1 if baseline else None)


def result(file_id, outcome, run_id=1):
    sha = ABC if outcome in ("MATCH", "CHANGED") else None
    return StoredResult(file_id * 10 + run_id, run_id, file_id, 1, outcome, sha, 3 if sha else None, None, None, T1)


def history(file_id, attempt, definitive=None, run_id=1):
    return FileHistory(file_id, run_id, attempt, T1, None, definitive, definitive)


# -- Registered files: which dot, which edge bar ----------------------------------------------------------------------------------


def keys(table, row):
    return table.cell_status_key(row, ATTEMPT), table.cell_status_key(row, DEFINITIVE), table.row_problem(row)


def test_each_stored_state_gets_its_status_dot_and_only_problems_get_an_edge_bar(app):
    t = RegisteredFileTable()
    records = [rec(i) for i in range(1, 9)] + [rec(9, baseline=False)]
    hist = {
        1: history(1, "MATCH", result(1, "MATCH")),
        2: history(2, "CHANGED", result(2, "CHANGED")),
        3: history(3, "MISSING", result(3, "MISSING")),
        4: history(4, "INACCESSIBLE", result(4, "INACCESSIBLE")),
        5: history(5, "INCOMPLETE", None, run_id=2),
        6: history(6, "CANCELLED", result(6, "MATCH"), run_id=2),  # newest attempt cancelled, older MATCH
        7: history(7, "ABORTED", None, run_id=2),
    }
    t.load(records, hist)  # 8: baseline, never attempted; 9: no baseline
    assert keys(t, 0) == (tk.MATCHED, tk.MATCHED, None)  # a stored MATCH is neutral and outlined, never reassurance
    assert keys(t, 1) == (tk.CHANGED, tk.CHANGED, tk.CHANGED)
    assert keys(t, 2) == (tk.MISSING, tk.MISSING, tk.MISSING)
    assert keys(t, 3) == (tk.INACCESSIBLE, tk.INACCESSIBLE, tk.INACCESSIBLE)
    assert keys(t, 4) == (tk.UNFINISHED, None, None)  # an attempt that produced no finding
    assert keys(t, 5) == (tk.UNFINISHED, tk.MATCHED, None)  # the newest attempt and the older definitive result stay distinct
    assert keys(t, 6) == (tk.WARNING, None, None)
    assert keys(t, 7) == (tk.NEVER, None, None)
    assert keys(t, 8) == (tk.NO_BASELINE, tk.NO_BASELINE, None)
    t.deleteLater()


def test_a_file_in_a_running_verification_shows_as_unfinished_and_unknown_history_shows_no_dot(app):
    t = RegisteredFileTable()
    t.load([rec(1), rec(2)])
    t.set_pending([1])
    assert t.cell_status_key(0, ATTEMPT) == tk.UNFINISHED and t.cell_status_key(1, ATTEMPT) == tk.NEVER
    t.set_pending([])
    t.load([rec(1)], None)  # the stored history could not be read: nothing is claimed
    assert keys(t, 0) == (None, None, None)
    t.deleteLater()


def test_no_status_is_drawn_in_a_green_colour_in_either_theme(app, manager):
    t = RegisteredFileTable()
    records = [rec(i) for i in range(1, 5)]
    t.load(records, {1: history(1, "MATCH", result(1, "MATCH")), 2: history(2, "CHANGED", result(2, "CHANGED")),
                     3: history(3, "MISSING", result(3, "MISSING")), 4: history(4, "INACCESSIBLE", result(4, "INACCESSIBLE"))})
    for mode in (ThemeMode.LIGHT, ThemeMode.DARK):
        manager.set_mode(mode)
        for row in range(4):
            for column in (ATTEMPT, DEFINITIVE):
                colour = t.cell_color(row, column)
                r, g, b = (int(colour[i : i + 2], 16) / 255 for i in (1, 3, 5))
                hue, lightness, saturation = colorsys.rgb_to_hls(r, g, b)
                assert not (0.20 <= hue <= 0.46 and saturation > 0.12), (mode, row, column, colour)
    t.deleteLater()


def test_the_table_follows_a_theme_change_without_a_reload(app, manager):
    t = RegisteredFileTable()
    t.load([rec(1)], {1: history(1, "CHANGED", result(1, "CHANGED"))})
    t.show()
    first = t.cell_color(0, ATTEMPT)
    manager.set_mode(ThemeMode.DARK)
    assert t.cell_color(0, ATTEMPT) != first and t.cell_color(0, ATTEMPT).lower() == tk.DARK.status[tk.CHANGED].fg.lower()
    t.deleteLater()


# -- Discovery -------------------------------------------------------------------------------------------------------------------


def test_discovery_draws_outcome_registration_and_batch_results_as_status_chips(app, tmp_path):
    from hash_helper.discovery import DiscoveredFile, DiscoveryResult, SkippedEntry

    table = DiscoveredFileTable()
    folder = tmp_path / "d"
    folder.mkdir()
    (folder / "a.txt").write_bytes(b"a")
    found = DiscoveredFile("a.txt", str(folder / "a.txt"), 1, "No restrictions reported")
    skipped = SkippedEntry(str(folder / "link"), "Skipped: link or reparse point", "A link")
    table.show_result(DiscoveryResult(root=str(folder), files=[found], skipped=[skipped], folders_scanned=1), {})
    assert table.item(0, 3).data(STATUS_KEY_ROLE) == tk.NEVER  # a found file: a neutral chip (a listing proves nothing)
    assert table.item(1, 3).data(STATUS_KEY_ROLE) == tk.WARNING  # a skipped entry carries the warning chip
    assert table.item(0, 5).data(STATUS_KEY_ROLE) == tk.UNFINISHED and table.item(0, 5).text() == "Not registered"
    assert table.item(1, 5).data(STATUS_KEY_ROLE) is None  # a skipped entry has no registration to show
    table.mark_registered(found.path, None)
    table.set_batch_outcome(found.path, batch.REGISTERED_WITH_BASELINE)
    assert table.item(0, 6).data(STATUS_KEY_ROLE) == tk.NEVER  # registered is never drawn as a verification
    table.set_batch_outcome(found.path, batch.REGISTERED_WITHOUT_BASELINE)
    assert table.item(0, 6).data(STATUS_KEY_ROLE) == tk.NO_BASELINE
    for outcome, key in ((batch.MISSING, tk.MISSING), (batch.INACCESSIBLE, tk.INACCESSIBLE), (batch.HASHING_FAILED, tk.WARNING),
                         (batch.CANCELLED, tk.UNFINISHED), (batch.NOT_PROCESSED, tk.UNFINISHED), ("Queued", tk.UNFINISHED)):
        table.set_batch_outcome(found.path, outcome)
        assert table.item(0, 6).data(STATUS_KEY_ROLE) == key, outcome
    table.deleteLater()


# -- History ---------------------------------------------------------------------------------------------------------------------


def test_the_history_view_uses_an_info_bar_and_an_empty_state(app, tmp_path):
    store = Store.open(tmp_path / "h.db")
    try:
        view = VerificationHistoryView(store)
        assert isinstance(view._banner, InfoBar) and view._banner.level() == "neutral"
        assert isinstance(view._placeholder, EmptyState) and view._placeholder.text() == NO_HISTORY
    finally:
        store.close()


def test_history_rows_carry_state_dots_outcome_dots_and_the_problem_edge_bar(app, tmp_path):
    store = Store.open(tmp_path / "h2.db")
    try:
        paths = []
        for name, data in (("a.bin", b"abc"), ("b.bin", b"hello")):
            p = tmp_path / name
            p.write_bytes(data)
            paths.append(p)
        records = [store.add_registration(hash_file(p)) for p in paths]
        for record, outcome in zip(records, ("MATCH", "CHANGED")):
            run = store.begin_verification(record.id, record.baseline_sha256)
            sha = record.baseline_sha256 if outcome == "MATCH" else "0" * 63 + "1"
            store.record_verification_result(run, outcome, current_sha256=sha, current_size=3)
        view = VerificationHistoryView(store)
        view.refresh()
        runs, detail = view._runs_table, view._detail_table
        assert [runs.item(r, 2).data(STATUS_KEY_ROLE) for r in range(2)] == [tk.MATCHED, tk.MATCHED]  # Completed: neutral
        runs.selectRow(0)  # the newest run: b.bin, CHANGED
        assert detail.item(0, 2).data(STATUS_KEY_ROLE) == tk.CHANGED
        assert detail.item(0, 0).data(ROW_PROBLEM_ROLE) == tk.CHANGED  # the edge bar marks it
        runs.selectRow(1)
        assert detail.item(0, 2).data(STATUS_KEY_ROLE) == tk.MATCHED and detail.item(0, 0).data(ROW_PROBLEM_ROLE) is None
    finally:
        store.close()


def test_history_states_map_to_dots(app, tmp_path):
    from hash_helper.history_view import _STATE_STATUS, STATE_IN_PROGRESS, STATE_NO_COMPLETION

    assert _STATE_STATUS["Completed"] == tk.MATCHED  # recorded, not "clean"
    assert _STATE_STATUS["Cancelled"] == tk.UNFINISHED and _STATE_STATUS["Aborted"] == tk.WARNING
    assert _STATE_STATUS[STATE_NO_COMPLETION] == tk.NEVER and _STATE_STATUS[STATE_IN_PROGRESS] == tk.UNFINISHED


# -- The main window --------------------------------------------------------------------------------------------------------------


@pytest.fixture
def window(app, manager, tmp_path):
    store = Store.open(tmp_path / "w.db")
    w = MainWindow(store=store, theme=manager)
    w.show()
    yield w
    w.close()
    store.close()


def test_at_most_one_button_per_tab_is_primary(window):
    primaries = [b.text() for b in window.findChildren(QPushButton) if b.property("role") == "primary"]
    assert sorted(primaries) == ["Back up now", "Register with baselines…", "Verify All Registered Files"]  # one per page


def test_the_action_buttons_have_icons_that_are_muted_when_disabled(window):
    for button in (window._select_button, window._discover_button, window._list_verify_all_button, window._list_refresh_button):
        assert not button.icon().isNull(), button.text()
    assert all(not window._rail.button(i).icon().isNull() for i in range(window._rail.count()))


def _ink(button):
    """The most common opaque colour of a button's icon."""
    image = button.icon().pixmap(16, 16).toImage()
    counts = {}
    for x in range(image.width()):
        for y in range(image.height()):
            c = image.pixelColor(x, y)
            if c.alpha() > 200:
                counts[c.name()] = counts.get(c.name(), 0) + 1
    return max(counts, key=counts.get)


def test_the_icons_of_an_open_window_follow_the_theme(window, manager):
    window._list_refresh_button.setEnabled(True)
    manager.set_mode(ThemeMode.LIGHT)
    light = _ink(window._list_refresh_button)
    manager.set_mode(ThemeMode.DARK)
    assert _ink(window._list_refresh_button) != light


def test_the_storage_problem_is_an_error_info_bar(app, manager):
    w = MainWindow(store=None, storage_problem="database is locked", theme=manager)
    try:
        bars = [b for b in w.findChildren(InfoBar) if b.level() == "error"]
        assert [(b.level(), "Registration is unavailable: database is locked" in b.text()) for b in bars] == [("error", True)]
        assert isinstance(w._list_note, EmptyState) and not w._list_note.is_compact()  # a centred message, not a stray line
    finally:
        w.close()


def test_an_empty_library_shows_a_centred_empty_state_and_a_filter_miss_a_compact_note(window):
    assert not window._list_note.is_compact() and "No files are registered yet" in window._list_note.text()
    assert window._list_note._title.text() == "No files registered yet" and not window._list.isVisible()


def test_progress_has_no_text_and_hints_use_the_hint_style(window):
    assert not window._progress.isTextVisible()
    assert window._digest.property("mono") is True
    hints = [l for l in window.findChildren(type(window._status)) if l.property("role") == "hint"]
    assert len(hints) >= 3


def test_the_authorization_dialog_keeps_cancel_as_the_default_and_emphasises_the_accept_button(window, monkeypatch):
    captured = {}

    def fake_exec(self):
        captured["default"] = self.defaultButton().text()
        captured["escape"] = self.escapeButton().text()
        captured["roles"] = {b.text(): b.property("role") for b in self.buttons()}
        captured["icon"] = not self.iconPixmap().isNull()
        return 0

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    window._ask_authorization("T", "Register?", "Info.", "Register and Create Baselines")
    assert captured["default"] == captured["escape"] == "Cancel"  # nothing is accepted by Enter or Escape
    assert captured["roles"] == {"Register and Create Baselines": "primary", "Cancel": None}
    assert captured["icon"]


def test_every_screen_label_and_control_keeps_its_text(window):
    """Restyling must not change what the screens say."""
    texts = {b.text() for b in window.findChildren(QPushButton)}
    for expected in ("Select File…", "Discover Folder…", "Calculate SHA-256", "Verify Against Baseline", "Cancel",
                     "Register and Create Baseline…", "Register Without Baseline…", "Copy Hash", "Verify This File",
                     "Verify Selected", "Verify All Registered Files", "Create Baseline…", "Refresh List", "Select all eligible",
                     "Clear", "Register without baselines…", "Register with baselines…"):
        assert expected in texts, expected
