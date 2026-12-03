"""Retention in the window (U10c-2): the Settings card, the Backup page's Review cleanup button and result card, the preview dialog
and its confirmation gate, the cleanup on its own thread, and its Activity Log entries.

Synthetic data, disposable databases and temporary directories only."""

import json
import threading
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication

from db_support import pump
from retention_support import NOW, ago, backup_names, finished_marker, make_backup, make_template, started_locks
from hash_helper import activity as A
from hash_helper import backup, restore, retention
from hash_helper.cleanup_dialog import (
    ADVISORY, STATE_NOTHING, STATE_PLANNING, STATE_READY, STATE_REFUSED, WARNING, CleanupPreviewDialog, rule_sentence)
from hash_helper.dbthread import InlineDatabase
from hash_helper.main_window import PAGE_BACKUP, PAGE_SETTINGS, MainWindow
from hash_helper.settings import SettingsStore
from hash_helper.storage import Store


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture(scope="module")
def template(tmp_path_factory):
    return make_template(tmp_path_factory.mktemp("template"))


@pytest.fixture
def env(tmp_path, template):
    db_path = tmp_path / "data" / "hash_helper.db"
    store = Store.open(db_path)
    settings = SettingsStore(tmp_path / "data" / "settings.json", database_path=db_path)
    dest = tmp_path / "backups"
    dest.mkdir()
    settings.update(backup_destination=str(dest), retention_keep_count=3, retention_keep_days=30)
    held = []
    yield SimpleNamespace(
        db_path=db_path, store=store, settings=settings, dest=dest, data=db_path.parent, tmp=tmp_path, template=template, held=held)
    for locks in held:
        locks.close()
    store.close()


def window_for(env, *, locks=True):
    startup_locks = None
    if locks:
        startup_locks = started_locks(env.data)
        env.held.append(startup_locks)
    w = MainWindow(database=InlineDatabase(env.store), settings_store=env.settings, startup_locks=startup_locks)
    w.show()
    return w


def old_set(env, count, start=100):
    return [make_backup(env.dest, env.template, ago(start + i)) for i in range(count)]


def entries(env):
    return list(reversed(env.store.list_activity(1000)))


def retention_events(env):
    return [e for e in entries(env) if e.category == A.CATEGORY_RETENTION]


def finish(app, w):
    pump(app, lambda: w._cleanup_thread is None and not w._busy())


def review(app, w, *, accept=True, tick=True):
    """Drive the preview dialog the way a user would. Returns the dialog (after it was answered)."""
    seen = []

    def run(dialog):
        seen.append(dialog)
        pump(app, lambda: dialog.state != STATE_PLANNING)
        if accept and dialog.state == STATE_READY:
            if tick:
                dialog._confirm.setChecked(True)
            if dialog.delete_button.isEnabled():
                dialog.delete_button.click()
                return True
        dialog.reject()
        return False

    pump(app, lambda: not w._busy())  # the page looks at its folders when it is shown
    w._run_cleanup_dialog = run
    w._on_cleanup_requested()
    return seen[0]


# -- the Settings card -----------------------------------------------------------------------------------------------------------------


def test_the_settings_page_shows_and_saves_the_retention_limits_with_no_on_off_switch(app, env):
    env.settings.update(retention_keep_count=10, retention_keep_days=90)
    w = window_for(env)
    try:
        page = w._settings_view
        assert page.keep_count.currentData() == 10 and page.keep_days.currentData() == 90
        assert [page.keep_count.itemData(i) for i in range(page.keep_count.count())] == [3, 5, 10, 20, 50, 100]
        assert [page.keep_days.itemData(i) for i in range(page.keep_days.count())] == [30, 60, 90, 180, 365]
        page.keep_count.setCurrentIndex(page.keep_count.findData(50))
        page.keep_days.setCurrentIndex(page.keep_days.findData(180))
        assert (env.settings.settings.retention_keep_count, env.settings.settings.retention_keep_days) == (50, 180)
        document = json.loads(env.settings.path.read_text(encoding="utf-8"))
        assert document["retention_keep_count"] == 50 and document["retention_keep_days"] == 180
        assert not [k for k in document if k.startswith("retention") and "enabled" in k]
        assert not backup_names(env.dest) and w._cleanup_thread is None  # changing a limit never starts anything
    finally:
        w.close()


def test_stored_limits_that_are_not_usual_choices_are_shown_as_they_are_and_kept(app, env):
    env.settings.update(retention_keep_count=7, retention_keep_days=45)
    w = window_for(env)
    try:
        page = w._settings_view
        assert page.keep_count.currentData() == 7 and page.keep_count.currentText() == "7 backups"
        assert page.keep_days.currentData() == 45 and page.keep_days.currentText() == "45 days"
        assert [page.keep_count.itemData(i) for i in range(page.keep_count.count())] == [3, 5, 7, 10, 20, 50, 100]
        assert [page.keep_days.itemData(i) for i in range(page.keep_days.count())] == [30, 45, 60, 90, 180, 365]
        page.auto_checkbox.setChecked(True)  # an unrelated change must not replace them
        assert (env.settings.settings.retention_keep_count, env.settings.settings.retention_keep_days) == (7, 45)
    finally:
        w.close()


# -- the Backup page ---------------------------------------------------------------------------------------------------------------


def test_the_backup_page_offers_review_cleanup_beside_refresh_and_never_deletes_by_itself(app, env):
    made = old_set(env, 8)
    w = window_for(env)
    try:
        view = w._backup_view
        assert view._cleanup_button.text() == "Review cleanup…" and view._cleanup_button.isEnabled()
        assert view._cleanup_button.property("role") != "primary" and view._refresh_button.property("role") != "primary"
        pump(app, lambda: w._cleanup_thread is None)
        assert backup_names(env.dest) == set(made) and not retention_events(env)
        env.settings.update(backup_destination=None)
        view._update_buttons()
        assert not view._cleanup_button.isEnabled()
    finally:
        w.close()


def test_review_cleanup_is_not_offered_while_another_operation_runs(app, env):
    w = window_for(env)
    try:
        w._backup_view.set_window_state(busy=True, has_db=True, backup_running=False)
        assert not w._backup_view._cleanup_button.isEnabled()
        w._backup_view.set_window_state(busy=False, has_db=True, backup_running=False)
        assert w._backup_view._cleanup_button.isEnabled()
    finally:
        w.close()


# -- the preview dialog ------------------------------------------------------------------------------------------------------------------


def make_dialog(env, data_dir=True):
    return CleanupPreviewDialog(str(env.dest), 3, 30, env.data if data_dir else None)


def test_the_preview_lists_what_is_deleted_and_what_is_kept_and_deletes_nothing(app, env):
    made = old_set(env, 7)
    broken = make_backup(env.dest, env.template, ago(50), damage=True)
    dialog = make_dialog(env)
    try:
        assert dialog.state == STATE_PLANNING and dialog.cancel_button.isDefault()
        pump(app, lambda: dialog.state != STATE_PLANNING)
        assert dialog.state == STATE_READY
        assert [dialog._delete_table.item(r, 0).text() for r in range(dialog._delete_table.rowCount())] == list(reversed(made[3:]))
        assert dialog._delete_table.rowCount() == 4 and dialog.confirmed_names() == list(reversed(made[3:]))
        assert dialog._message.text() == WARNING and "permanent" in WARNING and "Recycle Bin" in WARNING
        assert dialog._advisory.text() == ADVISORY and rule_sentence(3, 30) in dialog._rule.text()
        assert "Delete 4 backups permanently" in dialog.delete_button.text()
        kept = [dialog._kept_table.item(r, 0).text() for r in range(dialog._kept_table.rowCount())]
        assert kept == made[:3] + [broken] and not dialog._kept_table.isVisibleTo(dialog)  # the kept list is collapsed
        assert "Not valid" in dialog._kept_table.item(3, 2).text()
        dialog._kept_toggle.setChecked(True)
        assert dialog._kept_table.isVisibleTo(dialog) and "Hide" in dialog._kept_toggle.text()
        assert backup_names(env.dest) == set(made) | {broken}
    finally:
        dialog.reject()


def test_the_confirmation_gate_cancel_is_the_default_and_deleting_needs_the_box(app, env):
    old_set(env, 5)
    dialog = make_dialog(env)
    pump(app, lambda: dialog.state != STATE_PLANNING)
    dialog.show()
    try:
        assert dialog.delete_button.isVisibleTo(dialog) and not dialog.delete_button.isEnabled()
        assert not dialog.delete_button.isDefault() and not dialog.delete_button.autoDefault() and dialog.cancel_button.isDefault()
        assert not dialog._confirm.isChecked() and "permanently" in dialog._confirm.text()
        dialog.delete_button.click()  # disabled: nothing happens
        assert dialog.result() == 0
        dialog._confirm.setChecked(True)
        assert dialog.delete_button.isEnabled()
        dialog._confirm.setChecked(False)
        assert not dialog.delete_button.isEnabled()
        dialog._confirm.setChecked(True)
        dialog.delete_button.click()
        assert dialog.result() == CleanupPreviewDialog.DialogCode.Accepted and len(dialog.confirmed_names()) == 2
    finally:
        dialog.reject()


def test_a_dialog_with_nothing_to_delete_says_so_and_offers_no_deletion(app, env):
    old_set(env, 3)
    dialog = make_dialog(env)
    pump(app, lambda: dialog.state != STATE_PLANNING)
    dialog.show()
    try:
        assert dialog.state == STATE_NOTHING and dialog.confirmed_names() == []
        assert "Nothing to delete" in dialog._message.text() and not dialog.delete_button.isVisibleTo(dialog)
        assert dialog.cancel_button.text() == "Close"
    finally:
        dialog.reject()


def test_a_dialog_for_a_pending_restore_explains_and_offers_no_deletion(app, env):
    made = old_set(env, 6)
    finished_marker(env, made[0], restore.REQUESTED)
    dialog = make_dialog(env)
    pump(app, lambda: dialog.state != STATE_PLANNING)
    dialog.show()
    try:
        assert dialog.state == STATE_REFUSED and dialog.confirmed_names() == []
        assert "restore is pending" in dialog._message.text() and not dialog.delete_button.isVisibleTo(dialog)
    finally:
        dialog.reject()


def test_cancelling_while_the_dialog_is_still_checking_stops_it_and_changes_nothing(app, env):
    made = old_set(env, 6)
    release = threading.Event()

    def slow_planner(destination, keep, days, *, data_dir, cancel, progress):
        progress("Checking backups", 1, 6)
        while not cancel.is_set() and not release.wait(0.01):
            pass
        raise backup.BackupCancelled()

    dialog = CleanupPreviewDialog(str(env.dest), 3, 30, env.data, planner=slow_planner)
    pump(app, lambda: "1 of 6" in dialog._stage.text())
    assert dialog.state == STATE_PLANNING and "Checking backups" in dialog._stage.text()
    dialog.cancel_button.click()
    pump(app, lambda: dialog._cancel.is_set())
    release.set()
    assert backup_names(env.dest) == set(made) and dialog.confirmed_names() == []


# -- the cleanup in the window --------------------------------------------------------------------------------------------------------


def test_a_confirmed_cleanup_deletes_the_previewed_backups_and_records_each_and_the_summary(app, env):
    made = old_set(env, 7)
    w = window_for(env)
    try:
        w._tabs.setCurrentIndex(PAGE_BACKUP)
        review(app, w)
        finish(app, w)
        assert backup_names(env.dest) == set(made[:3])
        log = retention_events(env)
        deleted = [e for e in log if e.event == A.EV_BACKUP_DELETED]
        assert sorted(e.detail for e in deleted) == sorted(made[3:])
        assert all(e.outcome == A.OUTCOME_COMPLETED and e.message.startswith("Permanently deleted the backup ") for e in deleted)
        summary = [e for e in log if e.event == A.EV_CLEANUP_FINISHED]
        assert len(summary) == 1 and summary[0].outcome == A.OUTCOME_COMPLETED and "Deleted 4 backups, permanently" in summary[0].message
        assert log[-1].event == A.EV_CLEANUP_FINISHED  # the summary is last
        assert w._backup_view.cleanup_result_title() == "Cleanup finished"
        assert "permanently" in w._backup_view._cleanup_text.text()
        w._backup_view.hide_cleanup_result()
        assert w._backup_view.cleanup_result_title() == ""
        assert w._cleanup_thread is None and not w._busy() and w._startup_locks.holds() == {"gate": None, "presence": "shared"}
    finally:
        w.close()


def test_cancelling_the_dialog_or_not_ticking_the_box_deletes_nothing_and_records_nothing(app, env):
    made = old_set(env, 7)
    w = window_for(env)
    try:
        review(app, w, accept=False)
        review(app, w, tick=False)
        pump(app, lambda: w._cleanup_thread is None)
        assert backup_names(env.dest) == set(made) and not retention_events(env) and "Nothing was deleted" in w._status.text()
    finally:
        w.close()


def test_the_window_is_busy_and_closing_waits_while_a_cleanup_runs(app, env, monkeypatch):
    made = old_set(env, 7)
    inside, release = threading.Event(), threading.Event()
    real = retention.run_cleanup

    def gated(*args, **kwargs):
        def hook(point):
            if point == "planned":
                inside.set()
                assert release.wait(20)
        return real(*args, hook=hook, **kwargs)

    monkeypatch.setattr(retention, "run_cleanup", gated)
    w = window_for(env)
    try:
        w._tabs.setCurrentIndex(PAGE_BACKUP)
        review(app, w)
        pump(app, lambda: inside.is_set())
        assert w._busy() and w._cleanup_thread is not None
        view = w._backup_view
        assert not view._cleanup_button.isEnabled() and not view._backup_button.isEnabled() and not view._restore_button.isEnabled()
        w._on_cleanup_requested()  # not started twice
        w._start_backup(automatic=False)
        assert backup.scan_folder(env.dest, backup.DESTINATION_KINDS).backups.__len__() == 7
        w.close()  # never closed in the middle of a deletion
        assert w.isVisible() and w._close_after_cleanup and "Closing" in w._status.text()
        release.set()
        pump(app, lambda: not w.isVisible())
        # closing asks the cleanup to stop; it does so between backups, here before the first one, so nothing was deleted
        assert backup_names(env.dest) == set(made)
        assert [e.outcome for e in retention_events(env) if e.event == A.EV_CLEANUP_FINISHED] == [A.OUTCOME_CANCELLED]
    finally:
        release.set()
        w.close()


def test_cancel_stops_between_backups_and_reports_the_partial_result(app, env, monkeypatch):
    made = old_set(env, 8)
    real = retention.run_cleanup

    def with_hook(*args, **kwargs):
        def hook(point):
            if point.startswith("before:"):
                w._cancel_hashing()  # the user presses Cancel while the first backup is being deleted

        return real(*args, hook=hook, **kwargs)

    monkeypatch.setattr(retention, "run_cleanup", with_hook)
    w = window_for(env)
    try:
        review(app, w)
        finish(app, w)
        assert len(backup_names(env.dest)) == 7 and made[7] not in backup_names(env.dest)
        summary = [e for e in retention_events(env) if e.event == A.EV_CLEANUP_FINISHED][0]
        assert summary.outcome == A.OUTCOME_CANCELLED and "Cancelled after deleting 1 backup" in summary.message
        assert w._backup_view.cleanup_result_title() == "Cleanup cancelled"
        assert len([e for e in retention_events(env) if e.event == A.EV_BACKUP_DELETED]) == 1
    finally:
        w.close()


def test_a_second_running_window_refuses_the_cleanup_and_nothing_is_deleted(app, env):
    made = old_set(env, 7)
    w = window_for(env)
    other = started_locks(env.data)  # another Hash-Helper is running
    try:
        review(app, w)
        finish(app, w)
        assert backup_names(env.dest) == set(made)
        assert w._backup_view.cleanup_result_title() == "Cleanup did not run" and "another Hash-Helper" in w._backup_view._cleanup_text.text()
        log = retention_events(env)
        assert [e.event for e in log] == [A.EV_CLEANUP_FINISHED] and log[0].outcome == A.OUTCOME_FAILED and log[0].detail == "another_running"
        assert w._startup_locks.holds() == {"gate": None, "presence": "shared"}
    finally:
        other.close()
        w.close()


def test_a_window_without_the_start_up_locks_cannot_clean_up(app, env):
    made = old_set(env, 7)
    w = window_for(env, locks=False)
    try:
        review(app, w)
        finish(app, w)
        assert backup_names(env.dest) == set(made) and w._backup_view.cleanup_result_title() == "Cleanup did not run"
    finally:
        w.close()


def test_a_restore_request_made_after_the_preview_stops_the_cleanup_before_it_deletes(app, env):
    made = old_set(env, 7)
    w = window_for(env)
    try:
        def run(dialog):
            pump(app, lambda: dialog.state != STATE_PLANNING)
            finished_marker(env, made[0], restore.REQUESTED)  # a request appears while the preview is open
            dialog._confirm.setChecked(True)
            dialog.delete_button.click()
            return True

        w._run_cleanup_dialog = run
        w._on_cleanup_requested()
        finish(app, w)
        assert backup_names(env.dest) == set(made)
        assert w._backup_view.cleanup_result_title() == "Cleanup did not run"
        assert [e.detail for e in retention_events(env)] == ["restore_pending"]
    finally:
        w.close()


def test_a_failure_to_write_the_activity_log_never_changes_what_the_cleanup_did(app, env, monkeypatch):
    made = old_set(env, 7)
    w = window_for(env)
    try:
        monkeypatch.setattr(env.store, "record_activity", lambda entry: (_ for _ in ()).throw(OSError("disk full")))
        review(app, w)
        finish(app, w)
        pump(app, lambda: w._activity_unrecorded >= 5)
        assert backup_names(env.dest) == set(made[:3])  # the deletions stand
        assert w._backup_view.cleanup_result_title() == "Cleanup finished"
        assert not retention_events(env)
    finally:
        w.close()


def test_the_event_catalogue_knows_the_two_retention_events():
    assert A.EV_BACKUP_DELETED == "retention.backup_deleted" and A.EV_CLEANUP_FINISHED == "retention.cleanup_finished"
    assert {A.EV_BACKUP_DELETED, A.EV_CLEANUP_FINISHED} <= set(A.EVENTS) and A.CATEGORY_RETENTION in A.CATEGORIES
    from hash_helper.activity_view import event_text

    assert event_text(A.EV_BACKUP_DELETED) == "Backup deleted" and event_text(A.EV_CLEANUP_FINISHED) == "Cleanup finished"


def test_nothing_in_the_automatic_backup_path_triggers_a_cleanup(app, env):
    made = old_set(env, 8)
    env.settings.update(auto_backup_enabled=True, auto_backup_interval_days=1)
    w = window_for(env)
    try:
        pump(app, lambda: w._auto_started)
        pump(app, lambda: not w._busy() and w._backup_cancel is None)
        assert set(made) <= backup_names(env.dest) and w._cleanup_thread is None
        assert not [e for e in entries(env) if e.category == A.CATEGORY_RETENTION]
    finally:
        w.close()
