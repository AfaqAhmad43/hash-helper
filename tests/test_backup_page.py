"""The Backup page and the backup operation in the window (U10a): both kinds listed apart, validation, exclusive operations,
cancellation (user and shutdown), the database thread's handling of ``CreateBackup``, and that nothing unexpected is written.

Synthetic data, disposable databases and temporary directories only."""

import os
import stat
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication

from db_support import close_window, pump, start_database, stop_database
from history_support import HISTORY_TABLES, full_dump
from test_history_view import build_every_kind
from hash_helper import activity as A
from hash_helper import backup, dbthread
from hash_helper.backup_view import LOC_DESTINATION, LOC_SAFETY, TYPE_WORDS
from hash_helper.dbcommands import CreateBackup, ErrorKind, ListActivity, ListRegistered, ListRuns, RecordActivity
from hash_helper.dbthread import DbState, ExecutorHooks, InlineDatabase
from hash_helper.main_window import PAGE_ACTIVITY, PAGE_BACKUP, PAGE_SETTINGS, MainWindow
from hash_helper.settings import SettingsStore
from hash_helper.storage import Store


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def env(tmp_path):
    db_path = tmp_path / "data" / "hash_helper.db"
    store = Store.open(db_path)
    library = build_every_kind(store, tmp_path)
    settings = SettingsStore(tmp_path / "data" / "settings.json", database_path=db_path)
    dest = tmp_path / "backups"
    dest.mkdir()
    yield SimpleNamespace(db_path=db_path, store=store, settings=settings, dest=dest, tmp=tmp_path, library=library)
    store.close()


def safety(env):
    return env.db_path.parent / backup.SAFETY_FOLDER_NAME


def window_for(env, database=None):
    w = MainWindow(database=database or InlineDatabase(env.store), settings_store=env.settings)
    w.show()
    return w


def go(app, w, env, *, destination=True):
    if destination:
        w._backup_view.set_destination(str(env.dest))
    w._tabs.setCurrentIndex(PAGE_BACKUP)
    pump(app, lambda: not w._backup_view.is_busy())
    return w._backup_view


def snapshot(folder):
    return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in Path(folder).iterdir() if p.is_file()}


def entries(env):
    return list(reversed(env.store.list_activity(1000)))


def wait_idle(app, w):
    pump(app, lambda: not w._busy() and w._backup_cancel is None)


# -- the page ---------------------------------------------------------------------------------------------------------------------------


def test_backup_is_the_page_between_activity_and_settings(app, env):
    w = window_for(env)
    try:
        assert PAGE_BACKUP == PAGE_ACTIVITY + 1 and PAGE_SETTINGS == PAGE_BACKUP + 1
        assert w._tabs.tabText(PAGE_BACKUP) == "Backup" and w._tabs.widget(PAGE_BACKUP) is w._backup_view
        w._rail.button(PAGE_BACKUP).click()
        assert w._header.title() == "Backup"
    finally:
        w.close()


def test_without_a_destination_nothing_can_be_backed_up(app, env):
    w = window_for(env)
    try:
        view = go(app, w, env, destination=False)
        assert not view._backup_button.isEnabled() and "No destination" in view._destination_note.text()
        w.back_up_now()
        assert "Choose a backup destination" in w._status.text() and w._backup_cancel is None
    finally:
        w.close()


def test_the_destination_is_saved_in_the_settings_file_and_never_the_safety_folder(app, env):
    w = window_for(env)
    try:
        view = go(app, w, env)
        assert SettingsStore.for_database(env.db_path).settings.backup_destination == os.path.normpath(env.dest)
        view.set_destination(str(safety(env)))  # that folder belongs to the safety copies
        view.show()
        assert view._save_problem.isVisibleTo(view) and "safety copies" in view._save_problem.text()
        assert view.destination() == os.path.normpath(env.dest)  # unchanged
    finally:
        w.close()


def test_a_destination_on_the_same_drive_as_the_database_is_warned_about(app, env):
    w = window_for(env)
    try:
        view = go(app, w, env)
        view.show()
        assert view._same_drive.isVisibleTo(view) and "same drive" in view._same_drive._label.text()
    finally:
        w.close()


def test_backups_and_safety_copies_are_listed_apart_and_labelled(app, env):
    backup.create_backup(env.store._conn, env.dest, backup.KIND_MANUAL)
    backup.make_safety_copy(env.store._conn, safety(env))
    w = window_for(env)
    try:
        view = go(app, w, env)
        assert view._backups.table.rowCount() == 1 and view._safety.table.rowCount() == 1
        assert view._backups.table.item(0, 0).text() == TYPE_WORDS[LOC_DESTINATION] == "Backup"
        assert view._safety.table.item(0, 0).text() == TYPE_WORDS[LOC_SAFETY] == "Safety copy before upgrade"
        assert view._backups.table.item(0, 4).text() == "Not validated"  # discovery alone never claims a backup is valid
    finally:
        w.close()


def test_an_unavailable_destination_does_not_hide_or_block_the_safety_copies(app, env):
    backup.make_safety_copy(env.store._conn, safety(env))
    w = window_for(env)
    try:
        view = go(app, w, env)
        os.rmdir(env.dest)  # the destination goes away
        view.refresh()
        pump(app, lambda: not view.is_busy())
        view.show()
        assert view._backups.notice.isVisibleTo(view) and "not available" in view._backups.notice.text()
        assert view._safety.table.rowCount() == 1
        view._safety.table.selectRow(0)
        assert view._validate_button.isEnabled()
        view.validate_selected()
        pump(app, lambda: not view.is_busy())
        assert view._safety.table.item(0, 4).text() == "Valid" and "ntact and consistent" in view._outcome.text()
    finally:
        w.close()


def test_incomplete_orphaned_and_malformed_entries_are_shown_inertly_with_the_reason(app, env):
    backup.create_backup(env.store._conn, env.dest, backup.KIND_MANUAL)
    (env.dest / "HashHelper-backup-manual-20250101T000000Z-11111111.sqlite").write_bytes(b"x")
    bad = "HashHelper-backup-manual-20250101T000000Z-22222222.sqlite"
    (env.dest / bad).write_bytes(b"x")
    (env.dest / (bad + ".manifest.json")).write_bytes(b'{"file": "<b>hostile</b>"}')
    (env.dest / "notes.txt").write_text("unrelated")
    before = snapshot(env.dest)
    w = window_for(env)
    try:
        view = go(app, w, env)
        view.show()
        assert view._backups.table.rowCount() == 1 and view._backups.others.rowCount() == 2
        assert view._backups.others_heading.isVisibleTo(view)
        words = {view._backups.others.item(r, 1).text() for r in range(2)}
        assert words == {"Incomplete", "Unrecognised"}
        text = " ".join(view._backups.others.item(r, c).text() for r in range(2) for c in (0, 2))
        assert "hostile" not in text and "notes.txt" not in text  # manifest content is never shown; unrelated files are ignored
        view._backups.others.selectRow(0)
        assert not view._validate_button.isEnabled()  # nothing can be done with a file that is not a valid backup
        assert "Not a valid backup" in view._facts.text()
    finally:
        w.close()
    assert snapshot(env.dest) == before  # opening the page wrote, replaced and removed nothing


# -- validating through the page -------------------------------------------------------------------------------------------------------------


def test_validate_checks_the_selected_backup_records_it_and_changes_nothing(app, env):
    backup.create_backup(env.store._conn, env.dest, backup.KIND_MANUAL)
    w = window_for(env)
    try:
        view = go(app, w, env)
        before = snapshot(env.dest)
        view._backups.table.selectRow(0)
        view.validate_selected()
        assert view.is_busy() and w._busy()  # an exclusive operation while it runs
        pump(app, lambda: not view.is_busy())
        assert view._backups.table.item(0, 4).text() == "Valid" and "ntact and consistent" in view._outcome.text()
        assert "authentic" not in view._outcome.text()  # it never claims more than it checked
        pump(app, lambda: any(e.event == A.EV_BACKUP_VALIDATED for e in entries(env)))
    finally:
        w.close()
    assert snapshot(env.dest) == before


def test_a_damaged_backup_is_reported_invalid_and_left_exactly_as_it_is(app, env):
    result = backup.create_backup(env.store._conn, env.dest, backup.KIND_MANUAL)
    data = bytearray(Path(result.path).read_bytes())
    data[len(data) // 2] ^= 0xFF
    Path(result.path).write_bytes(bytes(data))
    before = snapshot(env.dest)
    w = window_for(env)
    try:
        view = go(app, w, env)
        view._backups.table.selectRow(0)
        view.validate_selected()
        pump(app, lambda: not view.is_busy())
        assert view._backups.table.item(0, 4).text() == "Invalid" and "SHA-256" in view._outcome.text()
        pump(app, lambda: any(e.event == A.EV_BACKUP_INVALID for e in entries(env)))
        assert "found a problem" in w._status.text()
    finally:
        w.close()
    assert snapshot(env.dest) == before  # a failed validation never edits, repairs or removes anything


def test_an_older_schema_safety_copy_is_valid_and_not_mistaken_for_the_current_schema(app, env, tmp_path):
    from test_backup import make_v4

    old = tmp_path / "old" / "hash_helper.db"
    old.parent.mkdir()
    Store.open(old).close()
    make_v4(old)
    migrating = Store.open(old)  # a real upgrade: its safety copy lands in old/pre-migration-backups
    migrating.close()
    folder = old.parent / backup.SAFETY_FOLDER_NAME
    env.settings.database_path = old  # the page looks at that data folder's safety copies
    w = window_for(env)
    try:
        w._backup_view._safety_folder = folder
        w._backup_view.refresh()
        pump(app, lambda: not w._backup_view.is_busy())
        view = w._backup_view
        view._safety.table.selectRow(0)
        view.validate_selected()
        pump(app, lambda: not view.is_busy())
        assert view._safety.table.item(0, 4).text() == "Valid · older schema"
        assert "older schema" in view._outcome.text() and "not the current schema" in view._outcome.text()
    finally:
        w.close()


# -- making a backup in the window -----------------------------------------------------------------------------------------------------------


def test_back_up_now_makes_a_validated_published_backup_and_logs_it(app, env):
    files = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in (Path(r.path) for r, _ in env.library.values())}
    tables = ["registered_files", "baselines", *HISTORY_TABLES]
    before = full_dump(env.db_path, tables)["rows"]
    w = window_for(env)
    try:
        view = go(app, w, env)
        assert view._backup_button.isEnabled()
        view._backup_button.click()
        wait_idle(app, w)
        assert "Backup created" in w._status.text() and "manifest was published last" in w._status.text()
        names = sorted(p.name for p in env.dest.iterdir())
        assert len(names) == 2 and names[1] == names[0] + ".manifest.json"
        assert backup.validate_backup(env.dest / names[0], backup.KIND_MANUAL).valid
        pump(app, lambda: view._backups.table.rowCount() == 1)
        (entry,) = [e for e in entries(env) if e.category == A.CATEGORY_BACKUP]
        assert (entry.event, entry.outcome) == (A.EV_BACKUP_CREATED, A.OUTCOME_COMPLETED) and names[0] in entry.message
        assert w._progress.value() == 0 and not w._busy()
    finally:
        w.close()
    assert full_dump(env.db_path, tables)["rows"] == before  # records, baselines and history: untouched by a backup
    assert all((p.read_bytes(), p.stat().st_mtime_ns) == state for p, state in files.items())  # and so are the files


def test_a_backup_to_an_unavailable_destination_fails_cleanly_and_is_logged(app, env):
    w = window_for(env)
    try:
        view = go(app, w, env)
        os.rmdir(env.dest)
        view._backup_button.click()
        wait_idle(app, w)
        assert "could not be created" in w._status.text() and "Nothing was published" in w._status.text()
        pump(app, lambda: any(e.event == A.EV_BACKUP_FAILED for e in entries(env)))
        assert not w._busy()
    finally:
        w.close()


def test_a_failure_to_log_a_backup_never_affects_the_backup(app, env, monkeypatch):
    def refuse(command):
        if isinstance(command, RecordActivity):
            raise dbthread.StorageError("log is full")

    w = MainWindow(database=InlineDatabase(env.store, hooks=ExecutorHooks(before=refuse)), settings_store=env.settings)
    w.show()
    try:
        view = go(app, w, env)
        view._backup_button.click()
        wait_idle(app, w)
        assert "Backup created" in w._status.text() and len([p for p in env.dest.iterdir()]) == 2
        pump(app, lambda: w._activity_unrecorded == 1)
    finally:
        w.close()


def test_a_backup_and_a_validation_are_exclusive_operations(app, env, monkeypatch):
    result = backup.create_backup(env.store._conn, env.dest, backup.KIND_MANUAL)
    started, release = threading.Event(), threading.Event()

    def slow(path, kind, cancel=None):
        started.set()
        while not release.is_set() and not (cancel and cancel.is_set()):
            release.wait(0.01)
        if cancel is not None and cancel.is_set():
            raise backup.BackupCancelled()
        return backup.ValidationResult(True, None, 6, backup.COMPAT_CURRENT)

    monkeypatch.setattr(backup, "validate_backup", slow)
    w = window_for(env)
    try:
        view = go(app, w, env)
        view._backups.table.selectRow(0)
        view.validate_selected()
        assert started.wait(5) and w._busy()
        assert not w._select_button.isEnabled() and not w._discover_button.isEnabled()
        assert not view._backup_button.isEnabled() and not view._validate_button.isEnabled()
        w.back_up_now()  # refused while another operation runs
        assert w._backup_cancel is None
        w._cancel_button.click()  # Cancel stops the validation
        pump(app, lambda: not view.is_busy())
        assert view._backups.table.item(0, 4).text() == "Not validated" and "validation cancelled" in w._status.text().lower()
        assert not w._busy() and w._select_button.isEnabled() and view._backup_button.isEnabled()
    finally:
        release.set()
        w.close()
    assert os.path.exists(result.path)


def test_other_operations_cannot_start_while_a_backup_runs(app, env):
    gate_entered, gate_release = threading.Event(), threading.Event()

    def gate(command):
        if isinstance(command, CreateBackup):
            gate_entered.set()
            assert gate_release.wait(20)

    database = start_database(env.db_path, hooks=ExecutorHooks(before=gate))
    w = window_for(env, database)
    try:
        view = go(app, w, env)
        w.back_up_now()
        assert gate_entered.wait(10) and w._busy()
        assert not w._select_button.isEnabled() and not w._discover_button.isEnabled() and not view._backup_button.isEnabled()
        assert w._cancel_button.isEnabled()
        w.back_up_now()  # a second backup is refused
        gate_release.set()
        pump(app, lambda: w._backup_cancel is None and not w._busy())
        assert len([p for p in env.dest.iterdir()]) == 2
    finally:
        gate_release.set()
        close_window(app, w)


# -- cancellation: the user, publication, and shutdown --------------------------------------------------------------------------------------------


def run_gated_backup(app, env, *, then, hooks_after=None):
    """Start a backup on a REAL database thread held at a gate; ``then(window)`` runs while it is held; then release it."""
    entered, release = threading.Event(), threading.Event()

    def before(command):
        if isinstance(command, CreateBackup):
            entered.set()
            assert release.wait(30)

    database = start_database(env.db_path, hooks=ExecutorHooks(before=before, after_execute=hooks_after))
    w = window_for(env, database)
    view = go(app, w, env)
    w.back_up_now()
    assert entered.wait(10)
    return database, w, view, then, release


def test_the_user_cancels_a_backup_through_the_signal_not_a_queued_command(app, env):
    database, w, view, then, release = run_gated_backup(app, env, then=None)
    try:
        w._cancel_hashing()  # sets the event directly: the backup has not even been looked at by the thread yet
        assert not w._cancel_button.isEnabled() and "Cancelling the backup" in w._status.text()
        release.set()
        pump(app, lambda: w._backup_cancel is None)
        assert "Backup cancelled" in w._status.text() and list(env.dest.iterdir()) == []
        pump(app, lambda: any(e.event == A.EV_BACKUP_CANCELLED for e in entries(env)) or database.pending == 0)
        reply = database.submit_and_wait(ListActivity(20))
        assert any(e.event == A.EV_BACKUP_CANCELLED for e in reply.value)
        assert database.state is DbState.RUNNING
    finally:
        release.set()
        close_window(app, w)


def test_a_cancellation_that_arrives_after_publication_leaves_a_valid_backup(app, env):
    def after(command, value):
        if isinstance(command, CreateBackup):
            command.cancel.set()  # the store call has returned: the backup is already published

    database, w, view, then, release = run_gated_backup(app, env, then=None, hooks_after=after)
    try:
        release.set()
        pump(app, lambda: w._backup_cancel is None)
        assert "Backup created" in w._status.text()
        (name,) = [p.name for p in env.dest.iterdir() if p.name.endswith(".sqlite")]
        assert backup.validate_backup(env.dest / name, backup.KIND_MANUAL).valid
    finally:
        release.set()
        close_window(app, w)


def test_shutdown_cancels_a_running_backup_and_waits_for_the_thread_without_forcing_it(app, env, monkeypatch):
    terminated = []
    monkeypatch.setattr(dbthread.QThread, "terminate", lambda self: terminated.append(True))
    database, w, view, then, release = run_gated_backup(app, env, then=None)
    w.close()  # sets the backup's cancel event first, then follows the controlled shutdown
    assert w._closing and w._backup_cancel is not None and w._backup_cancel.is_set()
    assert not w._db_stopped and w.isVisible()  # it waits: the database thread is still inside its command
    release.set()
    pump(app, lambda: w._db_stopped)
    pump(app, lambda: not w.isVisible() or True)
    assert database.state is DbState.STOPPED and terminated == []  # stopped cleanly, never terminated
    assert list(env.dest.iterdir()) == []  # no partial file, no backup, no manifest
    reader = Store.open(env.db_path)
    try:
        assert any(e.event == A.EV_BACKUP_CANCELLED for e in reader.list_activity(50))  # still recorded, best effort
    finally:
        reader.close()


def test_a_backup_waiting_in_the_queue_is_not_started_once_shutdown_has_begun(app, env):
    held, release = threading.Event(), threading.Event()

    def before(command):
        if isinstance(command, ListRegistered):
            held.set()
            assert release.wait(20)

    database = start_database(env.db_path, hooks=ExecutorHooks(before=before))
    try:
        replies = []
        database.submit(ListRegistered(), replies.append)
        assert held.wait(10)
        database.submit(CreateBackup(str(env.dest), threading.Event()), replies.append)  # queued behind the held command
        database.begin_shutdown()
        release.set()
        pump(app, lambda: len(replies) == 2)
        assert replies[1].error.kind is ErrorKind.SHUTDOWN and list(env.dest.iterdir()) == []
    finally:
        release.set()
        stop_database(app, database)


# -- the database thread and CreateBackup ---------------------------------------------------------------------------------------------------


def test_create_backup_is_answered_in_order_and_an_expected_failure_is_a_result(app, env):
    database = start_database(env.db_path)
    try:
        replies = []
        database.submit(CreateBackup(str(env.dest), threading.Event()), replies.append)
        database.submit(ListRuns(5), replies.append)
        database.submit(CreateBackup(str(env.dest / "missing"), threading.Event()), replies.append)
        database.submit(ListRegistered(), replies.append)
        pump(app, lambda: len(replies) == 4)
        assert [r.ok for r in replies] == [True] * 4  # no reply is an error: a failed backup is a result
        assert replies[0].value.state == backup.STATE_CREATED and replies[2].value.state == backup.STATE_FAILED
        assert replies[0].request_id < replies[1].request_id < replies[2].request_id < replies[3].request_id
        assert database.state is DbState.RUNNING
    finally:
        stop_database(app, database)


def test_a_database_error_from_the_copy_can_never_fail_the_runtime_connection(app, env, monkeypatch):
    import sqlite3

    def malformed(path, cancel=None):
        raise sqlite3.DatabaseError("database disk image is malformed")  # the text that marks a connection as fatal

    monkeypatch.setattr(backup, "inspect_database", malformed)
    database = start_database(env.db_path)
    try:
        reply = database.submit_and_wait(CreateBackup(str(env.dest), threading.Event()))
        assert reply.ok and reply.value.state == backup.STATE_FAILED and list(env.dest.iterdir()) == []
        assert database.state is DbState.RUNNING  # the runtime connection is untouched
        assert database.submit_and_wait(ListRegistered()).ok
    finally:
        stop_database(app, database)


def test_the_runtime_connection_is_only_read_by_a_backup(app, env):
    database = start_database(env.db_path)
    tables = ["registered_files", "baselines", *HISTORY_TABLES, "activity_log"]
    try:
        before = full_dump(env.db_path, tables)
        assert database.submit_and_wait(CreateBackup(str(env.dest), threading.Event())).value.state == backup.STATE_CREATED
        assert full_dump(env.db_path, tables) == before
    finally:
        stop_database(app, database)


# -- nothing unexpected is written ----------------------------------------------------------------------------------------------------------------


class Recorder:
    def __init__(self):
        self.types = []

    def __call__(self, command):
        self.types.append(type(command))


def test_viewing_and_refreshing_the_page_issue_no_database_command(app, env):
    backup.create_backup(env.store._conn, env.dest, backup.KIND_MANUAL)
    recorder = Recorder()
    w = MainWindow(database=InlineDatabase(env.store, hooks=ExecutorHooks(before=recorder)), settings_store=env.settings)
    w.show()
    try:
        w._backup_view.set_destination(str(env.dest))
        pump(app, lambda: not w._backup_view.is_busy())
        recorder.types.clear()
        w._tabs.setCurrentIndex(PAGE_BACKUP)
        w._backup_view.refresh()
        pump(app, lambda: not w._backup_view.is_busy())
        w._tabs.setCurrentIndex(PAGE_SETTINGS)
        app.processEvents()
        assert not (set(recorder.types) & {CreateBackup, RecordActivity})  # discovery is the file system only
    finally:
        w.close()


def test_the_new_events_have_readable_labels_on_the_activity_page(app, env):
    from hash_helper.activity_view import event_text

    for event in A.EVENTS:
        assert event_text(event) != event, event  # every event this version writes has a label
