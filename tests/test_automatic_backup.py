"""Automatic backups (U10c-1): the ``automatic`` kind, the due-date rule, the start-up scheduling and its safe skips, the Activity
Log and the Backup page status, and the Settings card.

Synthetic data, disposable databases and temporary directories only. Nothing here deletes a backup or tests retention:
automatic scheduling never deletes anything."""

import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication

from db_support import pump
from restore_support import make_env, sha
from hash_helper import activity as A
from hash_helper import autobackup, backup, dbthread, restore
from hash_helper.autobackup import (
    ACTION_NOT_DUE, ACTION_OFF, ACTION_RUN, ACTION_SKIP, SKIP_BUSY, SKIP_NO_DESTINATION, SKIP_UNAVAILABLE, assess)
from hash_helper.dbcommands import RecordActivity
from hash_helper.dbthread import ExecutorHooks, InlineDatabase
from hash_helper.main_window import PAGE_BACKUP, PAGE_SETTINGS, MainWindow
from hash_helper.settings import Settings, SettingsStore, parse_settings
from hash_helper.storage import Store

DAY = timedelta(days=1)


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def env(tmp_path):
    db_path = tmp_path / "data" / "hash_helper.db"
    store = Store.open(db_path)
    settings = SettingsStore(tmp_path / "data" / "settings.json", database_path=db_path)
    dest = tmp_path / "backups"
    dest.mkdir()
    yield SimpleNamespace(db_path=db_path, store=store, settings=settings, dest=dest, tmp=tmp_path)
    store.close()


def on(dest, days=7, **more) -> Settings:
    return Settings(backup_destination=str(dest), auto_backup_enabled=True, auto_backup_interval_days=days, **more)


def make(env, kind=backup.KIND_AUTOMATIC, folder=None):
    result = backup.create_backup(env.store._conn, Path(folder or env.dest), kind)
    assert result.state == backup.STATE_CREATED, result.reason
    return result


def when(result) -> datetime:
    return backup.storage_time(result.created_at)


def listing(folder):
    return {p.name: p.read_bytes() for p in Path(folder).iterdir() if p.is_file()}


# -- the automatic kind ------------------------------------------------------------------------------------------------------------


def test_an_automatic_backup_is_a_normal_validated_backup_with_its_own_name_and_kind(env):
    result = make(env)
    path = Path(result.path)
    assert backup.kind_of_name(path.name) == backup.KIND_AUTOMATIC and path.name.startswith("HashHelper-backup-automatic-")
    manifest = backup.read_manifest(path.with_name(backup.manifest_name(path.name)))
    assert manifest.kind == backup.KIND_AUTOMATIC and manifest.sha256 == result.sha256
    assert backup.validate_backup(path, backup.KIND_AUTOMATIC).valid  # the same validation as any other backup
    assert backup.validate_backup(path, backup.DESTINATION_KINDS).valid
    assert not backup.validate_backup(path, backup.KIND_MANUAL).valid  # a kind belongs where it was made


def test_the_destination_lists_manual_and_automatic_backups_each_with_its_own_kind(env):
    manual, automatic = make(env, backup.KIND_MANUAL), make(env)
    scan = backup.scan_folder(env.dest, backup.DESTINATION_KINDS)
    assert {e.name: e.kind for e in scan.backups} == {
        Path(manual.path).name: backup.KIND_MANUAL, Path(automatic.path).name: backup.KIND_AUTOMATIC}
    assert not scan.others
    strict = backup.scan_folder(env.dest, backup.KIND_MANUAL)  # an older caller that expects only manual backups
    assert [e.name for e in strict.backups] == [Path(manual.path).name]
    assert [e.name for e in strict.others] == [Path(automatic.path).name]


def test_an_automatic_backup_is_never_accepted_in_a_safety_folder_and_near_misses_are_not_backups(env, tmp_path):
    made = make(env)
    safety = tmp_path / "safety"
    safety.mkdir()
    for name in (Path(made.path).name, backup.manifest_name(Path(made.path).name)):
        (safety / name).write_bytes((env.dest / name).read_bytes())
    scan = backup.scan_folder(safety, backup.KIND_PRE_MIGRATION)
    assert not scan.backups and scan.others
    assert backup.kind_of_name("HashHelper-backup-automatics-20260101T000000Z-0123abcd.sqlite") is None
    assert backup.kind_of_name("HashHelper-backup-Automatic-20260101T000000Z-0123abcd.sqlite") is None


def test_an_automatic_backup_can_be_requested_previewed_and_restored_like_any_other(tmp_path):
    env = make_env(tmp_path)
    store = Store.open(env.db)
    made = backup.create_backup(store._conn, env.dest, backup.KIND_AUTOMATIC)
    store.close()
    assert made.state == backup.STATE_CREATED
    marker = restore.request_restore(env.data, made.path, backup.KIND_AUTOMATIC)
    assert marker.kind == backup.KIND_AUTOMATIC
    outcome = restore.apply_pending(env.data, env.db)
    assert outcome.kind == restore.OUT_APPLIED_NOW and sha(env.db) == made.sha256


def test_existing_manual_manifests_and_backups_are_unchanged_by_the_new_kind(env):
    manual = make(env, backup.KIND_MANUAL)
    path = Path(manual.path)
    assert backup.validate_backup(path, backup.KIND_MANUAL).valid
    document = json.loads(path.with_name(backup.manifest_name(path.name)).read_text(encoding="utf-8"))
    assert document["kind"] == "manual" and backup.read_manifest(path.with_name(backup.manifest_name(path.name))).kind == "manual"


# -- the settings --------------------------------------------------------------------------------------------------------------------


def test_automatic_backups_are_off_by_default_with_a_seven_day_interval():
    assert Settings().auto_backup_enabled is False and Settings().auto_backup_interval_days == 7


@pytest.mark.parametrize("days, expected", [(1, 1), (90, 90), (7, 7), (0, 7), (91, 7), (-3, 7), ("7", 7), (3.5, 7), (True, 7), (None, 7)])
def test_the_interval_is_a_whole_number_of_days_from_one_to_ninety(days, expected):
    assert parse_settings({"auto_backup_interval_days": days}).auto_backup_interval_days == expected


@pytest.mark.parametrize("value, expected", [(True, True), (False, False), (1, False), ("yes", False), (None, False)])
def test_only_a_real_boolean_turns_automatic_backups_on(value, expected):
    assert parse_settings({"auto_backup_enabled": value}).auto_backup_enabled is expected


def test_the_settings_are_written_and_read_back(tmp_path):
    path = tmp_path / "settings.json"
    store = SettingsStore(path)
    assert store.update(auto_backup_enabled=True, auto_backup_interval_days=30)
    again = SettingsStore(path)
    again.load()
    assert again.settings.auto_backup_enabled is True and again.settings.auto_backup_interval_days == 30


# -- is one due? ------------------------------------------------------------------------------------------------------------------


def test_off_means_nothing_is_even_looked_at(env):
    assert assess(Settings(backup_destination=str(env.dest))).action == ACTION_OFF
    assert assess(Settings(backup_destination=str(env.dest.parent / "nowhere"))).action == ACTION_OFF


def test_a_missing_or_unavailable_destination_is_a_skip_with_a_reason(env, tmp_path):
    assert assess(Settings(auto_backup_enabled=True)) == autobackup.Assessment(ACTION_SKIP, SKIP_NO_DESTINATION)
    assert assess(on(tmp_path / "gone")).reason == SKIP_UNAVAILABLE
    afile = tmp_path / "afile"
    afile.write_text("x")
    assert assess(on(afile)).reason == SKIP_UNAVAILABLE and afile.read_text() == "x"


def test_with_no_automatic_backup_one_is_due_and_after_it_the_next_is_due_one_interval_later(env):
    first = assess(on(env.dest))
    assert first.action == ACTION_RUN and first.last_created_at is None and first.due_at is None
    made = make(env)
    now = when(made)
    after = assess(on(env.dest, 7), now=now + 3 * DAY)
    assert after.action == ACTION_NOT_DUE and after.last_created_at == made.created_at
    assert backup.storage_time(after.due_at) == now + 7 * DAY


def test_the_interval_boundary_is_exact(env):
    made = make(env)
    now = when(made)
    assert assess(on(env.dest, 7), now=now + 7 * DAY - timedelta(seconds=1)).action == ACTION_NOT_DUE
    assert assess(on(env.dest, 7), now=now + 7 * DAY).action == ACTION_RUN
    assert assess(on(env.dest, 1), now=now + DAY).action == ACTION_RUN
    assert assess(on(env.dest, 90), now=now + 89 * DAY).action == ACTION_NOT_DUE


def test_a_manual_backup_never_counts(env):
    make(env, backup.KIND_MANUAL)
    assert assess(on(env.dest)).action == ACTION_RUN


def test_a_cancelled_or_failed_attempt_publishes_nothing_so_it_cannot_reset_the_interval(env):
    cancel = threading.Event()
    cancel.set()
    cancelled = backup.create_backup(env.store._conn, env.dest, backup.KIND_AUTOMATIC, cancel=cancel)
    assert cancelled.state == backup.STATE_CANCELLED and not listing(env.dest)
    failed = backup.create_backup(env.store._conn, env.dest / "missing", backup.KIND_AUTOMATIC)
    assert failed.state == backup.STATE_FAILED
    assert assess(on(env.dest)).action == ACTION_RUN
    old = make(env)
    later = when(old) + 10 * DAY
    assert assess(on(env.dest), now=later).action == ACTION_RUN
    backup.create_backup(env.store._conn, env.dest / "missing", backup.KIND_AUTOMATIC)  # a failure after it changes nothing
    assert assess(on(env.dest), now=later).last_created_at == old.created_at


def test_a_moved_or_deleted_backup_makes_another_due_and_only_the_configured_destination_counts(env, tmp_path):
    made = make(env)
    assert assess(on(env.dest)).action == ACTION_NOT_DUE
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    assert assess(on(elsewhere)).action == ACTION_RUN  # another destination has no automatic backup
    for name in list(listing(env.dest)):
        (env.dest / name).replace(elsewhere / name)  # moved away (a test of the rule, not of the application)
    assert assess(on(env.dest)).action == ACTION_RUN
    assert assess(on(elsewhere)).action == ACTION_NOT_DUE


def test_a_backup_that_does_not_validate_does_not_count_and_another_valid_one_does(env):
    good, bad = make(env), make(env)
    data = bytearray(Path(bad.path).read_bytes())
    data[len(data) // 2] ^= 0xFF  # damage one of them
    Path(bad.path).write_bytes(bytes(data))
    assert not backup.validate_backup(Path(bad.path), backup.KIND_AUTOMATIC).valid
    result = assess(on(env.dest), now=when(good) + DAY)
    assert result.action == ACTION_NOT_DUE and result.last_created_at == good.created_at
    Path(good.path).write_bytes(b"not a database at all")  # now neither is valid
    assert assess(on(env.dest), now=when(good) + DAY).action == ACTION_RUN


def test_a_damaged_only_backup_means_one_is_due(env):
    made = make(env)
    Path(made.path).write_bytes(b"x" * 100)
    result = assess(on(env.dest), now=when(made) + DAY)
    assert result.action == ACTION_RUN and result.last_created_at is None


def test_a_backup_dated_in_the_future_is_ignored(env):
    made = make(env)
    result = assess(on(env.dest), now=when(made) - timedelta(hours=1))
    assert result.action == ACTION_RUN and result.last_created_at is None


def test_deciding_only_reads_the_destination(env):
    make(env)
    make(env, backup.KIND_MANUAL)
    before = listing(env.dest)
    assess(on(env.dest))
    assess(on(env.dest), now=datetime.now(timezone.utc) + 30 * DAY)
    assert listing(env.dest) == before


def test_the_status_lines_say_what_is_true():
    stamp = lambda iso: f"<{iso}>"
    assert "Off" in autobackup.summary_lines(autobackup.Status(), when=stamp)[0]
    on_without = autobackup.summary_lines(autobackup.Status(enabled=True, interval_days=1), when=stamp)
    assert "1 day old" in on_without[0] and "needs a destination" in on_without[1]
    unchecked = autobackup.summary_lines(autobackup.Status(enabled=True, has_destination=True), when=stamp)
    assert "next start" in unchecked[1]
    none_found = autobackup.summary_lines(autobackup.Status(enabled=True, has_destination=True, checked=True), when=stamp)
    assert "one is due" in none_found[1]
    found = autobackup.summary_lines(autobackup.Status(
        enabled=True, has_destination=True, checked=True, last_created_at="A", due_at="B"), when=stamp)
    assert found[1:] == ["Last valid automatic backup: <A>.", "Next due: <B>."]


# -- start-up scheduling in the window -------------------------------------------------------------------------------------------------


def window_for(env, *, database=None, outcome=None):
    w = MainWindow(
        database=database or InlineDatabase(env.store), settings_store=env.settings, startup_outcome=outcome)
    w.show()
    return w


def enable(env, destination=True, days=7):
    env.settings.update(
        auto_backup_enabled=True, auto_backup_interval_days=days, backup_destination=str(env.dest) if destination else None)


def entries(env):
    return list(reversed(env.store.list_activity(1000)))


def events(env):
    return [e.event for e in entries(env)]


def settle(app, w):
    pump(app, lambda: w._auto_started and w._auto_assessment is not None or not w._settings_store.settings.auto_backup_enabled)
    pump(app, lambda: not w._busy() and w._backup_cancel is None)


def autos(env):
    return [e for e in backup.scan_folder(env.dest, backup.DESTINATION_KINDS).backups if e.kind == backup.KIND_AUTOMATIC]


def test_with_automatic_backups_off_a_start_makes_nothing_and_records_nothing(app, env):
    w = window_for(env)
    try:
        pump(app, lambda: w._auto_started)
        pump(app, lambda: not w._busy())
        assert not listing(env.dest) and not [e for e in events(env) if e.startswith("backup.")]
        assert w._auto_assessment is None
    finally:
        w.close()


def test_a_due_automatic_backup_is_made_at_start_up_validated_and_logged(app, env):
    enable(env)
    w = window_for(env)
    try:
        settle(app, w)
        pump(app, lambda: A.EV_BACKUP_CREATED in events(env))
        found = autos(env)
        assert len(found) == 1 and len(listing(env.dest)) == 2
        assert backup.validate_backup(env.dest / found[0].name, backup.KIND_AUTOMATIC).valid
        entry = next(e for e in entries(env) if e.event == A.EV_BACKUP_CREATED)
        assert entry.message.startswith("Created an automatic backup") and entry.detail == found[0].name
        assert "Automatic backup created" in w._status.text()
        status = w._backup_view.auto_status()
        assert status.enabled and status.notice and "created" in status.notice and status.notice_level == "info"
        assert status.last_created_at == found[0].created_at
    finally:
        w.close()


def test_the_next_start_inside_the_interval_makes_nothing_more(app, env):
    enable(env)
    w = window_for(env)
    try:
        settle(app, w)
        pump(app, lambda: A.EV_BACKUP_CREATED in events(env))
    finally:
        w.close()
    before = listing(env.dest)
    w2 = window_for(env)
    try:
        pump(app, lambda: w2._auto_assessment is not None)
        pump(app, lambda: not w2._busy())
        assert w2._auto_assessment.action == ACTION_NOT_DUE and listing(env.dest) == before
        status = w2._backup_view.auto_status()
        assert status.checked and status.due_at and status.notice is None
    finally:
        w2.close()


def test_an_unavailable_destination_skips_logs_and_shows_a_notice_without_a_picker_or_fallback(app, env, monkeypatch, tmp_path):
    from PySide6.QtWidgets import QFileDialog

    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: pytest.fail("a folder picker was opened"))
    env.settings.update(auto_backup_enabled=True, backup_destination=str(tmp_path / "gone"))
    created = set(p.name for p in tmp_path.rglob("*"))
    w = window_for(env)
    try:
        pump(app, lambda: A.EV_AUTOMATIC_SKIPPED in events(env))
        entry = next(e for e in entries(env) if e.event == A.EV_AUTOMATIC_SKIPPED)
        assert entry.outcome == A.OUTCOME_FAILED and entry.detail == SKIP_UNAVAILABLE and "skipped" in entry.message
        assert A.EV_BACKUP_CREATED not in events(env) and A.EV_BACKUP_FAILED not in events(env)
        status = w._backup_view.auto_status()
        assert status.notice_level == "warning" and "skipped" in status.notice and "not available" in status.notice
        assert not (tmp_path / "gone").exists() and set(p.name for p in tmp_path.rglob("*")) - created <= {"settings.json"}
        assert w._backup_cancel is None
    finally:
        w.close()


def test_a_skipped_attempt_does_not_reset_the_interval(app, env, tmp_path):
    old = make(env)
    env.settings.update(auto_backup_enabled=True, backup_destination=str(env.dest), auto_backup_interval_days=1)
    w = window_for(env)
    try:
        pump(app, lambda: w._auto_assessment is not None)
        assert w._auto_assessment.action == ACTION_NOT_DUE  # made just now: not due yet
    finally:
        w.close()
    later = when(old) + 5 * DAY
    assert assess(env.settings.settings, now=later).action == ACTION_RUN
    skipped = Settings(auto_backup_enabled=True, backup_destination=str(tmp_path / "gone"), auto_backup_interval_days=1)
    assert assess(skipped, now=later).action == ACTION_SKIP
    assert assess(env.settings.settings, now=later).last_created_at == old.created_at  # still counted from the last success


def test_another_operation_running_skips_the_attempt_and_never_queues_a_competing_backup(app, env):
    w = window_for(env)
    try:
        pump(app, lambda: w._auto_started)
        enable(env)
        w._busy = lambda: True  # something else (a verification, a scan, a backup) is running
        w._on_auto_assessed(autobackup.Assessment(ACTION_RUN))
        pump(app, lambda: A.EV_AUTOMATIC_SKIPPED in events(env))
        entry = next(e for e in entries(env) if e.event == A.EV_AUTOMATIC_SKIPPED)
        assert entry.detail == SKIP_BUSY and "another operation" in entry.message
        assert w._backup_cancel is None and not listing(env.dest)
        assert "next start" in w._backup_view.auto_status().notice
    finally:
        w.close()


def test_an_automatic_backup_does_not_start_while_a_manual_one_is_running(app, env):
    w = window_for(env)
    try:
        pump(app, lambda: w._auto_started)
        enable(env)
        w._backup_view.set_destination(str(env.dest))
        w._backup_cancel = threading.Event()
        w._db_ops = 1  # a backup the user started is still being answered
        w._on_auto_assessed(autobackup.Assessment(ACTION_RUN))
        assert not listing(env.dest)
        w._db_ops = 0
        w._backup_cancel = None
    finally:
        w.close()


def pending_marker(env, state=None):
    manual = make(env, backup.KIND_MANUAL)
    marker = restore.request_restore(env.db_path.parent, manual.path, backup.KIND_MANUAL)
    if state is not None:
        restore.write_marker(env.db_path.parent, restore.replace(marker, state=state, outcome_code="live_matches_neither"))
    return manual


def test_a_pending_restore_stops_automatic_backups_without_a_log_entry(app, env):
    pending_marker(env)
    before = listing(env.dest)
    enable(env)
    w = window_for(env)
    try:
        pump(app, lambda: w._auto_started)
        pump(app, lambda: w._backup_view.auto_status().notice is not None)
        assert "restore" in w._backup_view.auto_status().notice
        assert listing(env.dest) == before and not [e for e in events(env) if e.startswith("backup.")]
        assert w._auto_assessment is None  # not even looked at
    finally:
        w.close()


def test_an_uncertain_or_unreadable_restore_marker_also_stops_automatic_backups(app, env):
    pending_marker(env, restore.UNCERTAIN)
    before = listing(env.dest)
    enable(env)
    w = window_for(env)
    try:
        pump(app, lambda: w._backup_view.auto_status().notice is not None)
        assert listing(env.dest) == before
    finally:
        w.close()
    restore.marker_path(env.db_path.parent).write_bytes(b"{nope")
    w2 = window_for(env)
    try:
        pump(app, lambda: w2._backup_view.auto_status().notice is not None)
        assert listing(env.dest) == before
    finally:
        w2.close()


def test_a_deferred_restore_start_stops_automatic_backups(app, env):
    enable(env)
    outcome = restore.RestoreOutcome(restore.OUT_DEFERRED)
    w = window_for(env, outcome=outcome)
    try:
        pump(app, lambda: w._backup_view.auto_status().notice is not None)
        assert not listing(env.dest) and w._auto_assessment is None
    finally:
        w.close()


def test_a_finished_restore_result_does_not_stop_automatic_backups(app, env):
    pending_marker(env)
    marker = restore.read_marker(env.db_path.parent).marker
    restore.write_marker(env.db_path.parent, restore.replace(marker, state=restore.NOT_APPLIED, outcome_code="cancelled"))
    enable(env)
    w = window_for(env)
    try:
        settle(app, w)
        pump(app, lambda: A.EV_BACKUP_CREATED in events(env))
        assert len(autos(env)) == 1
    finally:
        w.close()


def test_a_failed_automatic_backup_is_a_failed_backup_that_publishes_nothing_and_keeps_the_interval(app, env, monkeypatch):
    real = backup.create_backup
    monkeypatch.setattr(
        backup, "create_backup", lambda *a, **k: backup.BackupResult(backup.STATE_FAILED, reason="the disk is full"))
    enable(env)
    w = window_for(env)
    try:
        settle(app, w)
        pump(app, lambda: A.EV_BACKUP_FAILED in events(env))
        entry = next(e for e in entries(env) if e.event == A.EV_BACKUP_FAILED)
        assert entry.message.startswith("An automatic backup could not be created") and "disk is full" in entry.message
        status = w._backup_view.auto_status()
        assert status.notice_level == "error" and "interval was not reset" in status.notice
        assert not listing(env.dest) and A.EV_AUTOMATIC_SKIPPED not in events(env)
    finally:
        w.close()
    monkeypatch.setattr(backup, "create_backup", real)
    assert assess(env.settings.settings).action == ACTION_RUN


def test_a_cancelled_automatic_backup_publishes_nothing(app, env, monkeypatch):
    monkeypatch.setattr(
        backup, "create_backup", lambda *a, **k: backup.BackupResult(backup.STATE_CANCELLED, reason="cancelled"))
    enable(env)
    w = window_for(env)
    try:
        settle(app, w)
        pump(app, lambda: A.EV_BACKUP_CANCELLED in events(env))
        assert not listing(env.dest) and "interval was not reset" in w._backup_view.auto_status().notice
    finally:
        w.close()


def test_a_failure_to_log_never_turns_a_successful_automatic_backup_into_a_failure(app, env):
    def refuse(command):
        if isinstance(command, RecordActivity):
            raise dbthread.StorageError("log is full")

    enable(env)
    w = window_for(env, database=InlineDatabase(env.store, hooks=ExecutorHooks(before=refuse)))
    try:
        settle(app, w)
        pump(app, lambda: w._activity_unrecorded == 1)
        assert len(autos(env)) == 1 and "Automatic backup created" in w._status.text()
        status = w._backup_view.auto_status()
        assert status.notice_level == "info" and "created" in status.notice
        assert backup.validate_backup(env.dest / autos(env)[0].name, backup.KIND_AUTOMATIC).valid
    finally:
        w.close()


def test_automatic_scheduling_never_deletes_anything(app, env):
    for _ in range(3):
        make(env)
        make(env, backup.KIND_MANUAL)
    before = listing(env.dest)
    enable(env, days=1)
    w = window_for(env)
    try:
        pump(app, lambda: w._auto_assessment is not None)
        pump(app, lambda: not w._busy())
    finally:
        w.close()
    after = listing(env.dest)
    assert set(before) <= set(after) and all(after[name] == data for name, data in before.items())


def test_the_manual_backup_workflow_is_unchanged_and_lists_both_kinds_apart(app, env):
    w = window_for(env)
    try:
        view = w._backup_view
        view.set_destination(str(env.dest))
        w._tabs.setCurrentIndex(PAGE_BACKUP)
        pump(app, lambda: not view.is_busy())
        view._backup_button.click()
        pump(app, lambda: not w._busy() and w._backup_cancel is None)
        assert [e.kind for e in backup.scan_folder(env.dest, backup.DESTINATION_KINDS).backups] == [backup.KIND_MANUAL]
        make(env)
        view.refresh()
        pump(app, lambda: not view.is_busy())
        words = sorted(view._backups.table.item(r, 0).text() for r in range(view._backups.table.rowCount()))
        assert words == ["Automatic backup", "Backup"]
        names = {e.name: e.kind for e in view._backups.recognised}
        assert sorted(names.values()) == [backup.KIND_AUTOMATIC, backup.KIND_MANUAL]
        manual_entry = next(e for e in entries(env) if e.event == A.EV_BACKUP_CREATED)
        assert manual_entry.message.startswith("Created a backup, validated")
    finally:
        w.close()


def test_the_backup_page_status_card_follows_the_settings(app, env):
    w = window_for(env)
    try:
        view = w._backup_view
        assert not view.auto_status().enabled and "Off" in view._auto_lines.text()
        env.settings.update(auto_backup_enabled=True, backup_destination=str(env.dest), auto_backup_interval_days=14)
        w._on_settings_changed(env.settings.settings)
        status = view.auto_status()
        assert status.enabled and status.interval_days == 14 and "14 days" in view._auto_lines.text()
        assert "next start" in view._auto_lines.text()
    finally:
        w.close()


# -- the Settings card ------------------------------------------------------------------------------------------------------------------


def test_the_settings_page_turns_automatic_backups_on_and_sets_the_interval(app, env):
    w = window_for(env)
    try:
        page = w._settings_view
        assert not page.auto_checkbox.isChecked() and page.auto_interval.currentData() == 7
        page.auto_checkbox.setChecked(True)
        page.auto_interval.setCurrentIndex(page.auto_interval.findData(30))
        assert env.settings.settings.auto_backup_enabled is True and env.settings.settings.auto_backup_interval_days == 30
        document = json.loads(env.settings.path.read_text(encoding="utf-8"))
        assert document["auto_backup_enabled"] is True and document["auto_backup_interval_days"] == 30
        assert w._backup_view.auto_status().interval_days == 30
        # nothing starts now: it is considered at the next start only
        assert not listing(env.dest) and w._backup_cancel is None
    finally:
        w.close()


def test_an_interval_in_the_file_that_is_not_a_usual_choice_is_shown_as_it_is(app, env):
    env.settings.update(auto_backup_interval_days=5)
    w = window_for(env)
    try:
        page = w._settings_view
        assert page.auto_interval.currentData() == 5 and page.auto_interval.currentText() == "5 days"
    finally:
        w.close()


def test_a_stored_interval_that_is_not_a_usual_choice_is_preserved_when_the_switch_is_toggled(app, env):
    """The follow-up to the accepted U10c-1: toggling the switch must never replace a stored 5-day interval with a listed one."""
    env.settings.update(auto_backup_interval_days=5)
    w = window_for(env)
    try:
        page = w._settings_view
        assert page.auto_interval.currentData() == 5
        page.auto_checkbox.setChecked(True)
        assert env.settings.settings.auto_backup_enabled is True and env.settings.settings.auto_backup_interval_days == 5
        page.auto_checkbox.setChecked(False)
        assert env.settings.settings.auto_backup_enabled is False and env.settings.settings.auto_backup_interval_days == 5
        assert json.loads(env.settings.path.read_text(encoding="utf-8"))["auto_backup_interval_days"] == 5
        assert page.auto_interval.currentData() == 5 and page.auto_interval.currentText() == "5 days"
        assert [page.auto_interval.itemData(i) for i in range(page.auto_interval.count())] == [1, 2, 3, 5, 7, 14, 30, 60, 90]
    finally:
        w.close()


# -- on the real database thread -------------------------------------------------------------------------------------------------------


def test_on_the_real_database_thread_the_start_up_backup_is_made_validated_and_logged(app, tmp_path):
    from db_support import close_window, start_database

    db_path = tmp_path / "data" / "hash_helper.db"
    dest = tmp_path / "backups"
    dest.mkdir()
    settings = SettingsStore(tmp_path / "data" / "settings.json", database_path=db_path)
    settings.update(auto_backup_enabled=True, backup_destination=str(dest))
    database = start_database(db_path)
    w = MainWindow(database=database, settings_store=settings)
    w.show()
    try:
        pump(app, lambda: any(
            e.kind == backup.KIND_AUTOMATIC for e in backup.scan_folder(dest, backup.DESTINATION_KINDS).backups) and not w._busy())
        pump(app, lambda: w._backup_view.auto_status().notice is not None and "created" in w._backup_view.auto_status().notice)
        found = [e for e in backup.scan_folder(dest, backup.DESTINATION_KINDS).backups]
        assert len(found) == 1 and backup.validate_backup(dest / found[0].name, backup.KIND_AUTOMATIC).valid
    finally:
        close_window(app, w)
    check = Store.open(db_path)
    try:
        assert [e.event for e in check.list_activity(100)].count(A.EV_BACKUP_CREATED) == 1
    finally:
        check.close()
