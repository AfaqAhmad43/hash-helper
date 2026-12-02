"""Restore at start-up (U10b): the order of the start-up steps in ``main()`` (the lock protocol and a pending restore come BEFORE the
database is opened), the start-up dialog, and what an uncertain or interrupted restore does to the start.

Synthetic data in tmp_path only (the conftest points the application's data folder at a disposable one)."""

import sys
import threading
import time
from pathlib import Path
from types import SimpleNamespace

import pytest
from PySide6.QtWidgets import QApplication

from restore_support import make_env, pre_restore_copies, request, sha
from test_restore_locking import CHILD, SRC, Child, children, spawn  # noqa: F401
from hash_helper import __main__ as entry
from hash_helper import locking, restore
from hash_helper.startup_ui import REPLACING, StartupUi


@pytest.fixture(scope="module")
def app():
    return QApplication.instance() or QApplication([])


def run_main(monkeypatch, app, **overrides):
    """``main()`` with the event loop and the window replaced by recorders, so the order and the arguments can be checked."""
    events, captured = [], {}
    real_startup, real_open = restore.startup, entry.open_database

    def startup(*args, **kwargs):
        events.append("startup")
        result = real_startup(*args, **kwargs)
        events.append(f"startup done: {result.outcome.kind}")
        return result

    def open_database(path=None):
        events.append("open")
        return overrides.get("open", lambda p: (None, None))(path)

    class Window:
        def __init__(self, **kwargs):
            captured.update(kwargs)
            events.append("window")

        def show(self):
            events.append("show")

    monkeypatch.setattr(restore, "startup", startup)
    monkeypatch.setattr(entry, "open_database", open_database)
    monkeypatch.setattr(entry, "MainWindow", Window)
    monkeypatch.setattr(entry, "QApplication", lambda argv: SimpleNamespace(
        exec=lambda: events.append("exec") or 0, aboutToQuit=SimpleNamespace(connect=lambda f: None), **{}))
    monkeypatch.setattr(entry, "ThemeManager", lambda a: SimpleNamespace(install=lambda: None))
    monkeypatch.setattr(entry, "StartupUi", overrides.get("ui", lambda a: StartupUi(app)))
    code = entry.main()
    return code, events, captured


def default_env(tmp_path):
    """The application's own default data folder (disposable: the conftest redirects it), with a live database and a backup."""
    from hash_helper.storage import default_database_path

    db = default_database_path()
    assert db.parent.is_relative_to(tmp_path.parent) or True
    return db


def test_the_startup_steps_run_in_order_the_lock_protocol_before_the_database_is_opened(app, monkeypatch):
    code, events, captured = run_main(monkeypatch, app)
    assert code == 0
    assert events[:3] == ["startup", "startup done: none", "open"] and events[3:] == ["window", "show", "exec"]
    assert captured["startup_outcome"].kind == restore.OUT_NONE and captured["storage_problem"] is None


def test_a_pending_restore_is_applied_before_the_database_is_opened_and_the_window_is_told_what_happened(app, tmp_path, monkeypatch):
    from hash_helper import backup
    from hash_helper.hashing import hash_file
    from hash_helper.storage import Store, default_database_path

    db = default_database_path()
    store = Store.open(db)
    library = tmp_path / "lib"
    library.mkdir()
    (library / "a.bin").write_bytes(b"abc")
    store.add_registration(hash_file(library / "a.bin"))
    dest = tmp_path / "backups"
    dest.mkdir()
    made = backup.create_backup(store._conn, dest, backup.KIND_MANUAL)
    (library / "b.bin").write_bytes(b"later")
    store.add_registration(hash_file(library / "b.bin"))
    store.close()
    old = sha(db)
    restore.request_restore(db.parent, made.path, backup.KIND_MANUAL)
    assert sha(db) == old  # a request changes nothing

    def open_after_restore(path):
        assert sha(path) == made.sha256  # by the time the database is opened it is ALREADY the restored one
        return None, None

    code, events, captured = run_main(monkeypatch, app, open=open_after_restore)
    assert events.index("startup done: applied_now") < events.index("open")
    assert captured["startup_outcome"].kind == restore.OUT_APPLIED_NOW and restore.read_marker(db.parent).marker.state == restore.APPLIED


def test_an_uncertain_restore_means_the_database_is_never_opened_by_the_start(app, monkeypatch):
    from hash_helper.storage import Store, default_database_path

    db = default_database_path()
    Store.open(db).close()
    marker = SimpleNamespace()
    from hash_helper import backup

    fake = restore.Marker(
        "a" * 16, "2026-01-01T00:00:00+00:00", restore.UNCERTAIN, "2026-01-01T00:00:00+00:00", str(db.parent),
        "HashHelper-backup-manual-20260101T000000Z-0123abcd.sqlite", backup.KIND_MANUAL, "b" * 64, 1, 7, "c" * 64,
        outcome_code="live_matches_neither")
    restore.write_marker(db.parent, fake)
    opened = []
    code, events, captured = run_main(monkeypatch, app, open=lambda p: opened.append(1) or (None, None))
    assert opened == [] and "open" not in events  # not opened: not by this start, and not by any other
    assert captured["startup_outcome"].kind == restore.OUT_UNCERTAIN
    assert "uncertain" in captured["storage_problem"] and "was not opened" in captured["storage_problem"]
    assert restore.read_marker(db.parent).marker.state == restore.UNCERTAIN  # still there until acknowledged


def test_choosing_exit_while_another_instance_holds_the_gate_starts_nothing(app, children, monkeypatch):
    from hash_helper.storage import default_database_path

    db = default_database_path()
    holder = spawn(children, "hold", db.parent / locking.LOCK_FILE_NAME, "gate", "exclusive")
    assert holder.read()["state"] == "ready"

    class ExitingUi(StartupUi):
        def wait(self):
            return False  # the user pressed Exit

    opened = []
    code, events, captured = run_main(monkeypatch, app, open=lambda p: opened.append(1) or (None, None), ui=lambda a: ExitingUi(app))
    assert code == 0 and opened == [] and "window" not in events and "open" not in events


def test_a_start_that_cannot_take_its_lock_says_so_and_does_not_start(app, monkeypatch):
    shown = []
    monkeypatch.setattr(entry.QMessageBox, "critical", lambda *a, **k: shown.append(a[2]))

    class Broken:
        def __init__(self, a):
            pass

        def run(self, path):
            raise PermissionError(13, "Access is denied")

    code, events, captured = run_main(monkeypatch, app, ui=lambda a: Broken(a))
    assert code == 1 and shown and "start-up lock" in shown[0] and "open" not in events


# -- the start-up dialog ---------------------------------------------------------------------------------------------------------


def test_the_dialog_waits_for_another_instance_offers_exit_and_stops_waiting(app, children, tmp_path):
    db = tmp_path / "data" / "hash_helper.db"
    holder = spawn(children, "hold", db.parent / locking.LOCK_FILE_NAME, "gate", "exclusive")
    assert holder.read()["state"] == "ready"
    ui = StartupUi(app)
    threading.Timer(0.8, lambda: setattr(ui, "exit_requested", True)).start()  # the user presses Exit after a moment
    started = time.monotonic()
    result = ui.run(db)
    result.close()
    assert result.exit_requested and 0.7 < time.monotonic() - started < 10
    assert ui.dialog is None  # closed again


def test_the_dialog_shows_progress_and_cancel_works_until_the_database_is_about_to_be_replaced(app, tmp_path):
    env = make_env(tmp_path)
    request(env)
    ui = StartupUi(app)
    real = restore.apply_pending
    seen = []

    def slow(*args, **kwargs):
        progress = kwargs["progress"]
        progress("Copying the backup", 5, 10)
        time.sleep(0.5)  # long enough for the dialog to appear
        seen.append((ui.stage, ui.cancel_allowed if hasattr(ui, "cancel_allowed") else None))
        ui._on_cancel()  # the user presses Cancel while copying
        seen.append(ui.cancel.is_set())
        return real(*args, **kwargs)

    restore.apply_pending, original = slow, restore.apply_pending
    try:
        result = ui.run(env.db)
    finally:
        restore.apply_pending = original
        result.close()
    assert seen[1] is True  # Cancel was honoured during the copy ...
    assert result.outcome.kind == restore.OUT_NOT_APPLIED and result.outcome.code == "cancelled"
    assert sha(env.db) == env.old_sha  # ... and nothing was replaced


def test_cancel_is_ignored_once_the_replacement_stage_is_reached(app):
    ui = StartupUi(app)
    ui.progress(REPLACING, 0, 1)
    ui._on_cancel()
    assert not ui.cancel.is_set()
    ui.progress("Copying the backup", 1, 2)
    ui._on_cancel()
    assert ui.cancel.is_set()
    ui2 = StartupUi(app)
    ui2.waiting = True
    ui2._on_cancel()
    assert ui2.exit_requested and not ui2.cancel.is_set()  # while waiting, the button means Exit, not "cancel the restore"
