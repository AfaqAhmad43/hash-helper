"""GUI tests (offscreen Qt). Only synthetic files and disposable databases."""

import os
import sqlite3
import time

import pytest
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from hash_helper import main_window
from hash_helper.hashing import HashingCancelled, HashingError
from hash_helper.main_window import MainWindow, format_size
from hash_helper.storage import StorageError, Store

ABC = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


@pytest.fixture(scope="session")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "appdata" / "test.db"


@pytest.fixture
def store(db_path):
    s = Store.open(db_path)
    yield s
    s.close()


@pytest.fixture
def window(app, store):
    w = MainWindow(store=store)
    w.show()
    yield w
    w.close()


@pytest.fixture
def plain_window(app):
    """A window with no storage (registration unavailable)."""
    w = MainWindow()
    w.show()
    yield w
    w.close()


@pytest.fixture
def abc_file(tmp_path):
    path = tmp_path / "abc.txt"
    path.write_bytes(b"abc")
    return path


def wait_until_idle(app, window, timeout=10.0):
    deadline = time.monotonic() + timeout
    while window._thread is not None:
        app.processEvents()
        assert time.monotonic() < deadline, "hashing did not finish"
        time.sleep(0.005)
    app.processEvents()


def row_counts(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return tuple(
            conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
            for t in ("registered_files", "baselines")
        )
    finally:
        conn.close()


def authorize(monkeypatch, answer=True):
    asked = []
    monkeypatch.setattr(
        MainWindow, "_confirm_registration", lambda self, path: asked.append(path) or answer
    )
    return asked


# -- basics ---------------------------------------------------------------------


def test_format_size():
    assert format_size(0) == "0 bytes"
    assert format_size(1023) == "1,023 bytes"
    assert format_size(1536) == "1.50 KiB (1,536 bytes)"
    assert format_size(5 * 1024 * 1024) == "5.00 MiB (5,242,880 bytes)"


def test_initial_state(window):
    assert window._digest.text() == ""
    for button in (window._hash_button, window._register_button, window._cancel_button, window._copy_button):
        assert not button.isEnabled()
    assert window._select_button.isEnabled()


def test_dialog_cancel_does_nothing(app, window, monkeypatch):
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: ("", ""))
    window.choose_file()
    assert window._selected_path is None and window._thread is None


def test_dialog_selection_is_reviewed_not_hashed(app, window, abc_file, monkeypatch, db_path):
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(abc_file), ""))
    window.choose_file()
    assert window._thread is None
    assert window._digest.text() == ""
    assert window._values["File name"].text() == "abc.txt"
    assert window._values["Size"].text() == "3 bytes"
    assert window._hash_button.isEnabled() and window._register_button.isEnabled()
    assert row_counts(db_path) == (0, 0)


def test_missing_file_selection_reports_error(app, window, tmp_path):
    assert window.select_path(str(tmp_path / "gone.bin")) is False
    assert "Could not access" in window._status.text()
    assert not window._hash_button.isEnabled() and not window._register_button.isEnabled()


# -- Slice 1 behaviour: informational hashing ------------------------------------------


def test_calculate_hash_displays_and_copies(app, window, abc_file, db_path):
    window.select_path(str(abc_file))
    window.calculate_hash()
    wait_until_idle(app, window)
    assert window._digest.text() == ABC
    assert window._copy_button.isEnabled()
    QGuiApplication.clipboard().setText("")
    window.copy_hash()
    assert QGuiApplication.clipboard().text() == ABC
    assert row_counts(db_path) == (0, 0)  # hashing never registers or stores a baseline
    assert abc_file.read_bytes() == b"abc"


def test_hashing_error_is_reported(app, window, abc_file, monkeypatch):
    monkeypatch.setattr(main_window, "hash_file", lambda *a, **k: (_ for _ in ()).throw(HashingError("Access denied: f")))
    window.select_path(str(abc_file))
    window.calculate_hash()
    wait_until_idle(app, window)
    assert "Access denied" in window._status.text()
    assert window._digest.text() == "" and not window._copy_button.isEnabled()


def test_unexpected_error_does_not_crash(app, window, abc_file, monkeypatch):
    monkeypatch.setattr(main_window, "hash_file", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("surprise")))
    window.select_path(str(abc_file))
    window.calculate_hash()
    wait_until_idle(app, window)
    assert "Unexpected error" in window._status.text()
    assert window._select_button.isEnabled()


def slow_hash(path, progress_callback=None, cancel_check=None, **kwargs):
    while not cancel_check():
        time.sleep(0.005)
    raise HashingCancelled()


def test_cancel_during_hashing(app, window, abc_file, monkeypatch):
    monkeypatch.setattr(main_window, "hash_file", slow_hash)
    window.select_path(str(abc_file))
    window.calculate_hash()
    assert window._cancel_button.isEnabled()
    window._cancel_hashing()
    wait_until_idle(app, window)
    assert "Cancelled" in window._status.text()
    assert window._digest.text() == ""
    assert window._select_button.isEnabled() and not window._cancel_button.isEnabled()


# -- Slice 2: registration with initial baseline ------------------------------------------


def test_authorized_registration_persists_record_and_baseline(app, window, abc_file, store, db_path, monkeypatch):
    asked = authorize(monkeypatch, True)
    window.select_path(str(abc_file))
    window.register_selected()
    wait_until_idle(app, window)

    assert asked == [str(abc_file)]
    record = store.get_by_path(abc_file)
    assert record is not None and record.baseline_sha256 == ABC and record.size_bytes == 3
    assert row_counts(db_path) == (1, 1)
    assert window._digest.text() == ABC
    assert "UNVERIFIED" in window._values["Integrity status"].text()
    assert "Registered" in window._status.text() and "UNVERIFIED" in window._status.text()
    assert "MATCH" not in window._status.text() + window._values["Integrity status"].text()
    assert abc_file.read_bytes() == b"abc"


def test_registration_survives_restart(app, abc_file, db_path, monkeypatch):
    authorize(monkeypatch, True)
    first = Store.open(db_path)
    w = MainWindow(store=first)
    w.select_path(str(abc_file))
    w.register_selected()
    wait_until_idle(app, w)
    w.close()
    first.close()
    second = Store.open(db_path)
    try:
        assert second.get_by_path(abc_file).baseline_sha256 == ABC
    finally:
        second.close()


def test_declined_authorization_records_nothing(app, window, abc_file, db_path, monkeypatch):
    authorize(monkeypatch, False)
    window.select_path(str(abc_file))
    window.register_selected()
    assert window._thread is None  # nothing was even hashed
    assert row_counts(db_path) == (0, 0)
    assert "Nothing was recorded" in window._status.text()


def test_authorization_dialog_defaults_to_cancel(app, window, monkeypatch):
    seen = {}

    def fake_exec(self):
        seen["default"] = self.defaultButton().text()
        seen["escape"] = self.escapeButton().text()
        seen["text"] = self.text() + self.informativeText()
        return 0

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    assert window._confirm_registration("C:/x/file.bin") is False  # nothing clicked
    assert seen["default"] == "Cancel" and seen["escape"] == "Cancel"
    assert "baseline" in seen["text"] and "not be modified" in seen["text"]


def test_already_registered_is_not_reregistered(app, window, abc_file, store, db_path, monkeypatch):
    authorize(monkeypatch, True)
    window.select_path(str(abc_file))
    window.register_selected()
    wait_until_idle(app, window)
    original = store.get_by_path(abc_file)

    asked = authorize(monkeypatch, True)
    abc_file.write_bytes(b"changed content")  # the test's own synthetic file
    window.select_path(str(abc_file))
    window.register_selected()
    assert asked == []  # no authorization prompt, nothing hashed
    assert window._thread is None
    assert "already registered" in window._status.text()
    assert store.get_by_path(abc_file) == original  # baseline NOT replaced
    assert row_counts(db_path) == (1, 1)


def test_hash_failure_during_registration_records_nothing(app, window, abc_file, db_path, monkeypatch):
    authorize(monkeypatch, True)
    monkeypatch.setattr(main_window, "hash_file", lambda *a, **k: (_ for _ in ()).throw(HashingError("Access denied: abc.txt")))
    window.select_path(str(abc_file))
    window.register_selected()
    wait_until_idle(app, window)
    assert row_counts(db_path) == (0, 0)
    assert "Registration failed" in window._status.text() and "Nothing was recorded" in window._status.text()
    assert window._digest.text() == ""


def test_cancelled_registration_records_nothing(app, window, abc_file, db_path, monkeypatch):
    authorize(monkeypatch, True)
    monkeypatch.setattr(main_window, "hash_file", slow_hash)
    window.select_path(str(abc_file))
    window.register_selected()
    assert window._cancel_button.isEnabled()
    window._cancel_hashing()
    wait_until_idle(app, window)
    assert row_counts(db_path) == (0, 0)
    assert "Cancelled" in window._status.text() and "Nothing was recorded" in window._status.text()


def test_storage_failure_reports_and_records_nothing(app, window, abc_file, store, db_path, monkeypatch):
    authorize(monkeypatch, True)

    def fail(result):
        raise StorageError("disk full (nothing was recorded)")

    monkeypatch.setattr(store, "add_registration", fail)
    window.select_path(str(abc_file))
    window.register_selected()
    wait_until_idle(app, window)
    assert "Registration failed" in window._status.text()
    assert row_counts(db_path) == (0, 0)
    assert window._digest.text() == ""
    assert window._select_button.isEnabled()


def test_registration_unavailable_without_storage(app, plain_window, abc_file, monkeypatch):
    asked = authorize(monkeypatch, True)
    plain_window.select_path(str(abc_file))
    assert not plain_window._register_button.isEnabled()
    plain_window.register_selected()  # direct call must also be refused
    assert asked == [] and plain_window._thread is None
    assert "unavailable" in plain_window._status.text()
    assert plain_window._hash_button.isEnabled()  # plain hashing still works


def test_storage_problem_is_shown(app, store):
    w = MainWindow(store=None, storage_problem="database is locked")
    try:
        w.show()
        texts = " ".join(label.text() for label in w.findChildren(type(w._status)))
        assert "database is locked" in texts
    finally:
        w.close()


def test_new_selection_clears_previous_result(app, window, abc_file, tmp_path):
    window.select_path(str(abc_file))
    window.calculate_hash()
    wait_until_idle(app, window)
    window.select_path(str(tmp_path / "missing.bin"))
    assert window._digest.text() == ""
    assert not window._copy_button.isEnabled()


# -- review additions ------------------------------------------------------------------


def test_registration_leaves_file_and_folder_untouched(app, window, tmp_path, monkeypatch):
    authorize(monkeypatch, True)
    path = tmp_path / "data" / "track.flac"
    path.parent.mkdir()
    path.write_bytes(os.urandom(20_000))
    os.chmod(path, 0o444)  # read-only file must still be registrable
    try:
        before = (path.read_bytes(), os.stat(path).st_mtime_ns, os.stat(path).st_mode, sorted(os.listdir(path.parent)))
        window.select_path(str(path))
        window.register_selected()
        wait_until_idle(app, window)
        after = (path.read_bytes(), os.stat(path).st_mtime_ns, os.stat(path).st_mode, sorted(os.listdir(path.parent)))
        assert before == after
        assert "Registered" in window._status.text()
    finally:
        os.chmod(path, 0o666)


def test_path_spelling_variant_is_detected_as_already_registered(app, window, abc_file, db_path, monkeypatch):
    authorize(monkeypatch, True)
    window.select_path(str(abc_file))
    window.register_selected()
    wait_until_idle(app, window)
    asked = authorize(monkeypatch, True)
    window.select_path(str(abc_file).replace("\\", "/"))  # as the Qt file dialog reports it
    window.register_selected()
    assert asked == [] and "already registered" in window._status.text()
    assert row_counts(db_path) == (1, 1)


def test_closing_during_registration_records_nothing(app, abc_file, db_path, monkeypatch):
    authorize(monkeypatch, True)
    store = Store.open(db_path)
    w = MainWindow(store=store)
    w.show()
    monkeypatch.setattr(main_window, "hash_file", slow_hash)
    w.select_path(str(abc_file))
    w.register_selected()
    w.close()
    for _ in range(50):
        app.processEvents()
        time.sleep(0.002)
    store.close()
    assert row_counts(db_path) == (0, 0)


def test_result_arriving_after_close_is_discarded(app, abc_file, db_path, monkeypatch):
    """Even a hash that completed just before the window closed must not be recorded."""
    authorize(monkeypatch, True)
    store = Store.open(db_path)
    w = MainWindow(store=store)
    w.select_path(str(abc_file))
    w._registering = True
    w._closing = True
    w._on_succeeded(main_window.HashResult(path=abc_file, size=3, sha256=ABC))
    store.close()
    assert row_counts(db_path) == (0, 0)


def test_no_baseline_without_authorization_from_hash_button(app, window, abc_file, db_path):
    window.select_path(str(abc_file))
    window.calculate_hash()
    wait_until_idle(app, window)
    assert row_counts(db_path) == (0, 0)
