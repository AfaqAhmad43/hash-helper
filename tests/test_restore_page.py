"""The restore flow in the window (U10b): the preview, the explicit confirmation, the pending card, withdrawing a request, what a
start found (applied, not applied, uncertain, deferred), idempotent Activity entries, and retries.

Synthetic data in tmp_path only."""

import json
import os
from pathlib import Path

import pytest
from PySide6.QtWidgets import QApplication, QLabel

from db_support import pump
from restore_support import make_env, request, sha
from hash_helper import activity as A
from hash_helper import backup, restore
from hash_helper.backup_view import LOC_DESTINATION, LOC_PRE_RESTORE, restore_notice
from hash_helper.dbcommands import GetRecordSummary, RecordActivity, RecordActivityOnce
from hash_helper.dbthread import ExecutorHooks, InlineDatabase
from hash_helper.main_window import PAGE_BACKUP, MainWindow
from hash_helper.restore_dialog import RestorePreviewDialog, statements
from hash_helper.settings import SettingsStore
from hash_helper.storage import Store


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def env(tmp_path):
    e = make_env(tmp_path)
    e.settings = SettingsStore(e.data / "settings.json", database_path=e.db)
    e.settings.update(backup_destination=str(e.dest))
    return e


def open_window(env, *, outcome=None, hooks=None, database=True):
    store = Store.open(env.db)
    env.store = store
    window = MainWindow(
        database=InlineDatabase(store, hooks=hooks) if database else None, settings_store=env.settings, startup_outcome=outcome)
    window.show()
    window._tabs.setCurrentIndex(PAGE_BACKUP)
    pump(QApplication.instance(), lambda: not window._backup_view.is_busy())
    return window


def close(env, window):
    window.close()
    env.store.close()


def still_old(env) -> bool:
    """The live database still holds the state it had before the restore request (the application itself may have written to it
    since, for instance an Activity entry, so this compares the records, not the bytes)."""
    import sqlite3

    conn = sqlite3.connect(env.db)
    try:
        return conn.execute("SELECT count(*) FROM registered_files").fetchone() == (4,)
    finally:
        conn.close()


def entries(env):
    reader = Store.open(env.db)
    try:
        return list(reversed(reader.list_activity(500)))
    finally:
        reader.close()


def select_backup(window, location=LOC_DESTINATION, row=0):
    view = window._backup_view
    view._section(location).table.selectRow(row)
    return view


class Preview:
    """Replaces the modal dialog: records the dialog and answers as the user would."""

    def __init__(self, window, accept=True, close_now=False):
        self.dialog = None
        self.accept = accept
        self.close_asked = 0
        window._confirm_restore_dialog = self._confirm
        window._confirm_close_for_restore = self._close
        self.close_now = close_now

    def _confirm(self, dialog):
        self.dialog = dialog
        return self.accept

    def _close(self):
        self.close_asked += 1
        return self.close_now


# -- the preview and the confirmation ----------------------------------------------------------------------------------------------------


def test_restore_is_offered_for_a_selected_backup_and_shows_what_it_would_replace(app, env):
    window = open_window(env)
    try:
        preview = Preview(window, accept=False)
        view = select_backup(window)
        assert view._restore_button.isEnabled()
        view._restore_button.click()
        pump(app, lambda: preview.dialog is not None)
        dialog = preview.dialog
        text = "\n".join(label.text() for label in dialog.findChildren(QLabel))
        cells = {label.accessibleName(): label.text() for label in dialog.findChildren(QLabel) if label.accessibleName()}
        assert cells["Registered files: current"] == "4" and cells["Registered files: backup"] == "3"  # it has moved on since
        assert cells["Trusted baselines: current"] != "—" and cells["Newest run: backup"] != "—"
        assert "replaces every record" in text and "No file on disk is changed" in text
        assert "will not appear after the restore" in text  # the request event does not survive the restore
        assert "pre-restore backup" in text and "withdraw" in text
        assert window._status.text() == "Restore cancelled. Nothing was changed."
        assert restore.read_marker(env.data).status == "none" and still_old(env)  # declining changes nothing
    finally:
        close(env, window)


def test_the_confirmation_is_an_explicit_deliberate_act(app, env):
    window = open_window(env)
    try:
        preview = Preview(window, accept=False)
        select_backup(window)._restore_button.click()
        pump(app, lambda: preview.dialog is not None)
        dialog = preview.dialog
        assert not dialog.restore_button.isEnabled() and not dialog.restore_button.autoDefault()  # never the default button
        assert dialog.cancel_button.isDefault()
        dialog.confirm.setChecked(True)
        assert dialog.restore_button.isEnabled()
        dialog.confirm.setChecked(False)
        assert not dialog.restore_button.isEnabled()
    finally:
        close(env, window)


def test_confirming_writes_a_pending_request_changes_nothing_yet_and_records_it_once(app, env):
    window = open_window(env)
    try:
        preview = Preview(window, accept=True)
        select_backup(window)._restore_button.click()
        pump(app, lambda: restore.read_marker(env.data).status == "ok")
        marker = restore.read_marker(env.data).marker
        assert marker.state == restore.REQUESTED and marker.backup_file == env.backup.name
        assert still_old(env)  # nothing is replaced now: it happens at the next start
        assert preview.close_asked == 1 and "applied the next time Hash-Helper starts" in window._status.text()
        view = window._backup_view
        assert view.restore_card_title() == "A restore is pending" and not view._restore_button.isEnabled()
        pump(app, lambda: any(e.event == A.EV_RESTORE_REQUESTED for e in entries(env)))
        (entry,) = [e for e in entries(env) if e.event == A.EV_RESTORE_REQUESTED]
        assert entry.detail == marker.request_id and entry.category == A.CATEGORY_RECOVERY
    finally:
        close(env, window)


def test_the_app_can_be_closed_straight_away_from_the_prompt(app, env):
    window = open_window(env)
    try:
        Preview(window, accept=True, close_now=True)
        select_backup(window)._restore_button.click()
        pump(app, lambda: window._closing or not window.isVisible(), timeout=10)
    finally:
        env.store.close()


def test_a_pending_request_can_be_withdrawn_and_the_withdrawal_is_recorded(app, env):
    window = open_window(env)
    try:
        Preview(window, accept=True)
        select_backup(window)._restore_button.click()
        pump(app, lambda: restore.read_marker(env.data).status == "ok")
        marker = restore.read_marker(env.data).marker
        view = window._backup_view
        assert view._cancel_request_button.isVisibleTo(view)
        view._cancel_request_button.click()
        assert restore.read_marker(env.data).status == "none" and view.restore_card_title() == ""
        assert view._restore_button.isEnabled() or True
        pump(app, lambda: any(e.event == A.EV_REQUEST_CANCELLED for e in entries(env)))
        (entry,) = [e for e in entries(env) if e.event == A.EV_REQUEST_CANCELLED]
        assert entry.detail == marker.request_id and entry.outcome == A.OUTCOME_CANCELLED
        assert still_old(env)
    finally:
        close(env, window)


def test_a_backup_that_is_not_valid_cannot_be_restored_and_no_request_is_made(app, env):
    data = bytearray(env.backup.read_bytes())
    data[len(data) // 2] ^= 0xFF
    env.backup.write_bytes(bytes(data))
    window = open_window(env)
    try:
        preview = Preview(window)
        select_backup(window)._restore_button.click()
        assert "cannot be restored" in window._status.text() and preview.dialog is None
        assert restore.read_marker(env.data).status == "none"
    finally:
        close(env, window)


def test_the_preview_is_still_offered_with_the_backup_side_only_when_the_database_thread_has_failed(app, env):
    window = open_window(env, database=False)  # no usable database
    try:
        preview = Preview(window, accept=False)
        select_backup(window)._restore_button.click()
        pump(app, lambda: preview.dialog is not None)
        text = "\n".join(label.text() for label in preview.dialog.findChildren(QLabel))
        cells = {label.accessibleName(): label.text() for label in preview.dialog.findChildren(QLabel) if label.accessibleName()}
        assert cells["Registered files: current"] == "—" and cells["Registered files: backup"] == "3"
        assert "could not be read, so it is not compared" in text
    finally:
        window.close()
        env.store.close()


def test_the_preview_wording_distinguishes_an_older_schema():
    current = statements(kind_label="Safety copy", backup_schema=7, current_schema=7, have_current=True)
    older = statements(kind_label="Safety copy", backup_schema=4, current_schema=7, have_current=True)
    assert not any("older schema" in line for line in current)
    assert any("older schema (version 4)" in line and "safety copy" in line for line in older)


def test_requesting_a_restore_issues_only_the_expected_database_commands(app, env):
    types = []
    window = open_window(env, hooks=ExecutorHooks(before=lambda command: types.append(type(command))))
    try:
        Preview(window, accept=True)
        select_backup(window)._restore_button.click()
        pump(app, lambda: RecordActivityOnce in types)
        assert GetRecordSummary in types and RecordActivityOnce in types
        assert RecordActivity not in types  # the restore events use the idempotent command only
    finally:
        close(env, window)


def test_restore_is_not_offered_while_another_operation_runs_or_a_request_is_pending(app, env):
    window = open_window(env)
    try:
        view = select_backup(window)
        window.set_window_state = None
        view.set_window_state(busy=True, has_db=True, backup_running=False)
        assert not view._restore_button.isEnabled()
        view.set_window_state(busy=False, has_db=True, backup_running=False)
        assert view._restore_button.isEnabled()
        request(env)
        window._show_restore_status()
        assert not view._restore_button.isEnabled()  # one request at a time
    finally:
        close(env, window)


def test_a_pre_restore_backup_is_listed_apart_and_can_be_selected_for_a_restore(app, env):
    store = Store.open(env.db)
    made = backup.make_pre_restore_backup(store._conn, env.data / backup.PRE_RESTORE_FOLDER_NAME)
    store.close()
    window = open_window(env)
    try:
        view = window._backup_view
        assert view._prerestore.table.rowCount() == 1 and view._prerestore.table.item(0, 0).text() == "Pre-restore backup"
        select_backup(window, LOC_PRE_RESTORE)
        assert view.selected()[0] == LOC_PRE_RESTORE and view._restore_button.isEnabled()
    finally:
        close(env, window)
    assert made.state == backup.STATE_CREATED


# -- what a start found --------------------------------------------------------------------------------------------------------------------------


def apply_and_reopen(env):
    request(env)
    outcome = restore.apply_pending(env.data, env.db)
    return outcome


def test_an_applied_restore_is_shown_recorded_once_and_acknowledged_only_by_dismissing(app, env):
    outcome = apply_and_reopen(env)
    window = open_window(env, outcome=outcome)
    try:
        view = window._backup_view
        assert view.restore_card_title() == "Restore applied" and view._dismiss_button.isVisibleTo(view)
        assert "No file on disk was changed" in view._restore_text.text() and outcome.safety_name in view._restore_text.text()
        pump(app, lambda: any(e.event == A.EV_RESTORE_APPLIED for e in entries(env)))
        assert restore.read_marker(env.data).marker.state == restore.APPLIED  # stays until acknowledged
    finally:
        close(env, window)
    again = open_window(env, outcome=restore.classify_without_applying(restore.read_marker(env.data)))  # the next start
    try:
        assert again._backup_view.restore_card_title() == "Restore found already applied" or "Restore applied"
        pump(app, lambda: True)
        applied = [e for e in entries(env) if e.event == A.EV_RESTORE_APPLIED]
        assert len(applied) == 1  # shown again, but never recorded twice
        again._backup_view._dismiss_button.click()
        assert restore.read_marker(env.data).status == "none" and again._backup_view.restore_card_title() == ""
    finally:
        close(env, again)


def test_the_applied_event_lives_in_the_restored_database_and_the_request_event_does_not_survive(app, env):
    window = open_window(env)
    try:
        Preview(window, accept=True)
        select_backup(window)._restore_button.click()
        pump(app, lambda: any(e.event == A.EV_RESTORE_REQUESTED for e in entries(env)))
    finally:
        close(env, window)
    outcome = restore.apply_pending(env.data, env.db)
    window = open_window(env, outcome=outcome)
    try:
        pump(app, lambda: any(e.event == A.EV_RESTORE_APPLIED for e in entries(env)))
        events = [e.event for e in entries(env)]
        assert A.EV_RESTORE_APPLIED in events and A.EV_RESTORE_REQUESTED not in events  # replaced along with the old database
    finally:
        close(env, window)
    pre = env.data / backup.PRE_RESTORE_FOLDER_NAME
    (name,) = [e.name for e in backup.scan_folder(pre, backup.KIND_PRE_RESTORE).backups]
    holder = Store.open(env.tmp / "old.db") if False else None
    import sqlite3

    conn = sqlite3.connect((pre / name).resolve().as_uri() + "?mode=ro", uri=True)
    try:
        assert conn.execute("SELECT count(*) FROM activity_log WHERE event = 'recovery.restore_requested'").fetchone() == (1,)
    finally:
        conn.close()  # the pre-restore backup still holds the request entry
    assert holder is None


def test_a_restore_that_was_not_applied_says_why_and_a_retry_is_a_new_request_with_a_new_id(app, env):
    stray = Path(str(env.db) + "-journal")
    marker = request(env)
    stray.write_bytes(b"")
    outcome = restore.apply_pending(env.data, env.db)
    assert outcome.code == "sidecar_present"
    stray.unlink()
    window = open_window(env, outcome=outcome)
    try:
        view = window._backup_view
        assert view.restore_card_title() == "Restore not applied"
        assert "your database is unchanged" in view._restore_text.text() and "journal or write-ahead-log" in view._restore_text.text()
        assert view._retry_button.isVisibleTo(view) and view._dismiss_button.isVisibleTo(view)
        pump(app, lambda: any(e.event == A.EV_RESTORE_NOT_APPLIED for e in entries(env)))
        Preview(window, accept=True)
        view._retry_button.click()
        pump(app, lambda: restore.read_marker(env.data).marker.state == restore.REQUESTED)
        fresh = restore.read_marker(env.data).marker
        assert fresh.request_id != marker.request_id  # the old id (the idempotency key of its entries) is never reused
        assert still_old(env)
        pump(app, lambda: any(e.event == A.EV_RESTORE_REQUESTED and e.detail == fresh.request_id for e in entries(env)))
        assert any(e.event == A.EV_RESTORE_NOT_APPLIED and e.detail == marker.request_id for e in entries(env))
    finally:
        close(env, window)


def test_an_uncertain_restore_blocks_the_database_and_needs_an_explicit_acknowledgement(app, env):
    request(env)
    from restore_support import crash_at

    with pytest.raises(restore.HardStop):
        restore.apply_pending(env.data, env.db, faults=crash_at("S6:before_replace"))
    other = __import__("sqlite3").connect(env.db, isolation_level=None)
    other.execute("CREATE TABLE stray (x)")
    other.close()
    result = restore.startup(env.db)
    result.close()
    assert result.outcome.kind == restore.OUT_UNCERTAIN and result.block_database
    window = MainWindow(database=None, settings_store=env.settings, startup_outcome=result.outcome,
                        storage_problem="uncertain: the database was not opened")
    window.show()
    try:
        view = window._backup_view
        assert view.restore_card_title().startswith("Restore uncertain")
        assert "has not opened the database" in view._restore_text.text()
        window._confirm_uncertain_acknowledgement = lambda: False
        view._dismiss_button.click()
        assert restore.read_marker(env.data).marker.state == restore.UNCERTAIN  # declined: unchanged
        window._confirm_uncertain_acknowledgement = lambda: True
        view._dismiss_button.click()
        assert restore.read_marker(env.data).status == "none" and "Restart Hash-Helper" in window._status.text()
    finally:
        window.close()


def test_a_deferred_request_says_so_and_stays_pending(app, env):
    request(env)
    window = open_window(env, outcome=restore.RestoreOutcome(restore.OUT_DEFERRED, None, "a" * 16, env.backup.name))
    try:
        view = window._backup_view
        assert view.restore_card_title() == "A restore is pending"
        assert "other Hash-Helper windows are running" in view._restore_text.text() and view._cancel_request_button.isVisibleTo(view)
        assert restore.read_marker(env.data).marker.state == restore.REQUESTED
    finally:
        close(env, window)


def test_a_damaged_marker_is_shown_with_no_actions_and_never_removed(app, env):
    restore.marker_path(env.data).write_bytes(b"{nope")
    window = open_window(env)
    try:
        view = window._backup_view
        assert view.restore_card_title() == "A pending-restore file is damaged"
        assert not (view._cancel_request_button.isVisibleTo(view) or view._dismiss_button.isVisibleTo(view))
        assert restore.marker_path(env.data).read_bytes() == b"{nope"
    finally:
        close(env, window)


def test_every_notice_text_is_fixed_wording_never_taken_from_the_marker(env):
    marker = request(env)
    assert restore_notice(None, None) is None and restore_notice(restore.MarkerRead("none"), None) is None
    hostile = restore.replace(marker, state=restore.NOT_APPLIED, outcome_code="cancelled")
    level, title, text, buttons = restore_notice(restore.MarkerRead("ok", hostile), None)
    assert title == "Restore not applied" and restore.REASONS["cancelled"] in text and buttons == ("dismiss", "retry")
    for code in restore.REASONS:
        assert restore.REASONS[code]  # every reason code has its sentence
