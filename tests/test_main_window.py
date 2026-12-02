"""GUI tests (offscreen Qt). Only synthetic files and disposable databases."""

import os
import re
import sqlite3
import time

import pytest
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication, QFileDialog, QMessageBox

from hash_helper import main_window
from time_support import AGE, is_age
from hash_helper.hashing import HashingCancelled, HashingError
from hash_helper.file_list import ATTEMPT, DEFINITIVE, REGISTERED
from hash_helper.main_window import PAGE_FILES, MainWindow, format_size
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
    w._tabs.setCurrentIndex(PAGE_FILES)  # these tests are about the Registered files page; the app opens on the Dashboard
    w.show()
    yield w
    w.close()


@pytest.fixture
def plain_window(app):
    """A window with no storage (registration unavailable)."""
    w = MainWindow()
    w._tabs.setCurrentIndex(PAGE_FILES)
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


# -- Slice 3: verification against the trusted baseline ------------------------------------


def db_dump(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return (
            conn.execute("SELECT * FROM registered_files ORDER BY id").fetchall(),
            conn.execute("SELECT * FROM baselines ORDER BY id").fetchall(),
        )
    finally:
        conn.close()


def register(app, window, path, monkeypatch):
    authorize(monkeypatch, True)
    window.select_path(str(path))
    window.register_selected()
    wait_until_idle(app, window)
    assert "Registered." in window._status.text()


def verify(app, window, path):
    assert window.select_path(str(path))
    window.verify_selected()
    wait_until_idle(app, window)


def integrity(window):
    return window._values["Integrity status"].text()


def test_unregistered_file_cannot_be_verified(app, window, abc_file, db_path):
    window.select_path(str(abc_file))
    window.verify_selected()
    assert window._thread is None  # nothing was hashed
    assert "not registered" in window._status.text()
    assert integrity(window) == "—"
    assert row_counts(db_path) == (0, 0)  # and verification did not register it


def test_verify_match(app, window, abc_file, store, db_path, monkeypatch):
    register(app, window, abc_file, monkeypatch)
    before = db_dump(db_path)
    verify(app, window, abc_file)
    assert integrity(window).startswith("MATCH")
    assert window._status.text().startswith("MATCH:")
    assert window._digest.text() == ABC
    assert window._values["Baseline SHA-256"].text() == ABC
    assert "Saved to the verification history" in window._status.text()
    assert "not proof of the file's current state" in window._status.text()
    assert db_dump(db_path) == before  # registrations and baselines are untouched
    assert history_counts(db_path) == (1, 1, 1, 1)
    assert history_rows(db_path, "SELECT outcome, current_sha256 FROM verification_results") == [("MATCH", ABC)]


def test_verify_changed_keeps_original_baseline(app, window, abc_file, store, db_path, monkeypatch):
    register(app, window, abc_file, monkeypatch)
    before = db_dump(db_path)
    abc_file.write_bytes(b"abd")  # the test's own synthetic file: same size, different content
    verify(app, window, abc_file)
    assert integrity(window).startswith("CHANGED")
    assert window._status.text().startswith("CHANGED:")
    assert "does not show corruption" in window._status.text()
    assert window._values["Baseline SHA-256"].text() == ABC
    assert window._digest.text() != ABC and len(window._digest.text()) == 64
    assert db_dump(db_path) == before
    assert store.get_by_path(abc_file).baseline_sha256 == ABC


def test_changed_then_restored_matches_again(app, window, abc_file, db_path, monkeypatch):
    """Proves the baseline is never replaced by a CHANGED result."""
    register(app, window, abc_file, monkeypatch)
    abc_file.write_bytes(b"something else entirely")
    verify(app, window, abc_file)
    assert integrity(window).startswith("CHANGED")
    assert "Size when the baseline was created: 3 bytes" in window._status.text()
    abc_file.write_bytes(b"abc")
    verify(app, window, abc_file)
    assert integrity(window).startswith("MATCH")


def test_verify_never_reports_a_result_before_comparison(app, window, abc_file, db_path, monkeypatch):
    register(app, window, abc_file, monkeypatch)
    monkeypatch.setattr(main_window, "hash_file", slow_hash)
    window.select_path(str(abc_file))
    window.verify_selected()
    app.processEvents()
    assert window._thread is not None
    assert integrity(window) == "Verifying…"
    assert "MATCH" not in window._status.text() and "CHANGED" not in window._status.text()
    window._cancel_hashing()
    wait_until_idle(app, window)
    assert integrity(window) == "—"
    assert "No verification result" in window._status.text()


def test_missing_file_is_reported_and_records_preserved(app, window, abc_file, db_path, monkeypatch):
    register(app, window, abc_file, monkeypatch)
    before = db_dump(db_path)
    window.select_path(str(abc_file))
    abc_file.unlink()  # the file vanishes after it was selected (the test's own file)
    window.verify_selected()
    wait_until_idle(app, window)
    assert integrity(window).startswith("MISSING")
    assert "record and trusted baseline have been kept" in window._status.text()
    assert db_dump(db_path) == before


@pytest.mark.parametrize("reason", ["inaccessible", "read_error"])
def test_unreadable_file_is_inaccessible_and_records_preserved(app, window, abc_file, db_path, monkeypatch, reason):
    register(app, window, abc_file, monkeypatch)
    before = db_dump(db_path)
    monkeypatch.setattr(
        main_window, "hash_file", lambda *a, **k: (_ for _ in ()).throw(HashingError("Access denied: abc.txt", reason))
    )
    verify(app, window, abc_file)
    assert integrity(window).startswith("INACCESSIBLE")
    assert "could not be read" in window._status.text()
    assert "MATCH:" not in window._status.text() and "CHANGED:" not in window._status.text()
    assert db_dump(db_path) == before


def test_file_changing_during_hashing_gives_no_result(app, window, abc_file, db_path, monkeypatch):
    register(app, window, abc_file, monkeypatch)
    before = db_dump(db_path)
    monkeypatch.setattr(
        main_window,
        "hash_file",
        lambda *a, **k: (_ for _ in ()).throw(HashingError("The file changed while it was being read, so no hash was produced.", "changed")),
    )
    verify(app, window, abc_file)
    assert integrity(window).startswith("Could not be completed, ")
    assert "could not be completed" in window._status.text()
    assert "No MATCH or CHANGED result" in window._status.text()
    assert window._digest.text() == ""
    assert db_dump(db_path) == before
    assert history_rows(db_path, "SELECT outcome, reason, current_sha256 FROM verification_results") == [
        ("INCOMPLETE", "changed", None)
    ]  # recorded as an incomplete attempt, never as a MATCH or CHANGED


def test_unexpected_error_during_verification_gives_no_result(app, window, abc_file, db_path, monkeypatch):
    register(app, window, abc_file, monkeypatch)
    monkeypatch.setattr(main_window, "hash_file", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("surprise")))
    verify(app, window, abc_file)
    assert integrity(window).startswith("Could not be completed")
    assert "could not be completed" in window._status.text()
    assert history_rows(db_path, "SELECT outcome, reason FROM verification_results") == [("INCOMPLETE", "unexpected")]
    assert window._select_button.isEnabled()


def test_cancelled_verification_leaves_everything_untouched(app, window, abc_file, db_path, monkeypatch):
    register(app, window, abc_file, monkeypatch)
    before = db_dump(db_path)
    monkeypatch.setattr(main_window, "hash_file", slow_hash)
    window.select_path(str(abc_file))
    window.verify_selected()
    window._cancel_hashing()
    wait_until_idle(app, window)
    assert "Cancelled" in window._status.text()
    assert db_dump(db_path) == before


def test_closing_during_verification_discards_the_result(app, abc_file, db_path, monkeypatch):
    authorize(monkeypatch, True)
    store = Store.open(db_path)
    w = MainWindow(store=store)
    w.select_path(str(abc_file))
    w.register_selected()
    wait_until_idle(app, w)
    before = db_dump(db_path)
    monkeypatch.setattr(main_window, "hash_file", slow_hash)
    w.select_path(str(abc_file))
    w.verify_selected()
    w.close()
    for _ in range(50):
        app.processEvents()
        time.sleep(0.002)
    store.close()
    assert db_dump(db_path) == before


def test_verify_finds_the_record_through_a_path_variant(app, window, abc_file, monkeypatch):
    register(app, window, abc_file, monkeypatch)
    verify(app, window, str(abc_file).replace("\\", "/"))  # as the Qt file dialog spells it
    assert integrity(window).startswith("MATCH")


def test_registered_file_without_baseline_is_not_verified_or_baselined(app, window, abc_file, store, db_path):
    store._conn.execute(
        "INSERT INTO registered_files (path, path_key, file_name, size_bytes, registered_at) "
        "VALUES (?, ?, 'abc.txt', 3, '2026-01-01T00:00:00+00:00')",
        (str(abc_file), os.path.normcase(os.path.normpath(os.path.abspath(abc_file)))),
    )
    window.select_path(str(abc_file))
    window.verify_selected()
    assert window._thread is None  # not hashed
    assert "no trusted baseline" in window._status.text()
    assert integrity(window) == "UNVERIFIED"
    assert row_counts(db_path) == (1, 0)  # verification did not create a baseline


def test_verification_does_not_modify_the_file(app, window, tmp_path, db_path, monkeypatch):
    path = tmp_path / "keep" / "track.bin"
    path.parent.mkdir()
    path.write_bytes(os.urandom(30_000))
    os.chmod(path, 0o444)
    try:
        register(app, window, path, monkeypatch)
        snapshot = (path.read_bytes(), os.stat(path).st_mtime_ns, os.stat(path).st_mode, sorted(os.listdir(path.parent)))
        verify(app, window, path)
        assert integrity(window).startswith("MATCH")
        assert snapshot == (path.read_bytes(), os.stat(path).st_mtime_ns, os.stat(path).st_mode, sorted(os.listdir(path.parent)))
    finally:
        os.chmod(path, 0o666)


def test_verify_unavailable_without_storage(app, plain_window, abc_file):
    plain_window.select_path(str(abc_file))
    assert not plain_window._verify_button.isEnabled()
    plain_window.verify_selected()  # a direct call must also be refused
    assert plain_window._thread is None
    assert "unavailable" in plain_window._status.text()


def test_verify_button_needs_a_selection_and_is_disabled_while_busy(app, window, abc_file, monkeypatch):
    assert not window._verify_button.isEnabled()
    window.select_path(str(abc_file))
    assert window._verify_button.isEnabled()
    monkeypatch.setattr(main_window, "hash_file", slow_hash)
    window.calculate_hash()
    assert not window._verify_button.isEnabled()
    window._cancel_hashing()
    wait_until_idle(app, window)


def test_storage_read_failure_during_verification_is_reported(app, window, abc_file, store, monkeypatch):
    window.select_path(str(abc_file))

    def boom(path):
        raise StorageError("database is locked")

    monkeypatch.setattr(store, "get_by_path", boom)
    window.verify_selected()
    assert window._thread is None
    assert "Verification failed: database is locked" in window._status.text()


# -- Slice 3 final review: result lifecycle and read-only guarantee ---------------------------


def test_new_hash_after_verification_does_not_keep_a_stale_match(app, window, abc_file, monkeypatch):
    register(app, window, abc_file, monkeypatch)
    verify(app, window, abc_file)
    assert integrity(window).startswith("MATCH")
    monkeypatch.setattr(main_window, "hash_file", slow_hash)
    window.calculate_hash()
    app.processEvents()
    assert integrity(window) == "—" and window._values["Baseline SHA-256"].text() == "—"
    window._cancel_hashing()
    wait_until_idle(app, window)
    assert integrity(window) == "—"


def test_second_verification_clears_the_previous_result_while_running(app, window, abc_file, monkeypatch):
    register(app, window, abc_file, monkeypatch)
    abc_file.write_bytes(b"abd")
    verify(app, window, abc_file)
    assert integrity(window).startswith("CHANGED")
    monkeypatch.setattr(main_window, "hash_file", slow_hash)
    window.verify_selected()
    app.processEvents()
    assert integrity(window) == "Verifying…"
    assert "CHANGED" not in window._status.text() and "MATCH" not in window._status.text()
    window._cancel_hashing()
    wait_until_idle(app, window)
    assert integrity(window) == "—"
    assert "CHANGED" not in window._status.text()


def test_error_after_a_previous_result_leaves_no_stale_status(app, window, abc_file, monkeypatch):
    register(app, window, abc_file, monkeypatch)
    verify(app, window, abc_file)
    assert integrity(window).startswith("MATCH")
    monkeypatch.setattr(
        main_window, "hash_file", lambda *a, **k: (_ for _ in ()).throw(HashingError("changed", "changed"))
    )
    window.verify_selected()
    wait_until_idle(app, window)
    assert integrity(window).startswith("Could not be completed")  # not the earlier MATCH
    assert "MATCH" not in window._status.text().replace("No MATCH or CHANGED", "")


def test_selecting_another_file_clears_every_result_field(app, window, tmp_path, abc_file, monkeypatch):
    register(app, window, abc_file, monkeypatch)
    verify(app, window, abc_file)
    other = tmp_path / "other.txt"
    other.write_bytes(b"zzz")
    window.select_path(str(other))
    assert integrity(window) == "—"
    assert window._values["Baseline SHA-256"].text() == "—"
    assert window._values["Registration"].text() == "—"
    assert window._digest.text() == ""
    window.select_path(str(tmp_path / "missing.bin"))  # a failed selection clears them too
    assert integrity(window) == "—" and window._digest.text() == ""


def test_file_details_describe_the_file_at_verification_time(app, window, abc_file, monkeypatch):
    register(app, window, abc_file, monkeypatch)
    window.select_path(str(abc_file))
    assert window._values["Size"].text() == "3 bytes"
    abc_file.write_bytes(b"a much longer replacement")  # edited after it was selected
    window.verify_selected()
    wait_until_idle(app, window)
    assert integrity(window).startswith("CHANGED")
    assert window._values["Size"].text().startswith("25 bytes")


def test_verification_row_carries_a_timestamp_not_a_vague_claim(app, window, abc_file, monkeypatch):
    import re

    register(app, window, abc_file, monkeypatch)
    verify(app, window, abc_file)
    assert re.fullmatch(
        r"MATCH, recorded \d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC \(saved to history\)", integrity(window)
    )


def test_already_registered_message_does_not_overwrite_a_verification_result(app, window, abc_file, monkeypatch):
    register(app, window, abc_file, monkeypatch)
    verify(app, window, abc_file)
    window.register_selected()
    assert "already registered" in window._status.text()
    assert integrity(window).startswith("MATCH")  # still the real, timestamped result


def test_verification_writes_only_to_the_history_tables(app, window, abc_file, store, monkeypatch):
    """At the SQLite level: a verification may insert history rows (and its activity entries), and may never write anything else."""
    register(app, window, abc_file, monkeypatch)
    history = {"verification_runs", "verification_run_targets", "verification_results", "verification_run_ends", "activity_log"}
    inserted, denied = [], []

    def authorizer(action, arg1, *rest):
        if action == sqlite3.SQLITE_INSERT:
            if arg1 in history:
                inserted.append(arg1)
                return sqlite3.SQLITE_OK
        elif action not in (sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE, sqlite3.SQLITE_CREATE_TABLE,
                            sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_CREATE_INDEX,
                            sqlite3.SQLITE_CREATE_TRIGGER, sqlite3.SQLITE_PRAGMA):
            return sqlite3.SQLITE_OK  # reads, transactions, savepoints, functions
        denied.append((action, arg1))
        return sqlite3.SQLITE_DENY

    store._conn.set_authorizer(authorizer)
    try:
        verify(app, window, abc_file)
        abc_file.write_bytes(b"abd")
        verify(app, window, abc_file)
        assert integrity(window).startswith("CHANGED")
    finally:
        store._conn.set_authorizer(None)
    assert denied == []
    assert set(inserted) == history


# -- Slice 4: registered-file list --------------------------------------------------------------


def add_to_library(store, path, data=b"abc"):
    """Register a synthetic file straight through the store (as an earlier session would have)."""
    from hash_helper.hashing import hash_file

    path.write_bytes(data)
    return store.add_registration(hash_file(path))


def table_rows(window):
    t = window._list
    return [[t.cell_text(r, c) for c in range(t.columnCount())] for r in range(t.rowCount())]


def state(cell):
    """The leading state word(s) of a "Latest attempt" cell: ``MATCH, recorded ...`` -> ``MATCH``."""
    import re

    return re.split(r"[,(]", cell)[0].strip()


def history_counts(db_path):
    """(runs, targets, results, ends) held by the verification history."""
    conn = sqlite3.connect(db_path)
    try:
        return tuple(
            conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0]
            for t in ("verification_runs", "verification_run_targets", "verification_results", "verification_run_ends")
        )
    finally:
        conn.close()


def history_rows(db_path, sql):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(sql).fetchall()
    finally:
        conn.close()


def row_for(window, name):
    t = window._list
    return next(r for r in range(t.rowCount()) if t.cell_text(r, 0) == name)


def list_verify(app, window, name):
    window._list.selectRow(row_for(window, name))
    window.verify_list_selection()
    wait_until_idle(app, window)


def test_list_is_loaded_with_every_registered_file_as_unverified(app, store, tmp_path):
    add_to_library(store, tmp_path / "one.bin", b"abc")
    add_to_library(store, tmp_path / "two.bin", b"hello")
    w = MainWindow(store=store)
    try:
        w._tabs.setCurrentIndex(PAGE_FILES)
        w.show()
        rows = table_rows(w)
        assert [r[0] for r in rows] == ["one.bin", "two.bin"]
        assert rows[0][1] == os.path.abspath(tmp_path / "one.bin")
        assert all(r[ATTEMPT] == "UNVERIFIED (never attempted)" and r[DEFINITIVE] == "None yet" for r in rows)
        assert is_age(rows[0][REGISTERED])  # a relative age; the exact time is in the tooltip
        assert w._list.isVisible() and not w._list_note.isVisible()
    finally:
        w.close()


def test_empty_library_is_handled_gracefully(app, window):
    assert window._list.rowCount() == 0
    assert not window._list.isVisible()
    assert "No files are registered yet" in window._list_note.text() and window._list_note.isVisible()
    assert not window._list_verify_button.isEnabled()
    assert window._list_refresh_button.isEnabled()
    window.verify_list_selection()  # nothing selected, nothing registered: no crash, nothing started
    assert window._thread is None


def test_list_without_storage_is_unavailable(app, plain_window):
    assert not plain_window._list.isVisible()
    assert "unavailable" in plain_window._list_note.text()
    assert not plain_window._list_verify_button.isEnabled() and not plain_window._list_refresh_button.isEnabled()
    plain_window.verify_list_selection()
    assert plain_window._thread is None


def test_verify_button_needs_a_selected_row(app, window, store, tmp_path):
    add_to_library(store, tmp_path / "one.bin")
    window.refresh_list()
    assert not window._list_verify_button.isEnabled()
    window.verify_list_selection()
    assert "Select a registered file" in window._status.text() and window._thread is None
    window._list.selectRow(0)
    assert window._list_verify_button.isEnabled()


def test_verify_from_list_match_updates_row_and_panel(app, window, store, tmp_path, db_path):
    add_to_library(store, tmp_path / "one.bin")
    window.refresh_list()
    before = db_dump(db_path)
    list_verify(app, window, "one.bin")
    row = table_rows(window)[0]
    assert state(row[ATTEMPT]) == "MATCH" and "historical" in row[DEFINITIVE] and "older than" not in row[DEFINITIVE]
    assert integrity(window).startswith("MATCH") and window._status.text().startswith("MATCH:")
    assert window._values["File name"].text() == "one.bin"
    assert window._digest.text() == ABC
    assert db_dump(db_path) == before and history_counts(db_path) == (1, 1, 1, 1)


def test_verify_from_list_changed_keeps_baseline(app, window, store, tmp_path, db_path):
    add_to_library(store, tmp_path / "one.bin")
    window.refresh_list()
    before = db_dump(db_path)
    (tmp_path / "one.bin").write_bytes(b"abd")  # the test's own synthetic file
    list_verify(app, window, "one.bin")
    assert state(table_rows(window)[0][ATTEMPT]) == "CHANGED"
    assert db_dump(db_path) == before
    assert store.get_by_path(tmp_path / "one.bin").baseline_sha256 == ABC


def test_verify_from_list_missing_file(app, window, store, tmp_path, db_path):
    add_to_library(store, tmp_path / "gone.bin")
    window.refresh_list()
    before = db_dump(db_path)
    (tmp_path / "gone.bin").unlink()  # already missing when verification starts
    list_verify(app, window, "gone.bin")
    assert state(table_rows(window)[0][ATTEMPT]) == "MISSING"
    assert "record and trusted baseline have been kept" in window._status.text()
    assert db_dump(db_path) == before  # record and baseline preserved


@pytest.mark.parametrize("reason", ["inaccessible", "read_error"])
def test_verify_from_list_inaccessible_file(app, window, store, tmp_path, db_path, monkeypatch, reason):
    add_to_library(store, tmp_path / "locked.bin")
    window.refresh_list()
    before = db_dump(db_path)
    monkeypatch.setattr(
        main_window, "hash_file", lambda *a, **k: (_ for _ in ()).throw(HashingError("Access denied", reason))
    )
    list_verify(app, window, "locked.bin")
    assert state(table_rows(window)[0][ATTEMPT]) == "INACCESSIBLE"
    assert db_dump(db_path) == before


def test_each_row_keeps_its_own_status(app, window, store, tmp_path):
    add_to_library(store, tmp_path / "a.bin", b"abc")
    add_to_library(store, tmp_path / "b.bin", b"hello")
    window.refresh_list()
    (tmp_path / "b.bin").write_bytes(b"HELLO")
    list_verify(app, window, "a.bin")
    list_verify(app, window, "b.bin")
    statuses = {r[0]: state(r[ATTEMPT]) for r in table_rows(window)}
    assert statuses == {"a.bin": "MATCH", "b.bin": "CHANGED"}


def test_error_without_a_result_does_not_invent_one(app, window, store, tmp_path, monkeypatch):
    add_to_library(store, tmp_path / "one.bin")
    window.refresh_list()
    monkeypatch.setattr(
        main_window, "hash_file", lambda *a, **k: (_ for _ in ()).throw(HashingError("changed", "changed"))
    )
    list_verify(app, window, "one.bin")
    row = table_rows(window)[0]
    assert state(row[ATTEMPT]) == "Could not be completed" and row[DEFINITIVE] == "None yet"  # no MATCH/CHANGED was ever established
    assert "No MATCH or CHANGED result" in window._status.text()


def test_failed_retry_keeps_the_earlier_result_with_its_timestamp(app, window, store, tmp_path, monkeypatch):
    add_to_library(store, tmp_path / "one.bin")
    window.refresh_list()
    list_verify(app, window, "one.bin")
    first = table_rows(window)[0]
    assert state(first[ATTEMPT]) == "MATCH"
    monkeypatch.setattr(main_window, "hash_file", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    list_verify(app, window, "one.bin")
    second = table_rows(window)[0]
    assert state(second[ATTEMPT]) == "Could not be completed"  # the newest attempt is shown as what it was
    assert second[DEFINITIVE] == first[DEFINITIVE].replace("historical,", "historical, older than the latest attempt,", 1)  # the earlier MATCH keeps its own time, marked as older
    assert "could not be completed" in window._status.text()


def test_cancelling_a_list_verification_changes_nothing(app, window, store, tmp_path, db_path, monkeypatch):
    add_to_library(store, tmp_path / "one.bin")
    window.refresh_list()
    before = db_dump(db_path)
    monkeypatch.setattr(main_window, "hash_file", slow_hash)
    window._list.selectRow(0)
    window.verify_list_selection()
    window._cancel_hashing()
    wait_until_idle(app, window)
    row = table_rows(window)[0]
    assert state(row[ATTEMPT]) == "Cancelled" and row[DEFINITIVE] == "None yet"
    assert "Cancelled" in window._status.text() and integrity(window) == "—"
    assert db_dump(db_path) == before
    assert history_counts(db_path) == (1, 1, 0, 1)  # the attempt is recorded; no result exists
    assert history_rows(db_path, "SELECT state FROM verification_run_ends") == [("cancelled",)]


def test_list_is_locked_while_an_operation_runs(app, window, store, tmp_path, monkeypatch):
    add_to_library(store, tmp_path / "one.bin")
    window.refresh_list()
    monkeypatch.setattr(main_window, "hash_file", slow_hash)
    window._list.selectRow(0)
    window.verify_list_selection()
    app.processEvents()
    first_thread = window._thread
    assert first_thread is not None
    assert not window._list.isEnabled()
    assert not window._list_verify_button.isEnabled() and not window._list_refresh_button.isEnabled()
    window.verify_list_selection()  # a second request must not start a second operation
    assert window._thread is first_thread
    window._cancel_hashing()
    wait_until_idle(app, window)
    assert window._list.isEnabled() and window._list_verify_button.isEnabled()


def test_registration_adds_and_selects_a_new_row(app, window, abc_file, monkeypatch):
    register(app, window, abc_file, monkeypatch)
    rows = table_rows(window)
    assert [r[0] for r in rows] == ["abc.txt"] and rows[0][ATTEMPT] == "UNVERIFIED (never attempted)"
    assert window._list.selected_record().file_name == "abc.txt"
    assert window._list.isVisible() and not window._list_note.isVisible()


def test_single_file_verification_also_updates_the_list_row(app, window, abc_file, monkeypatch):
    register(app, window, abc_file, monkeypatch)
    verify(app, window, abc_file)  # via the top "Verify Against Baseline" path
    assert state(table_rows(window)[0][ATTEMPT]) == "MATCH"
    abc_file.write_bytes(b"abd")
    verify(app, window, abc_file)
    assert state(table_rows(window)[0][ATTEMPT]) == "CHANGED"


def test_stored_results_are_shown_in_the_next_session_as_historical(app, store, tmp_path, db_path):
    add_to_library(store, tmp_path / "one.bin")
    first = MainWindow(store=store)
    first.show()
    list_verify(app, first, "one.bin")
    assert state(table_rows(first)[0][ATTEMPT]) == "MATCH"
    first.close()
    second = MainWindow(store=store)  # "next session": same database, new window
    try:
        second.show()
        row = table_rows(second)[0]
        assert state(row[ATTEMPT]) == "MATCH" and re.fullmatch(r"MATCH, " + AGE, row[ATTEMPT])  # always with its age
        assert ", historical, " in row[DEFINITIVE] and "older than" not in row[DEFINITIVE]
    finally:
        second.close()


def test_refresh_picks_up_new_records_and_keeps_stored_results(app, window, store, tmp_path):
    add_to_library(store, tmp_path / "one.bin")
    window.refresh_list()
    list_verify(app, window, "one.bin")
    add_to_library(store, tmp_path / "two.bin", b"zzz")  # e.g. registered by another instance
    window.refresh_list()
    statuses = {r[0]: state(r[ATTEMPT]) for r in table_rows(window)}
    assert statuses == {"one.bin": "MATCH", "two.bin": "UNVERIFIED"}


def test_list_load_failure_is_reported_without_crashing(app, window, store, monkeypatch):
    def boom():
        raise StorageError("database is locked")

    monkeypatch.setattr(store, "list_registered", boom)
    window.refresh_list()
    assert "could not be loaded: database is locked" in window._list_note.text()


def test_list_verification_does_not_modify_files(app, window, store, tmp_path):
    path = tmp_path / "keep" / "track.bin"
    path.parent.mkdir()
    add_to_library(store, path, os.urandom(30_000))
    os.chmod(path, 0o444)
    try:
        window.refresh_list()
        snap = lambda: (path.read_bytes(), os.stat(path).st_mtime_ns, os.stat(path).st_mode, sorted(os.listdir(path.parent)))
        before = snap()
        list_verify(app, window, "track.bin")
        assert state(table_rows(window)[0][ATTEMPT]) == "MATCH" and snap() == before
    finally:
        os.chmod(path, 0o666)


def test_closing_during_a_list_verification_records_nothing(app, store, tmp_path, db_path, monkeypatch):
    add_to_library(store, tmp_path / "one.bin")
    w = MainWindow(store=store)
    w.show()
    before = db_dump(db_path)
    monkeypatch.setattr(main_window, "hash_file", slow_hash)
    w._list.selectRow(0)
    w.verify_list_selection()
    w.close()
    for _ in range(50):
        app.processEvents()
        time.sleep(0.002)
    assert db_dump(db_path) == before


# -- Slice 5: registration without a baseline --------------------------------------------------------


def authorize_nobaseline(monkeypatch, answer=True):
    asked = []
    monkeypatch.setattr(
        MainWindow, "_confirm_registration_without_baseline", lambda self, path: asked.append(path) or answer
    )
    return asked


def register_nobaseline(app, window, path, monkeypatch):
    authorize_nobaseline(monkeypatch, True)
    window.select_path(str(path))
    window.register_without_baseline()
    app.processEvents()
    assert window._thread is None  # nothing runs in the background: nothing is hashed


def forbid_reading(monkeypatch):
    """Fail the test if anything hashes or opens file contents."""
    from hash_helper import hashing

    def boom(*a, **k):
        raise AssertionError("file contents must not be read")

    monkeypatch.setattr(main_window, "hash_file", boom)
    monkeypatch.setattr(hashing, "open", boom, raising=False)


def test_both_registration_buttons_are_labelled_and_enabled_together(app, window, abc_file):
    assert window._register_button.text() == "Register and Create Baseline…"
    assert window._register_nobaseline_button.text() == "Register Without Baseline…"
    assert not window._register_nobaseline_button.isEnabled()
    window.select_path(str(abc_file))
    assert window._register_nobaseline_button.isEnabled() and window._register_button.isEnabled()


def test_nobaseline_dialog_defaults_to_cancel_and_explains(app, window, monkeypatch):
    seen = {}

    def fake_exec(self):
        seen["default"], seen["escape"] = self.defaultButton().text(), self.escapeButton().text()
        seen["buttons"] = sorted(b.text() for b in self.buttons())
        seen["text"] = self.text() + self.informativeText()
        return 0

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    assert window._confirm_registration_without_baseline("C:/x/f.bin") is False
    assert seen["default"] == "Cancel" and seen["escape"] == "Cancel"
    assert seen["buttons"] == ["Cancel", "Register Without Baseline"]
    assert "will not be read" in seen["text"] and "no trusted baseline" in seen["text"]
    assert "UNVERIFIED" in seen["text"]


def test_register_without_baseline_records_a_file_without_reading_it(app, window, abc_file, store, db_path, monkeypatch):
    forbid_reading(monkeypatch)
    before = (abc_file.read_bytes(), os.stat(abc_file).st_mtime_ns, sorted(os.listdir(abc_file.parent)))
    register_nobaseline(app, window, abc_file, monkeypatch)
    record = store.get_by_path(abc_file)
    assert record is not None and record.baseline_sha256 is None and record.size_bytes == 3
    assert row_counts(db_path) == (1, 0)  # a file record, and NO baseline
    assert "Registered without a baseline" in window._status.text()
    assert "UNVERIFIED" in window._status.text() and "explicitly authorized trusted baseline" in window._status.text()
    assert window._digest.text() == ""
    assert window._values["Integrity status"].text().startswith("UNVERIFIED")
    assert "None" in window._values["Baseline SHA-256"].text()
    assert before == (abc_file.read_bytes(), os.stat(abc_file).st_mtime_ns, sorted(os.listdir(abc_file.parent)))


def test_new_file_appears_in_the_list_as_unverified_and_selected(app, window, abc_file, monkeypatch):
    register_nobaseline(app, window, abc_file, monkeypatch)
    rows = table_rows(window)
    assert [r[0] for r in rows] == ["abc.txt"] and rows[0][ATTEMPT] == "No baseline" and rows[0][DEFINITIVE] == "No baseline"
    assert window._list.selected_record().file_name == "abc.txt"
    assert window._list.isVisible() and not window._list_note.isVisible()


def test_declining_authorization_records_nothing(app, window, abc_file, db_path, monkeypatch):
    forbid_reading(monkeypatch)
    asked = authorize_nobaseline(monkeypatch, False)
    window.select_path(str(abc_file))
    window.register_without_baseline()
    assert asked == [str(abc_file)] and window._thread is None
    assert row_counts(db_path) == (0, 0)
    assert "Nothing was recorded" in window._status.text()
    assert window._list.rowCount() == 0


def test_registration_without_baseline_persists_after_restart(app, abc_file, db_path, monkeypatch):
    authorize_nobaseline(monkeypatch, True)
    first = Store.open(db_path)
    w = MainWindow(store=first)
    w.select_path(str(abc_file))
    w.register_without_baseline()
    w.close()
    first.close()
    second = Store.open(db_path)
    restarted = MainWindow(store=second)
    try:
        restarted.show()
        rows = table_rows(restarted)
        assert [r[0] for r in rows] == ["abc.txt"] and rows[0][ATTEMPT] == "No baseline"
        assert second.get_by_path(abc_file).baseline_sha256 is None
        assert row_counts(db_path) == (1, 0)
    finally:
        restarted.close()
        second.close()


def test_registering_the_same_file_again_changes_nothing(app, window, abc_file, db_path, monkeypatch):
    register_nobaseline(app, window, abc_file, monkeypatch)
    before = db_dump(db_path)
    asked = authorize_nobaseline(monkeypatch, True)
    authorize(monkeypatch, True)
    window.select_path(str(abc_file))
    window.register_without_baseline()
    assert asked == [] and "already registered without a baseline" in window._status.text()
    window.register_selected()  # the baseline route must not quietly add a baseline either
    assert window._thread is None and "already registered without a baseline" in window._status.text()
    assert db_dump(db_path) == before and row_counts(db_path) == (1, 0)


def test_existing_baseline_registration_is_untouched_by_the_new_action(app, window, abc_file, db_path, monkeypatch):
    register(app, window, abc_file, monkeypatch)
    before = db_dump(db_path)
    asked = authorize_nobaseline(monkeypatch, True)
    window.select_path(str(abc_file))
    window.register_without_baseline()
    assert asked == [] and "already registered" in window._status.text()
    assert db_dump(db_path) == before and row_counts(db_path) == (1, 1)


def test_verifying_a_file_without_a_baseline_explains_and_creates_nothing(app, window, abc_file, db_path, monkeypatch):
    register_nobaseline(app, window, abc_file, monkeypatch)
    before = db_dump(db_path)
    forbid_reading(monkeypatch)
    window.select_path(str(abc_file))
    window.verify_selected()
    assert window._thread is None  # nothing was hashed
    assert "no trusted baseline" in window._status.text()
    assert "requires an explicitly authorized trusted baseline" in window._status.text()
    assert "never creates one" in window._status.text()
    assert integrity(window) == "UNVERIFIED"
    assert db_dump(db_path) == before and row_counts(db_path) == (1, 0)
    assert table_rows(window)[0][ATTEMPT] == "No baseline"
    assert history_counts(db_path) == (0, 0, 0, 0)  # no attempt was made, so none is recorded


def test_verifying_from_the_list_a_file_without_a_baseline(app, window, abc_file, db_path, monkeypatch):
    register_nobaseline(app, window, abc_file, monkeypatch)
    before = db_dump(db_path)
    forbid_reading(monkeypatch)
    window._list.selectRow(0)
    window.verify_list_selection()
    assert window._thread is None and "no trusted baseline" in window._status.text()
    assert table_rows(window)[0][ATTEMPT] == "No baseline" and table_rows(window)[0][DEFINITIVE] == "No baseline"
    assert db_dump(db_path) == before
    assert history_counts(db_path) == (0, 0, 0, 0)


def test_both_registration_modes_work_side_by_side(app, window, tmp_path, monkeypatch, db_path):
    with_baseline = tmp_path / "with.bin"
    with_baseline.write_bytes(b"abc")
    without = tmp_path / "without.bin"
    without.write_bytes(b"hello")
    register(app, window, with_baseline, monkeypatch)
    register_nobaseline(app, window, without, monkeypatch)
    assert {r[0]: state(r[ATTEMPT]) for r in table_rows(window)} == {"with.bin": "UNVERIFIED", "without.bin": "No baseline"}
    assert row_counts(db_path) == (2, 1)
    list_verify(app, window, "with.bin")  # existing verification behaviour is unchanged
    assert {r[0]: state(r[ATTEMPT]) for r in table_rows(window)} == {"with.bin": "MATCH", "without.bin": "No baseline"}
    list_verify(app, window, "without.bin")
    assert {r[0]: state(r[ATTEMPT]) for r in table_rows(window)}["without.bin"] == "No baseline"
    assert row_counts(db_path) == (2, 1)


def test_storage_failure_leaves_no_partial_record(app, window, abc_file, store, db_path, monkeypatch):
    authorize_nobaseline(monkeypatch, True)

    def fail(path, size):
        raise StorageError("disk full (nothing was recorded)")

    monkeypatch.setattr(store, "add_registration_without_baseline", fail)
    window.select_path(str(abc_file))
    window.register_without_baseline()
    assert "Registration failed" in window._status.text()
    assert row_counts(db_path) == (0, 0) and window._list.rowCount() == 0


def test_file_that_vanishes_before_registration_records_nothing(app, window, abc_file, db_path, monkeypatch):
    authorize_nobaseline(monkeypatch, True)
    window.select_path(str(abc_file))
    abc_file.unlink()  # the test's own file disappears after it was selected
    window.register_without_baseline()
    assert "could not access the file" in window._status.text() and "Nothing was recorded" in window._status.text()
    assert row_counts(db_path) == (0, 0)


def test_a_folder_cannot_be_registered(app, window, tmp_path, db_path, monkeypatch):
    authorize_nobaseline(monkeypatch, True)
    window.select_path(str(tmp_path))
    window.register_without_baseline()
    assert "not a regular file" in window._status.text()
    assert row_counts(db_path) == (0, 0)


def test_new_action_is_unavailable_without_storage_or_while_busy(app, plain_window, abc_file, window, monkeypatch):
    asked = authorize_nobaseline(monkeypatch, True)
    plain_window.select_path(str(abc_file))
    assert not plain_window._register_nobaseline_button.isEnabled()
    plain_window.register_without_baseline()
    assert asked == [] and "unavailable" in plain_window._status.text()

    window.select_path(str(abc_file))
    monkeypatch.setattr(main_window, "hash_file", slow_hash)
    window.calculate_hash()
    assert not window._register_nobaseline_button.isEnabled()
    window.register_without_baseline()  # refused while another operation runs
    assert asked == []
    window._cancel_hashing()
    wait_until_idle(app, window)


def test_registration_without_baseline_inserts_no_baseline_row_at_the_sql_level(app, window, abc_file, store, monkeypatch):
    inserted = []

    def authorizer(action, table, *rest):
        if action == sqlite3.SQLITE_INSERT:
            inserted.append(table)
        return sqlite3.SQLITE_OK

    authorize_nobaseline(monkeypatch, True)
    window.select_path(str(abc_file))
    store._conn.set_authorizer(authorizer)
    try:
        window.register_without_baseline()
        window.verify_selected()  # and verifying afterwards still creates none
    finally:
        store._conn.set_authorizer(None)
    assert inserted == ["registered_files", "activity_log"]  # the registration and its activity entry; never a baseline


# -- Slice 6: create a baseline for an existing registration --------------------------------------------


from hash_helper.hashing import hash_file as real_hash_file  # noqa: E402
from hash_helper.storage import BaselineExistsError  # noqa: E402


def authorize_baseline(monkeypatch, answer=True):
    asked = []
    monkeypatch.setattr(
        MainWindow, "_confirm_baseline_creation", lambda self, path: asked.append(path) or answer
    )
    return asked


def make_unbaselined(app, window, path, monkeypatch, data=b"abc"):
    path.write_bytes(data)
    register_nobaseline(app, window, path, monkeypatch)
    return window._list.selected_record()


def create_baseline(app, window, name):
    window._list.selectRow(row_for(window, name))
    window.create_baseline_selected()
    wait_until_idle(app, window)


def baseline_rows(db_path):
    return db_dump(db_path)[1]


def test_create_baseline_button_is_only_enabled_for_a_registration_without_one(app, window, tmp_path, monkeypatch):
    assert window._list_baseline_button.text() == "Create Baseline…"
    assert not window._list_baseline_button.isEnabled()  # nothing selected
    with_baseline = tmp_path / "with.bin"
    with_baseline.write_bytes(b"abc")
    register(app, window, with_baseline, monkeypatch)
    window._list.selectRow(row_for(window, "with.bin"))
    assert not window._list_baseline_button.isEnabled()  # already has a baseline
    make_unbaselined(app, window, tmp_path / "without.bin", monkeypatch, b"hello")
    window._list.selectRow(row_for(window, "without.bin"))
    assert window._list_baseline_button.isEnabled()
    window._list.selectRow(row_for(window, "with.bin"))
    assert not window._list_baseline_button.isEnabled()


def test_create_baseline_is_unavailable_without_storage_or_while_busy(app, plain_window, window, abc_file, monkeypatch):
    assert not plain_window._list_baseline_button.isEnabled()
    plain_window.create_baseline_selected()
    assert plain_window._thread is None
    make_unbaselined(app, window, abc_file, monkeypatch)
    window._list.selectRow(0)
    monkeypatch.setattr(main_window, "hash_file", slow_hash)
    window.calculate_hash()
    assert not window._list_baseline_button.isEnabled()
    asked = authorize_baseline(monkeypatch, True)
    window.create_baseline_selected()
    assert asked == []
    window._cancel_hashing()
    wait_until_idle(app, window)


def test_baseline_dialog_defaults_to_cancel_and_explains_the_read(app, window, monkeypatch):
    seen = {}

    def fake_exec(self):
        seen["default"], seen["escape"] = self.defaultButton().text(), self.escapeButton().text()
        seen["buttons"] = sorted(b.text() for b in self.buttons())
        seen["text"] = self.text() + self.informativeText()
        return 0

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    assert window._confirm_baseline_creation("C:/x/f.bin") is False
    assert seen["default"] == "Cancel" and seen["escape"] == "Cancel"
    assert seen["buttons"] == ["Cancel", "Create Baseline"]
    assert "will be read now to calculate its SHA-256" in seen["text"]
    assert "not be modified" in seen["text"] and "registration is kept" in seen["text"]


def test_create_baseline_success(app, window, abc_file, store, db_path, monkeypatch):
    registered = make_unbaselined(app, window, abc_file, monkeypatch)
    assert baseline_rows(db_path) == []
    asked = authorize_baseline(monkeypatch, True)
    create_baseline(app, window, "abc.txt")
    assert asked == [str(abc_file)]
    record = store.get_by_path(abc_file)
    assert (record.id, record.registered_at, record.size_bytes) == (registered.id, registered.registered_at, 3)
    assert record.baseline_sha256 == ABC
    assert row_counts(db_path) == (1, 1)
    assert "Baseline created" in window._status.text() and "UNVERIFIED" in window._status.text()
    assert window._digest.text() == ABC and window._values["Baseline SHA-256"].text() == ABC
    assert window._values["Integrity status"].text().startswith("UNVERIFIED")
    rows = table_rows(window)
    assert [r[0] for r in rows] == ["abc.txt"] and rows[0][ATTEMPT] == "UNVERIFIED (never attempted)" and rows[0][DEFINITIVE] == "None yet"
    assert window._list.selected_id() == registered.id
    assert not window._list_baseline_button.isEnabled()  # now it has one
    assert abc_file.read_bytes() == b"abc"


def test_file_can_be_verified_normally_after_baseline_creation(app, window, abc_file, db_path, monkeypatch):
    make_unbaselined(app, window, abc_file, monkeypatch)
    authorize_baseline(monkeypatch, True)
    create_baseline(app, window, "abc.txt")
    before = baseline_rows(db_path)
    list_verify(app, window, "abc.txt")
    assert state(table_rows(window)[0][ATTEMPT]) == "MATCH" and integrity(window).startswith("MATCH")
    abc_file.write_bytes(b"abd")
    list_verify(app, window, "abc.txt")
    assert state(table_rows(window)[0][ATTEMPT]) == "CHANGED"
    verify(app, window, abc_file)  # the top button works too
    assert integrity(window).startswith("CHANGED")
    assert baseline_rows(db_path) == before


def test_changed_message_uses_the_size_from_when_the_baseline_was_created(app, window, abc_file, monkeypatch):
    make_unbaselined(app, window, abc_file, monkeypatch, b"abc")
    abc_file.write_bytes(b"grown to 11")  # edited before the baseline is authorized
    authorize_baseline(monkeypatch, True)
    create_baseline(app, window, "abc.txt")
    abc_file.write_bytes(b"x")
    list_verify(app, window, "abc.txt")
    assert "Size when the baseline was created: 11 bytes" in window._status.text()


def test_declining_authorization_creates_nothing(app, window, abc_file, db_path, monkeypatch):
    make_unbaselined(app, window, abc_file, monkeypatch)
    before = db_dump(db_path)
    forbid_reading(monkeypatch)
    asked = authorize_baseline(monkeypatch, False)
    window._list.selectRow(0)
    window.create_baseline_selected()
    assert asked == [str(abc_file)] and window._thread is None  # nothing was even hashed
    assert "cancelled" in window._status.text() and "Nothing was recorded" in window._status.text()
    assert db_dump(db_path) == before


def test_no_row_selected_does_nothing(app, window, abc_file, monkeypatch):
    make_unbaselined(app, window, abc_file, monkeypatch)
    window._list.clearSelection()
    asked = authorize_baseline(monkeypatch, True)
    window.create_baseline_selected()
    assert asked == [] and "Select a registered file" in window._status.text()


def test_existing_baseline_is_protected_even_if_the_list_is_stale(app, window, store, tmp_path, db_path, monkeypatch):
    registered = make_unbaselined(app, window, tmp_path / "late.bin", monkeypatch)
    window._list.selectRow(0)
    other = tmp_path / "late.bin"
    store.add_initial_baseline(registered.id, real_hash_file(other))
    before = db_dump(db_path)  # the list still shows the row as baseline-free
    asked = authorize_baseline(monkeypatch, True)
    forbid_reading(monkeypatch)
    window.create_baseline_selected()
    assert asked == [] and window._thread is None  # no prompt, nothing hashed
    assert "already has a baseline" in window._status.text()
    assert db_dump(db_path) == before


def test_a_baseline_appearing_during_hashing_is_not_overwritten(app, window, abc_file, store, db_path, monkeypatch):
    make_unbaselined(app, window, abc_file, monkeypatch)
    authorize_baseline(monkeypatch, True)

    def lose_the_race(file_id, result):
        raise BaselineExistsError("This registration already has a baseline. It was not changed.")

    monkeypatch.setattr(store, "add_initial_baseline", lose_the_race)
    create_baseline(app, window, "abc.txt")
    assert "already has a baseline" in window._status.text()
    assert window._digest.text() == "" and row_counts(db_path) == (1, 0)


def test_missing_file_creates_no_baseline(app, window, abc_file, db_path, monkeypatch):
    make_unbaselined(app, window, abc_file, monkeypatch)
    before = db_dump(db_path)
    abc_file.unlink()
    authorize_baseline(monkeypatch, True)
    create_baseline(app, window, "abc.txt")
    assert "Baseline creation failed" in window._status.text() and "File not found" in window._status.text()
    assert "registration is unchanged" in window._status.text()
    assert db_dump(db_path) == before and window._digest.text() == ""


@pytest.mark.parametrize(
    "reason, text",
    [
        ("inaccessible", "Access denied"),
        ("read_error", "Could not read"),
        ("changed", "The file changed while it was being read, so no hash was produced."),
    ],
)
def test_unreadable_or_changing_file_creates_no_baseline(app, window, abc_file, db_path, monkeypatch, reason, text):
    make_unbaselined(app, window, abc_file, monkeypatch)
    before = db_dump(db_path)
    authorize_baseline(monkeypatch, True)
    monkeypatch.setattr(main_window, "hash_file", lambda *a, **k: (_ for _ in ()).throw(HashingError(text, reason)))
    create_baseline(app, window, "abc.txt")
    assert "Baseline creation failed" in window._status.text() and text in window._status.text()
    assert db_dump(db_path) == before and window._digest.text() == ""
    assert window._select_button.isEnabled()


def test_file_changed_during_real_hashing_creates_no_baseline(app, window, tmp_path, db_path, monkeypatch):
    """The real hashing code's change detection, not a mock."""
    path = tmp_path / "moving.bin"
    make_unbaselined(app, window, path, monkeypatch, b"a" * 30_000)
    os.utime(path, ns=(1_500_000_000_000_000_000,) * 2)
    before = db_dump(db_path)
    from hash_helper import hashing as real_hashing

    real = real_hashing.hash_file

    def hashing_while_edited(p, **kwargs):
        progress = kwargs.get("progress_callback")
        fired = []

        def edit(done, total):
            if done >= 10_000 and not fired:
                fired.append(1)
                with open(path, "r+b") as f:  # the test's own file changes mid-read
                    f.seek(20_000)
                    f.write(b"ZZZZ")
            if progress:
                progress(done, total)

        return real(p, chunk_size=10_000, progress_callback=edit, cancel_check=kwargs.get("cancel_check"))

    monkeypatch.setattr(main_window, "hash_file", hashing_while_edited)
    authorize_baseline(monkeypatch, True)
    create_baseline(app, window, "moving.bin")
    assert "changed while it was being read" in window._status.text()
    assert db_dump(db_path) == before


def test_unexpected_error_creates_no_baseline(app, window, abc_file, db_path, monkeypatch):
    make_unbaselined(app, window, abc_file, monkeypatch)
    before = db_dump(db_path)
    authorize_baseline(monkeypatch, True)
    monkeypatch.setattr(main_window, "hash_file", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    create_baseline(app, window, "abc.txt")
    assert "Baseline creation failed" in window._status.text()
    assert db_dump(db_path) == before


def test_cancelling_while_hashing_creates_nothing(app, window, abc_file, db_path, monkeypatch):
    make_unbaselined(app, window, abc_file, monkeypatch)
    before = db_dump(db_path)
    authorize_baseline(monkeypatch, True)
    monkeypatch.setattr(main_window, "hash_file", slow_hash)
    window._list.selectRow(0)
    window.create_baseline_selected()
    assert window._cancel_button.isEnabled() and not window._list.isEnabled()
    window._cancel_hashing()
    wait_until_idle(app, window)
    assert "Cancelled" in window._status.text() and "No baseline was created" in window._status.text()
    assert db_dump(db_path) == before
    assert window._list_baseline_button.isEnabled()  # still available afterwards


def test_closing_the_window_while_hashing_creates_nothing(app, store, abc_file, db_path, monkeypatch):
    authorize_nobaseline(monkeypatch, True)
    w = MainWindow(store=store)
    w.select_path(str(abc_file))
    w.register_without_baseline()
    before = db_dump(db_path)
    authorize_baseline(monkeypatch, True)
    monkeypatch.setattr(main_window, "hash_file", slow_hash)
    w._list.selectRow(0)
    w.create_baseline_selected()
    w.close()
    for _ in range(50):
        app.processEvents()
        time.sleep(0.002)
    assert db_dump(db_path) == before


def test_storage_failure_creates_no_baseline(app, window, abc_file, store, db_path, monkeypatch):
    make_unbaselined(app, window, abc_file, monkeypatch)
    before = db_dump(db_path)
    authorize_baseline(monkeypatch, True)

    def fail(file_id, result):
        raise StorageError("disk full (nothing was recorded)")

    monkeypatch.setattr(store, "add_initial_baseline", fail)
    create_baseline(app, window, "abc.txt")
    assert "Baseline creation failed" in window._status.text() and "Nothing was recorded" in window._status.text()
    assert window._digest.text() == "" and db_dump(db_path) == before


def test_baseline_persists_across_restart_and_verifies(app, abc_file, db_path, monkeypatch):
    authorize_nobaseline(monkeypatch, True)
    authorize_baseline(monkeypatch, True)
    first = Store.open(db_path)
    w = MainWindow(store=first)
    w.select_path(str(abc_file))
    w.register_without_baseline()
    create_baseline(app, w, "abc.txt")
    w.close()
    first.close()
    second = Store.open(db_path)
    restarted = MainWindow(store=second)
    try:
        restarted.show()
        assert table_rows(restarted)[0][ATTEMPT] == "UNVERIFIED (never attempted)"
        restarted._list.selectRow(0)
        assert not restarted._list_baseline_button.isEnabled()  # the baseline survived the restart
        list_verify(app, restarted, "abc.txt")
        assert state(table_rows(restarted)[0][ATTEMPT]) == "MATCH"
        assert row_counts(db_path) == (1, 1)
    finally:
        restarted.close()
        second.close()


def test_creating_a_baseline_never_touches_other_registrations(app, window, tmp_path, db_path, monkeypatch):
    a = tmp_path / "a.bin"
    a.write_bytes(b"abc")
    register(app, window, a, monkeypatch)
    make_unbaselined(app, window, tmp_path / "b.bin", monkeypatch, b"hello")
    a_rows = [r for r in baseline_rows(db_path)]
    authorize_baseline(monkeypatch, True)
    create_baseline(app, window, "b.bin")
    after = baseline_rows(db_path)
    assert after[: len(a_rows)] == a_rows and len(after) == 2  # a's baseline row is byte-for-byte the same


def test_no_baseline_can_be_created_for_an_unregistered_file(app, window, abc_file, db_path, monkeypatch):
    asked = authorize_baseline(monkeypatch, True)
    window.select_path(str(abc_file))  # chosen with the file dialog, never registered
    window.create_baseline_selected()
    assert asked == [] and window._thread is None
    assert "Select a registered file" in window._status.text()
    assert row_counts(db_path) == (0, 0)


def test_baseline_creation_does_not_modify_the_file(app, window, tmp_path, monkeypatch):
    path = tmp_path / "keep" / "track.bin"
    path.parent.mkdir()
    make_unbaselined(app, window, path, monkeypatch, os.urandom(30_000))
    os.chmod(path, 0o444)
    try:
        snap = lambda: (path.read_bytes(), os.stat(path).st_mtime_ns, os.stat(path).st_mode, sorted(os.listdir(path.parent)))
        before = snap()
        authorize_baseline(monkeypatch, True)
        create_baseline(app, window, "track.bin")
        assert "Baseline created" in window._status.text() and snap() == before
    finally:
        os.chmod(path, 0o666)


def test_baseline_rows_are_only_written_by_the_authorized_operation(app, window, store, abc_file, monkeypatch):
    """Everything except an authorized Create Baseline must never write to the baselines table."""
    inserted_into_baselines = []

    def authorizer(action, table, *rest):
        if action in (sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
            inserted_into_baselines.append(("forbidden", action, table))
        if action == sqlite3.SQLITE_INSERT and table == "baselines":
            inserted_into_baselines.append(("insert", table))
        return sqlite3.SQLITE_OK

    store._conn.set_authorizer(authorizer)
    try:
        make_unbaselined(app, window, abc_file, monkeypatch)  # registration without a baseline
        window.select_path(str(abc_file))
        window.verify_selected()  # refused, creates nothing
        window.calculate_hash()
        wait_until_idle(app, window)  # plain hashing
        window.register_selected()  # refused: already registered
        list_verify(app, window, "abc.txt")  # refused
        window.refresh_list()
        authorize_baseline(monkeypatch, False)
        window._list.selectRow(0)
        window.create_baseline_selected()  # declined
        assert inserted_into_baselines == []
        authorize_baseline(monkeypatch, True)
        create_baseline(app, window, "abc.txt")  # the one authorized operation
    finally:
        store._conn.set_authorizer(None)
    assert inserted_into_baselines == [("insert", "baselines")]


def test_messages_point_to_create_baseline(app, window, abc_file, monkeypatch):
    make_unbaselined(app, window, abc_file, monkeypatch)
    window.select_path(str(abc_file))
    window.verify_selected()
    assert "Create Baseline…" in window._status.text()
    window.register_selected()
    assert "already registered without a baseline" in window._status.text()
    assert "Create Baseline…" in window._status.text()


def test_failure_messages_read_as_separate_sentences(app, window, abc_file, monkeypatch):
    make_unbaselined(app, window, abc_file, monkeypatch)
    abc_file.unlink()
    authorize_baseline(monkeypatch, True)
    create_baseline(app, window, "abc.txt")
    assert "abc.txt. No baseline was created" in window._status.text()  # a full stop after the file name
    assert main_window._sentence("Done.") == "Done." and main_window._sentence("File not found: x") == "File not found: x."


# -- baseline provenance and migration, through the window -------------------------------------------

import hashlib  # noqa: E402

from hash_helper.storage import path_key  # noqa: E402
from v2_database import V2_SCHEMA  # noqa: E402


def db_origins(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(
            "SELECT f.file_name, b.origin FROM baselines b JOIN registered_files f ON f.id = b.file_id ORDER BY b.id"
        ).fetchall()
    finally:
        conn.close()


def test_each_gui_workflow_records_its_own_baseline_origin(app, window, tmp_path, db_path, monkeypatch):
    at_registration = tmp_path / "at_registration.bin"
    at_registration.write_bytes(b"abc")
    register(app, window, at_registration, monkeypatch)
    later = tmp_path / "later.bin"
    make_unbaselined(app, window, later, monkeypatch, b"hello")
    never = tmp_path / "never.bin"
    make_unbaselined(app, window, never, monkeypatch, b"zzz")
    assert db_origins(db_path) == [("at_registration.bin", "initial_registration")]
    authorize_baseline(monkeypatch, True)
    create_baseline(app, window, "later.bin")
    assert db_origins(db_path) == [
        ("at_registration.bin", "initial_registration"),
        ("later.bin", "explicit_later_creation"),
    ]  # never.bin has no baseline, hence no origin
    assert row_counts(db_path) == (3, 2)


def make_v2_library(db_path, files):
    """A populated schema-2 database whose registered files really exist (synthetic, in tmp)."""
    conn = sqlite3.connect(db_path)
    conn.executescript(V2_SCHEMA)
    for i, (path, data, with_baseline) in enumerate(files, start=1):
        path.write_bytes(data)
        conn.execute(
            "INSERT INTO registered_files VALUES (?,?,?,?,?,?)",
            (i, str(path), path_key(path), path.name, len(data), "2026-11-20T09:00:00+00:00"),
        )
        if with_baseline:
            conn.execute(
                "INSERT INTO baselines VALUES (?,?,?,?,?,?,?)",
                (i, i, "SHA-256", hashlib.sha256(data).hexdigest(), len(data),
                 "2026-11-20T09:00:00+00:00", "initial_registration"),
            )
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    conn.close()


def test_window_opens_a_migrated_database_and_everything_still_works(app, tmp_path, monkeypatch):
    db_path = tmp_path / "old" / "hash_helper.db"
    db_path.parent.mkdir()
    old_a, old_b = tmp_path / "old_a.bin", tmp_path / "old_b.bin"
    make_v2_library(db_path, [(old_a, b"abc", True), (old_b, b"hello", False)])
    store = Store.open(db_path)
    w = MainWindow(store=store)
    try:
        w.show()
        assert "upgraded from schema version 2 to 5" in w._status.text()
        assert "No registrations or baselines were changed" in w._status.text()
        assert {r[0]: state(r[ATTEMPT]) for r in table_rows(w)} == {"old_a.bin": "UNVERIFIED", "old_b.bin": "No baseline"}
        list_verify(app, w, "old_a.bin")  # the migrated baseline verifies normally
        assert state(table_rows(w)[row_for(w, "old_a.bin")][ATTEMPT]) == "MATCH"
        authorize_baseline(monkeypatch, True)  # and the baseline-less registration can get its baseline
        create_baseline(app, w, "old_b.bin")
        assert "Baseline created" in w._status.text()
        assert db_origins(db_path) == [("old_a.bin", "initial_registration"), ("old_b.bin", "explicit_later_creation")]
        list_verify(app, w, "old_b.bin")
        assert state(table_rows(w)[row_for(w, "old_b.bin")][ATTEMPT]) == "MATCH"
    finally:
        w.close()
        store.close()


def test_no_upgrade_notice_for_a_fresh_or_already_current_database(app, store, window):
    assert "upgraded" not in window._status.text()
    assert window._status.text() == "Select a file to review it."


# -- Slice 7: folder discovery and preview ------------------------------------------------------------------------

import subprocess  # noqa: E402

from hash_helper import discovery, discovery_view  # noqa: E402
from hash_helper.discovery import DiscoveredFile, DiscoveryResult  # noqa: E402


def make_folder(tmp_path, name="library"):
    root = tmp_path / name
    for relative, data in {
        "a.txt": b"abc",
        "README": b"no extension",
        "disc1/track1.flac": b"flac one",
        "disc1/track2.mp3": b"mp3 two",
        "disc2/deeper/x.dat": b"x",
    }.items():
        p = root / relative
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(data)
    (root / "empty").mkdir()
    return root


def scan(app, window, folder):
    window.discover_folder(str(folder))
    wait_until_idle(app, window)


def disc_rows(window):
    t = window._discovery_table
    return [[t.cell_text(r, c) for c in range(t.columnCount())] for r in range(t.rowCount())]


def disc_row(window, name):
    return next(r for r in disc_rows(window) if r[0] == name)


def select_disc(window, name):
    t = window._discovery_table
    t.selectRow(next(i for i in range(t.rowCount()) if t.cell_text(i, 0) == name))


def tree_snapshot(root):
    out = {}
    for current, dirs, files in os.walk(root):
        for n in dirs + files:
            p = os.path.join(current, n)
            out[os.path.relpath(p, root)] = (os.stat(p).st_mtime_ns, open(p, "rb").read() if os.path.isfile(p) else None)
    return out


def test_initial_discovery_state(app, window):
    assert window._discover_button.text() == "Discover Folder…" and window._discover_button.isEnabled()
    assert not window._hidden_checkbox.isChecked()
    assert "nothing is read, hashed, registered, or stored" in window._discovery_note.text()
    assert window._discovery_pages.currentIndex() == 0 and window._discovery_kind == "initial"  # the empty state, not a table
    assert window._discovery_state.action_button().text() == "Discover Folder…"
    assert window._discovery_table.rowCount() == 0
    assert not window._register_with_baseline_button.isEnabled() and not window._register_without_baseline_button.isEnabled()


def test_folder_dialog_cancel_does_nothing(app, window, monkeypatch):
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: "")
    window.choose_folder()
    assert window._thread is None and window._discovery_table.rowCount() == 0


def test_folder_dialog_selection_starts_a_scan(app, window, tmp_path, monkeypatch):
    folder = make_folder(tmp_path)
    monkeypatch.setattr(QFileDialog, "getExistingDirectory", lambda *a, **k: str(folder))
    window.choose_folder()
    wait_until_idle(app, window)
    assert len(disc_rows(window)) == 5


def test_scan_shows_every_file_with_its_details_and_registers_nothing(app, window, tmp_path, db_path, monkeypatch):
    folder = make_folder(tmp_path)
    forbid_reading(monkeypatch)  # discovery must never read or hash a file
    before = tree_snapshot(folder)
    scan(app, window, folder)
    rows = disc_rows(window)
    assert sorted(r[0] for r in rows) == ["README", "a.txt", "track1.flac", "track2.mp3", "x.dat"]
    a = disc_row(window, "a.txt")
    assert a[1] == str(folder / "a.txt") and a[2] == "3 bytes" and a[3] == "Found" and a[4] and a[5] == "Not registered"
    assert window._tabs.currentWidget() is window._discovery_box
    assert "Found 5 files in 5 folders" in window._discovery_summary.text()  # library, disc1, disc2, deeper, empty
    assert "nothing is read, hashed, registered, or stored" in window._discovery_note.text()  # always on the page
    assert window._discovery_pages.currentIndex() == 1 and window._discovery_path.toPlainText() == str(folder)
    assert row_counts(db_path) == (0, 0) and window._list.rowCount() == 0  # nothing registered automatically
    assert tree_snapshot(folder) == before  # and no file was touched


def test_an_empty_folder_gives_an_empty_state(app, window, tmp_path):
    empty = tmp_path / "nothing"
    empty.mkdir()
    scan(app, window, empty)
    assert window._discovery_table.rowCount() == 0
    assert "No files were found" in window._discovery_summary.text()


def test_a_missing_or_invalid_folder_is_reported(app, window, tmp_path):
    scan(app, window, tmp_path / "does_not_exist")
    assert "Discovery could not start" in window._discovery_summary.text() and "not found" in window._discovery_summary.text()
    plain = tmp_path / "file.txt"
    plain.write_bytes(b"x")
    scan(app, window, plain)
    assert "not a folder" in window._discovery_summary.text()
    assert window._discovery_table.rowCount() == 0 and window._select_button.isEnabled()


def test_hidden_files_are_left_out_unless_requested(app, window, tmp_path):
    folder = make_folder(tmp_path)
    hidden = folder / ("secret.txt" if os.name == "nt" else ".secret.txt")
    hidden.write_bytes(b"h")
    if os.name == "nt":
        import ctypes

        assert ctypes.windll.kernel32.SetFileAttributesW(str(hidden), 0x2)
    scan(app, window, folder)
    assert hidden.name not in [r[0] for r in disc_rows(window)]
    assert "1 hidden entry not included" in window._discovery_summary.text()
    window._hidden_checkbox.setChecked(True)
    scan(app, window, folder)
    assert hidden.name in [r[0] for r in disc_rows(window)]
    assert "hidden entry" not in window._discovery_summary.text()


def test_skipped_entries_are_listed_with_their_reason_and_cannot_be_registered(app, window, tmp_path, monkeypatch):
    folder = make_folder(tmp_path)
    locked = str(folder / "disc1")
    real = os.scandir

    def deny(path):
        if path == locked:
            raise PermissionError(13, "Access is denied")
        return real(path)

    monkeypatch.setattr(discovery.os, "scandir", deny)
    scan(app, window, folder)
    skipped = disc_row(window, "disc1")
    assert skipped[3] == "Skipped: folder not accessible" and "Access is denied" in skipped[4] and skipped[5] == "—"
    assert "1 entry skipped" in window._discovery_summary.text()
    assert {"track1.flac", "track2.mp3"}.isdisjoint(r[0] for r in disc_rows(window))  # only that subtree is missing
    assert {"a.txt", "README", "x.dat"} <= {r[0] for r in disc_rows(window)}
    select_disc(window, "disc1")
    assert not window._register_with_baseline_button.isEnabled() and not window._register_without_baseline_button.isEnabled()
    window.register_discovered(True)
    assert "Select a discovered file" in window._status.text()


@pytest.mark.skipif(os.name != "nt", reason="Windows junctions")
def test_a_junction_is_skipped_and_nothing_outside_the_folder_appears(app, window, tmp_path):
    folder = make_folder(tmp_path)
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret.txt").write_bytes(b"s")
    link = folder / "shortcut"
    out = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(outside)], capture_output=True, text=True)
    if out.returncode != 0:
        pytest.skip("cannot create a junction here")
    try:
        scan(app, window, folder)
        names = [r[0] for r in disc_rows(window)]
        assert "secret.txt" not in names
        row = disc_row(window, "shortcut")
        assert row[3] == "Skipped: link or reparse point"
        assert len([n for n in names if n != "shortcut"]) == 5  # the five real files, once each
    finally:
        os.rmdir(link)  # removes only the link


def test_a_junction_cannot_be_chosen_as_the_folder(app, window, tmp_path):
    if os.name != "nt":
        pytest.skip("Windows junctions")
    real = make_folder(tmp_path)
    link = tmp_path / "linkroot"
    out = subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(real)], capture_output=True, text=True)
    if out.returncode != 0:
        pytest.skip("cannot create a junction here")
    try:
        scan(app, window, link)
        assert "Discovery could not start" in window._discovery_summary.text() and "junction" in window._discovery_summary.text()
        assert window._discovery_table.rowCount() == 0
    finally:
        os.rmdir(link)


def slow_discover(root, include_hidden=False, cancel_check=None, progress_callback=None):
    result = DiscoveryResult(root=root)
    result.files.append(DiscoveredFile("partial.txt", os.path.join(root, "partial.txt"), 1, "details"))
    result.folders_scanned = 1
    if progress_callback:
        progress_callback(1, 1, root)
    while not cancel_check():
        time.sleep(0.005)
    result.cancelled = True
    return result


def test_a_scan_can_be_cancelled_and_shows_partial_results_as_incomplete(app, window, tmp_path, db_path, monkeypatch):
    monkeypatch.setattr(discovery_view, "discover", slow_discover)
    window.discover_folder(str(tmp_path))
    app.processEvents()
    assert window._thread is not None and window._cancel_button.isEnabled()
    assert window._progress.maximum() == 0  # a busy indicator while scanning
    window._cancel_hashing()
    wait_until_idle(app, window)
    assert "Scan cancelled, so the results are incomplete" in window._discovery_summary.text()
    assert [r[0] for r in disc_rows(window)] == ["partial.txt"]
    assert row_counts(db_path) == (0, 0) and window._select_button.isEnabled()
    assert window._progress.maximum() == 100  # restored for the other operations


def test_everything_is_locked_while_scanning(app, window, tmp_path, monkeypatch):
    monkeypatch.setattr(discovery_view, "discover", slow_discover)
    window.discover_folder(str(tmp_path))
    app.processEvents()
    thread = window._thread
    for control in (window._select_button, window._discover_button, window._hidden_checkbox, window._discovery_table,
                    window._list, window._list_refresh_button, window._register_button, window._hash_button):
        assert not control.isEnabled()
    window.discover_folder(str(tmp_path))  # a second scan must not start
    window.select_path(str(tmp_path))
    assert window._thread is thread
    window._cancel_hashing()
    wait_until_idle(app, window)
    assert window._discover_button.isEnabled() and window._hidden_checkbox.isEnabled()


def test_an_unexpected_scan_error_is_reported_without_crashing(app, window, tmp_path, monkeypatch):
    monkeypatch.setattr(discovery_view, "discover", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    scan(app, window, tmp_path)
    assert "Discovery failed" in window._discovery_summary.text() and "boom" in window._discovery_summary.text()
    assert window._discover_button.isEnabled()


def test_scanning_never_writes_to_the_database_or_reads_files(app, window, store, tmp_path, monkeypatch):
    folder = make_folder(tmp_path)
    forbid_reading(monkeypatch)
    attempts = []
    writes = {sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE, sqlite3.SQLITE_CREATE_TABLE,
              sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_ALTER_TABLE, sqlite3.SQLITE_TRANSACTION}

    def authorizer(action, *args):
        if action in writes:
            attempts.append(action)
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    store._conn.set_authorizer(authorizer)
    try:
        scan(app, window, folder)
        select_disc(window, "a.txt")
    finally:
        store._conn.set_authorizer(None)
    assert len(disc_rows(window)) == 5 and attempts == []


def test_closing_during_a_scan_is_safe(app, store, tmp_path, monkeypatch):
    monkeypatch.setattr(discovery_view, "discover", slow_discover)
    w = MainWindow(store=store)
    w.show()
    w.discover_folder(str(tmp_path))
    w.close()
    for _ in range(50):
        app.processEvents()
        time.sleep(0.002)
    assert w._thread is None


# individual registration of discovered files

def test_selecting_a_discovered_file_enables_the_registration_buttons(app, window, tmp_path):
    scan(app, window, make_folder(tmp_path))
    assert not window._register_with_baseline_button.isEnabled()
    select_disc(window, "a.txt")
    assert window._register_with_baseline_button.isEnabled() and window._register_without_baseline_button.isEnabled()


def test_register_discovered_file_with_a_baseline(app, window, store, tmp_path, db_path, monkeypatch):
    folder = make_folder(tmp_path)
    scan(app, window, folder)
    asked = authorize(monkeypatch, True)
    select_disc(window, "a.txt")
    window.register_discovered(True)
    wait_until_idle(app, window)
    assert asked == [str(folder / "a.txt")]  # the existing authorization dialog was used
    record = store.get_by_path(folder / "a.txt")
    assert record is not None and record.baseline_sha256 == ABC
    assert row_counts(db_path) == (1, 1)  # exactly the one file the user chose
    assert disc_row(window, "a.txt")[5] == "Registered, with baseline"
    assert disc_row(window, "README")[5] == "Not registered"  # the rest of the folder is untouched
    assert [r[0] for r in table_rows(window)] == ["a.txt"] and table_rows(window)[0][ATTEMPT] == "UNVERIFIED (never attempted)"
    assert not window._register_with_baseline_button.isEnabled()  # now it is registered


def test_register_discovered_file_without_a_baseline(app, window, store, tmp_path, db_path, monkeypatch):
    folder = make_folder(tmp_path)
    scan(app, window, folder)
    forbid_reading(monkeypatch)  # registering without a baseline never reads the file
    asked = authorize_nobaseline(monkeypatch, True)
    select_disc(window, "README")
    window.register_discovered(False)
    assert asked == [str(folder / "README")]
    assert store.get_by_path(folder / "README").baseline_sha256 is None
    assert row_counts(db_path) == (1, 0)
    assert disc_row(window, "README")[5] == "Registered, no baseline"
    assert [r[0] for r in table_rows(window)] == ["README"] and table_rows(window)[0][ATTEMPT] == "No baseline"


def test_declining_authorization_registers_nothing(app, window, tmp_path, db_path, monkeypatch):
    scan(app, window, make_folder(tmp_path))
    authorize(monkeypatch, False)
    authorize_nobaseline(monkeypatch, False)
    select_disc(window, "a.txt")
    window.register_discovered(True)
    window.register_discovered(False)
    assert row_counts(db_path) == (0, 0) and disc_row(window, "a.txt")[5] == "Not registered"
    assert "Nothing was recorded" in window._status.text()


def test_registration_is_never_offered_without_an_explicit_choice(app, window, tmp_path, db_path):
    scan(app, window, make_folder(tmp_path))
    window.register_discovered(True)  # nothing selected
    assert "Select a discovered file" in window._status.text() and row_counts(db_path) == (0, 0)


def test_a_file_registered_before_the_scan_is_shown_as_registered(app, window, store, tmp_path, monkeypatch):
    folder = make_folder(tmp_path)
    add_to_library(store, folder / "a.txt", b"abc")
    window.refresh_list()
    scan(app, window, folder)
    assert disc_row(window, "a.txt")[5] == "Registered, with baseline"
    select_disc(window, "a.txt")
    assert not window._register_with_baseline_button.isEnabled()
    asked = authorize(monkeypatch, True)
    window.register_discovered(True)  # a direct call is refused too
    assert asked == [] and "already registered" in window._status.text()


def test_a_file_that_vanished_since_the_scan_is_not_registered(app, window, tmp_path, db_path, monkeypatch):
    folder = make_folder(tmp_path)
    scan(app, window, folder)
    (folder / "a.txt").unlink()  # the test's own synthetic file
    asked = authorize(monkeypatch, True)
    select_disc(window, "a.txt")
    window.register_discovered(True)
    assert asked == [] and "Could not access the file" in window._status.text()
    assert row_counts(db_path) == (0, 0)


def test_registered_discovered_files_work_with_the_list_and_verification(app, window, store, tmp_path, monkeypatch):
    folder = make_folder(tmp_path)
    scan(app, window, folder)
    authorize(monkeypatch, True)
    select_disc(window, "a.txt")
    window.register_discovered(True)
    wait_until_idle(app, window)
    list_verify(app, window, "a.txt")
    assert state(table_rows(window)[0][ATTEMPT]) == "MATCH"
    (folder / "a.txt").write_bytes(b"abd")
    list_verify(app, window, "a.txt")
    assert state(table_rows(window)[0][ATTEMPT]) == "CHANGED"


def test_creating_a_baseline_later_updates_the_discovery_preview(app, window, tmp_path, monkeypatch):
    folder = make_folder(tmp_path)
    scan(app, window, folder)
    authorize_nobaseline(monkeypatch, True)
    select_disc(window, "a.txt")
    window.register_discovered(False)
    assert disc_row(window, "a.txt")[5] == "Registered, no baseline"
    authorize_baseline(monkeypatch, True)
    create_baseline(app, window, "a.txt")
    assert disc_row(window, "a.txt")[5] == "Registered, with baseline"


def test_a_rescan_reflects_what_is_registered(app, window, tmp_path, monkeypatch):
    folder = make_folder(tmp_path)
    scan(app, window, folder)
    authorize(monkeypatch, True)
    select_disc(window, "a.txt")
    window.register_discovered(True)
    wait_until_idle(app, window)
    scan(app, window, folder)
    assert disc_row(window, "a.txt")[5] == "Registered, with baseline" and disc_row(window, "README")[5] == "Not registered"


def test_registration_buttons_are_unavailable_without_storage(app, plain_window, tmp_path):
    scan(app, plain_window, make_folder(tmp_path))
    select_disc(plain_window, "a.txt")
    assert not plain_window._register_with_baseline_button.isEnabled()
    plain_window.register_discovered(True)
    assert plain_window._thread is None


# -- Slice 8: reviewed batch registration ---------------------------------------------------------------------------------


def wait_batch(app, window, timeout=20.0):
    deadline = time.monotonic() + timeout
    while window._batch is not None:
        app.processEvents()
        assert time.monotonic() < deadline, "the batch did not finish"
        time.sleep(0.003)
    app.processEvents()


def select_rows(window, *names):
    t = window._discovery_table
    t.clearSelection()
    t.setSelectionMode(t.SelectionMode.MultiSelection)  # programmatic multi-select without modifier keys
    for name in names:
        t.selectRow(next(i for i in range(t.rowCount()) if t.cell_text(i, 0) == name))
    t.setSelectionMode(t.SelectionMode.ExtendedSelection)


def authorize_batch(monkeypatch, answer=True):
    asked = []
    monkeypatch.setattr(
        MainWindow, "_confirm_batch", lambda self, with_baseline, count: asked.append((with_baseline, count)) or answer
    )
    return asked


def batch_cell(window, name):
    return disc_row(window, name)[6]


def library_with_batch_candidates(tmp_path):
    folder = make_folder(tmp_path)  # a.txt, README, disc1/track1.flac, disc1/track2.mp3, disc2/deeper/x.dat
    return folder


# multi-selection and counts

def test_discovery_supports_selecting_several_files_and_counts_them(app, window, tmp_path):
    scan(app, window, library_with_batch_candidates(tmp_path))
    assert window._selection_label.text() == "0 selected"
    select_rows(window, "a.txt", "README", "x.dat")
    t = window._discovery_table
    assert (t.selected_count(), len(t.selected_eligible_files()), t.eligible_count()) == (3, 3, 5)
    assert window._selection_label.text() == "3 selected"  # all three can be registered, so nothing more is said


def test_select_all_selects_only_eligible_files_and_clear_selection_empties_it(app, window, store, tmp_path, monkeypatch):
    folder = library_with_batch_candidates(tmp_path)
    add_to_library(store, folder / "a.txt", b"abc")  # already registered
    locked = str(folder / "disc1")
    real = os.scandir
    monkeypatch.setattr(
        discovery.os, "scandir",
        lambda p: (_ for _ in ()).throw(PermissionError(13, "denied")) if p == locked else real(p),
    )
    scan(app, window, folder)  # disc1 is skipped (its files are never listed); a.txt is already registered
    t = window._discovery_table
    assert sorted(r[0] for r in disc_rows(window)) == ["README", "a.txt", "disc1", "x.dat"]
    assert t.eligible_count() == 2  # README and x.dat only
    window.select_all_discovered()
    assert t.selected_count() == 2
    assert sorted(f.name for f in t.selected_eligible_files()) == ["README", "x.dat"]
    selected_rows = {r for r in range(t.rowCount()) if t.selectionModel().isRowSelected(r)}
    assert {t.cell_text(r, 0) for r in selected_rows} == {"README", "x.dat"}  # not a.txt, not the skipped folder
    window.clear_discovery_selection()
    assert t.selected_count() == 0 and window._selection_label.text() == "0 selected"
    assert not window._clear_selection_button.isEnabled()


def test_nothing_is_selected_or_registered_automatically(app, window, tmp_path, db_path):
    scan(app, window, library_with_batch_candidates(tmp_path))
    t = window._discovery_table
    assert t.selected_count() == 0 and not window._register_with_baseline_button.isEnabled() and not window._register_without_baseline_button.isEnabled()
    window.select_all_discovered()  # selecting is not registering
    assert row_counts(db_path) == (0, 0) and window._batch is None
    assert window._register_with_baseline_button.isEnabled() and window._register_without_baseline_button.isEnabled()


def test_ineligible_rows_can_be_selected_but_are_never_part_of_a_batch(app, window, store, tmp_path):
    folder = library_with_batch_candidates(tmp_path)
    add_to_library(store, folder / "a.txt", b"abc")
    scan(app, window, folder)
    select_rows(window, "a.txt", "README")
    t = window._discovery_table
    assert t.selected_count() == 2 and [f.name for f in t.selected_eligible_files()] == ["README"]
    assert window._selection_label.text() == "2 selected · 1 can be registered"
    select_rows(window, "a.txt")
    assert not window._register_with_baseline_button.isEnabled()  # only an already-registered file is selected


def test_the_registration_bar_enables_both_actions_for_any_eligible_selection(app, window, tmp_path):
    scan(app, window, library_with_batch_candidates(tmp_path))
    select_rows(window, "a.txt")
    assert window._register_with_baseline_button.isEnabled() and window._register_without_baseline_button.isEnabled()
    select_rows(window, "a.txt", "README")
    assert window._register_with_baseline_button.isEnabled() and window._register_without_baseline_button.isEnabled()
    window._discovery_table.clearSelection()
    assert not window._register_with_baseline_button.isEnabled() and not window._register_without_baseline_button.isEnabled()


# authorization

@pytest.mark.parametrize("with_baseline", [True, False])
def test_the_batch_dialog_defaults_to_cancel_and_states_count_mode_and_safety(app, window, monkeypatch, with_baseline):
    seen = {}

    def fake_exec(self):
        seen["default"], seen["escape"] = self.defaultButton().text(), self.escapeButton().text()
        seen["buttons"] = sorted(b.text() for b in self.buttons())
        seen["text"] = self.text() + "\n" + self.informativeText()
        return 0

    monkeypatch.setattr(QMessageBox, "exec", fake_exec)
    assert window._confirm_batch(with_baseline, 7) is False  # nothing clicked: closing/Escape cancels
    assert seen["default"] == "Cancel" and seen["escape"] == "Cancel"
    assert "7 files" in seen["text"] and "Cancel" in seen["buttons"]
    assert "saved on its own" in seen["text"] and "never changed or replaced" in seen["text"]
    assert "stay registered" in seen["text"] and "read boundary" in seen["text"]
    if with_baseline:
        assert "WITH baselines" in seen["text"] and "read in full to calculate its SHA-256" in seen["text"]
        assert "Register with Baselines" in seen["buttons"]
    else:
        assert "WITHOUT baselines" in seen["text"] and "will not be read" in seen["text"]
        assert "no trusted baselines will be created" in seen["text"] and "UNVERIFIED" in seen["text"]
        assert "Register Without Baselines" in seen["buttons"]


def test_one_file_is_described_in_the_singular(app, window, monkeypatch):
    seen = {}
    monkeypatch.setattr(QMessageBox, "exec", lambda self: seen.setdefault("t", self.text()) and 0)
    window._confirm_batch(True, 1)
    assert "1 file " in seen["t"] and "1 files" not in seen["t"]


@pytest.mark.parametrize("with_baseline", [True, False])
def test_declining_the_batch_registers_nothing(app, window, tmp_path, db_path, monkeypatch, with_baseline):
    scan(app, window, library_with_batch_candidates(tmp_path))
    window.select_all_discovered()
    asked = authorize_batch(monkeypatch, False)
    window.register_batch(with_baseline)
    assert asked == [(with_baseline, 5)] and window._batch is None
    assert row_counts(db_path) == (0, 0) and "Nothing was recorded" in window._status.text()
    assert all(r[6] == "—" for r in disc_rows(window))  # no result was assigned to anything


def test_a_batch_needs_a_selection(app, window, tmp_path, db_path, monkeypatch):
    scan(app, window, library_with_batch_candidates(tmp_path))
    asked = authorize_batch(monkeypatch, True)
    window.register_batch(True)
    assert asked == [] and "Select at least one eligible file" in window._status.text() and row_counts(db_path) == (0, 0)


def test_batch_is_unavailable_without_storage(app, plain_window, tmp_path, monkeypatch):
    scan(app, plain_window, library_with_batch_candidates(tmp_path))
    plain_window.select_all_discovered()
    asked = authorize_batch(monkeypatch, True)
    assert not plain_window._register_with_baseline_button.isEnabled()
    plain_window.register_batch(True)
    assert asked == [] and plain_window._batch is None


# running batches through the window

def test_batch_with_baselines_registers_every_selected_file(app, window, store, tmp_path, db_path, monkeypatch):
    folder = library_with_batch_candidates(tmp_path)
    scan(app, window, folder)
    window.select_all_discovered()
    asked = authorize_batch(monkeypatch, True)
    before = tree_snapshot(folder)
    window.register_batch(True)
    wait_batch(app, window)
    assert asked == [(True, 5)]
    assert row_counts(db_path) == (5, 5)
    for r in disc_rows(window):
        assert r[5] == "Registered, with baseline" and r[6] == "Registered with baseline"
    assert sorted(r[0] for r in table_rows(window)) == ["README", "a.txt", "track1.flac", "track2.mp3", "x.dat"]  # the registered list too
    assert "Batch finished. 5 registered, 0 skipped, 0 failed, 0 not processed (of 5)." in window._discovery_summary.text()
    assert window._status.text() == window._discovery_summary.text()
    assert tree_snapshot(folder) == before  # the files were only read
    assert window._thread is None and window._batch is None and window._select_button.isEnabled()
    assert window._progress.maximum() == 100  # restored for the other operations


def test_batch_without_baselines_never_reads_the_files(app, window, store, tmp_path, db_path, monkeypatch):
    folder = library_with_batch_candidates(tmp_path)
    scan(app, window, folder)
    window.select_all_discovered()
    forbid_reading(monkeypatch)
    authorize_batch(monkeypatch, True)
    window.register_batch(False)
    wait_batch(app, window)
    assert row_counts(db_path) == (5, 0)
    assert all(r[5] == "Registered, no baseline" and r[6] == "Registered without baseline" for r in disc_rows(window))
    assert "5 registered" in window._discovery_summary.text()
    assert all(store.get_by_path(f).baseline_sha256 is None for f in (folder / "a.txt", folder / "README"))


def test_only_the_selected_files_are_registered(app, window, tmp_path, db_path, monkeypatch):
    scan(app, window, library_with_batch_candidates(tmp_path))
    select_rows(window, "a.txt", "x.dat")
    authorize_batch(monkeypatch, True)
    window.register_batch(False)
    wait_batch(app, window)
    assert row_counts(db_path) == (2, 0)
    assert disc_row(window, "README")[5] == "Not registered" and disc_row(window, "README")[6] == "—"


def test_a_file_registered_after_selection_is_skipped_not_overwritten(app, window, store, tmp_path, db_path, monkeypatch):
    folder = library_with_batch_candidates(tmp_path)
    scan(app, window, folder)
    select_rows(window, "a.txt", "README")
    existing = add_to_library(store, folder / "a.txt", b"abc")  # registered after the review, before the batch
    authorize_batch(monkeypatch, True)
    window.register_batch(True)
    wait_batch(app, window)
    assert batch_cell(window, "a.txt") == "Already registered" and batch_cell(window, "README") == "Registered with baseline"
    assert store.get_by_path(folder / "a.txt") == existing  # untouched
    assert row_counts(db_path) == (2, 2)
    assert "1 registered, 1 skipped, 0 failed" in window._discovery_summary.text()


def test_every_failure_kind_is_shown_per_file_and_the_rest_still_register(app, window, store, tmp_path, db_path, monkeypatch):
    folder = library_with_batch_candidates(tmp_path)
    scan(app, window, folder)
    window.select_all_discovered()
    (folder / "README").unlink()  # missing by the time it is processed
    real = main_window.hash_file

    def with_faults(path, **kwargs):
        name = os.path.basename(str(path))
        if name == "track1.flac":
            raise HashingError("Access denied: track1.flac", "inaccessible")
        if name == "track2.mp3":
            raise HashingError("The file changed while it was being read.", "changed")
        if name == "x.dat":
            raise RuntimeError("unexpected")
        return real(path, **kwargs)

    monkeypatch.setattr(main_window, "hash_file", with_faults)
    authorize_batch(monkeypatch, True)
    window.register_batch(True)
    wait_batch(app, window)
    assert batch_cell(window, "a.txt") == "Registered with baseline"
    assert batch_cell(window, "README") == "Missing"
    assert batch_cell(window, "track1.flac") == "Inaccessible"
    assert batch_cell(window, "track2.mp3") == "Changed during hashing"
    assert batch_cell(window, "x.dat") == "Hashing failed"
    assert row_counts(db_path) == (1, 1)  # only the good file; no partial records for the others
    assert disc_row(window, "README")[5] == "Not registered"
    assert "1 registered, 0 skipped, 4 failed, 0 not processed (of 5)" in window._discovery_summary.text()


def test_a_storage_failure_for_one_file_does_not_affect_the_others(app, window, store, tmp_path, db_path, monkeypatch):
    scan(app, window, library_with_batch_candidates(tmp_path))
    window.select_all_discovered()
    real = store.add_registration_without_baseline

    def flaky(path, size):
        if os.path.basename(str(path)) == "README":
            raise StorageError("the database is locked")
        return real(path, size)

    monkeypatch.setattr(store, "add_registration_without_baseline", flaky)
    authorize_batch(monkeypatch, True)
    window.register_batch(False)
    wait_batch(app, window)
    assert batch_cell(window, "README") == "Registration/storage failed" and row_counts(db_path) == (4, 0)
    assert disc_row(window, "README")[5] == "Not registered"
    assert disc_row(window, "a.txt")[5] == "Registered, no baseline"


# progress, locking and cancellation

def test_the_window_is_locked_and_shows_progress_while_a_batch_runs(app, window, tmp_path, db_path, monkeypatch):
    scan(app, window, library_with_batch_candidates(tmp_path))
    window.select_all_discovered()
    monkeypatch.setattr(main_window, "hash_file", slow_batch_hash(seconds=0.15))
    authorize_batch(monkeypatch, True)
    window.register_batch(True)
    app.processEvents()
    assert window._batch is not None and window._cancel_button.isEnabled()
    for control in (window._select_button, window._discover_button, window._register_with_baseline_button,
                    window._register_without_baseline_button, window._select_all_button, window._discovery_table,
                    window._list, window._register_button, window._hash_button):
        assert not control.isEnabled()
    window.register_batch(True)  # a second batch cannot start
    window.discover_folder(str(tmp_path))
    seen_values, texts = set(), set()
    deadline = time.monotonic() + 20
    while window._batch is not None:
        app.processEvents()
        seen_values.add(window._progress.value())
        texts.add(window._discovery_summary.text()[:22])
        assert time.monotonic() < deadline
        time.sleep(0.003)
    assert {1, 2, 3} <= seen_values  # the bar advanced file by file
    assert any(t.startswith("Completed ") for t in texts)
    assert row_counts(db_path) == (5, 5)


def slow_batch_hash(seconds=0.0, slow_names=None, honour_cancel=True):
    real = main_window.hash_file

    def fake(path, **kwargs):
        if slow_names is None or os.path.basename(str(path)) in slow_names:
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                if honour_cancel and kwargs.get("cancel_check") and kwargs["cancel_check"]():
                    raise HashingCancelled()
                time.sleep(0.004)
        return real(path, **kwargs)

    return fake


def test_the_progress_text_names_the_current_file_and_the_counts(app, window, tmp_path, monkeypatch):
    import re

    scan(app, window, library_with_batch_candidates(tmp_path))
    window.select_all_discovered()
    monkeypatch.setattr(main_window, "hash_file", slow_batch_hash(seconds=0.12))
    authorize_batch(monkeypatch, True)
    window.register_batch(True)
    names, with_counts = [], False
    while window._batch is not None:
        app.processEvents()
        text = window._discovery_summary.text()
        found = re.search(r"Completed (\d+) of 5 files\. Now processing: (.+?)\. (\d+) registered, (\d+) skipped, (\d+) failed", text)
        if found:
            with_counts = True
            if found.group(2) not in names:
                names.append(found.group(2))
        time.sleep(0.003)
    assert names == ["a.txt", "README", "track1.flac", "track2.mp3", "x.dat"]  # every file announced, in order
    assert with_counts


def test_cancel_between_files_keeps_earlier_registrations(app, window, tmp_path, db_path, monkeypatch):
    scan(app, window, library_with_batch_candidates(tmp_path))
    window.select_all_discovered()
    authorize_batch(monkeypatch, True)
    window.register_batch(False)
    original = window._on_batch_file
    done = {"n": 0}

    def cancel_after_two(outcome):
        original(outcome)
        done["n"] += 1
        if done["n"] == 2:
            window._cancel_hashing()

    window._batch.file_finished.disconnect(window._on_batch_file)
    window._batch.file_finished.connect(cancel_after_two)
    wait_batch(app, window)
    assert row_counts(db_path) == (2, 0)
    results = [r[6] for r in disc_rows(window)]
    assert results.count("Registered without baseline") == 2 and results.count("Not processed") == 3
    text = window._discovery_summary.text()
    assert "Batch cancelled. 2 registered" in text and "3 not processed" in text
    assert "Files already registered stay registered; the rest were left untouched." in text
    assert window._select_button.isEnabled() and window._batch is None


def test_cancel_during_hashing_stops_the_file_and_keeps_earlier_ones(app, window, tmp_path, db_path, monkeypatch):
    scan(app, window, library_with_batch_candidates(tmp_path))
    window.select_all_discovered()
    monkeypatch.setattr(main_window, "hash_file", slow_batch_hash(seconds=60, slow_names={"README"}))
    authorize_batch(monkeypatch, True)
    window.register_batch(True)
    deadline = time.monotonic() + 20
    while "README" not in window._discovery_summary.text() and time.monotonic() < deadline:  # README is being "read"
        app.processEvents()
        time.sleep(0.003)
    window._cancel_hashing()
    assert not window._cancel_button.isEnabled()
    assert "stays registered" in window._status.text() or "stay registered" in window._status.text()
    assert "next read boundary" in window._status.text()  # the real behaviour is explained, not "instant"
    started = time.monotonic()
    wait_batch(app, window)
    assert time.monotonic() - started < 10
    assert batch_cell(window, "a.txt") == "Registered with baseline"
    assert batch_cell(window, "README") == "Cancelled" and disc_row(window, "README")[5] == "Not registered"
    assert row_counts(db_path) == (1, 1)
    assert [r[6] for r in disc_rows(window)].count("Not processed") == 3


def test_closing_the_window_during_a_batch_is_safe(app, store, tmp_path, db_path, monkeypatch):
    folder = library_with_batch_candidates(tmp_path)
    w = MainWindow(store=store)
    w.show()
    scan(app, w, folder)
    w.select_all_discovered()
    monkeypatch.setattr(main_window, "hash_file", slow_batch_hash(seconds=60))
    authorize_batch(monkeypatch, True)
    w.register_batch(True)
    for _ in range(40):
        app.processEvents()
        time.sleep(0.005)
    started = time.monotonic()
    w.close()
    assert time.monotonic() - started < 10 and w._batch is None
    for _ in range(40):
        app.processEvents()
        time.sleep(0.003)
    assert row_counts(db_path) == (0, 0)  # nothing half-saved


def test_single_file_workflows_still_work_after_a_batch(app, window, store, tmp_path, db_path, monkeypatch):
    folder = library_with_batch_candidates(tmp_path)
    scan(app, window, folder)
    select_rows(window, "a.txt", "README")
    authorize_batch(monkeypatch, True)
    window.register_batch(True)
    wait_batch(app, window)
    scan(app, window, folder)  # rescan: the other three are still eligible
    select_rows(window, "x.dat")
    authorize(monkeypatch, True)
    window.register_discovered(True)  # the one-file workflow, with its own dialog
    wait_until_idle(app, window)
    assert row_counts(db_path) == (3, 3)
    list_verify(app, window, "a.txt")  # and verification from the list
    assert state(table_rows(window)[row_for(window, "a.txt")][ATTEMPT]) == "MATCH"
    window._tabs.setCurrentIndex(PAGE_FILES)
    abc = tmp_path / "top_level.txt"
    abc.write_bytes(b"abc")
    register(app, window, abc, monkeypatch)  # and the top-level single-file registration
    assert row_counts(db_path) == (4, 4)


# -- the unified registration bar: routing, live counts and authorization -------------------------------------------------------------


def test_the_selection_count_follows_every_selection_change_at_once(app, window, store, tmp_path):
    folder = library_with_batch_candidates(tmp_path)
    add_to_library(store, folder / "a.txt", b"abc")
    scan(app, window, folder)
    assert window._selection_label.text() == "0 selected"
    window.select_all_discovered()  # the registered a.txt is not eligible
    assert window._selection_label.text() == "4 selected"
    select_rows(window, "a.txt", "README")
    assert window._selection_label.text() == "2 selected · 1 can be registered"
    window.clear_discovery_selection()
    assert window._selection_label.text() == "0 selected" and not window._clear_selection_button.isEnabled()


def test_the_bar_routes_one_selected_file_to_the_single_file_review_and_authorization(app, window, store, tmp_path, db_path, monkeypatch):
    folder = library_with_batch_candidates(tmp_path)
    scan(app, window, folder)
    single = authorize(monkeypatch, True)
    batch_asked = authorize_batch(monkeypatch, True)
    select_rows(window, "a.txt")
    window._register_with_baseline_button.click()
    wait_until_idle(app, window)
    assert single == [str(folder / "a.txt")] and batch_asked == []  # the single-file dialog, never the batch one
    assert window._batch is None and row_counts(db_path) == (1, 1)
    assert store.get_by_path(folder / "a.txt").baseline_sha256 == ABC


def test_the_bar_routes_one_selected_file_without_a_baseline_to_the_single_file_authorization(app, window, store, tmp_path, db_path, monkeypatch):
    folder = library_with_batch_candidates(tmp_path)
    scan(app, window, folder)
    single = authorize_nobaseline(monkeypatch, True)
    batch_asked = authorize_batch(monkeypatch, True)
    select_rows(window, "README")
    window._register_without_baseline_button.click()
    app.processEvents()
    assert single == [str(folder / "README")] and batch_asked == []
    assert row_counts(db_path) == (1, 0)  # registered, and no baseline was created


def test_the_bar_routes_several_selected_files_to_the_batch_authorization(app, window, tmp_path, db_path, monkeypatch):
    folder = library_with_batch_candidates(tmp_path)
    scan(app, window, folder)
    single = authorize(monkeypatch, True)
    batch_asked = authorize_batch(monkeypatch, False)  # the user declines
    select_rows(window, "a.txt", "README")
    window._register_with_baseline_button.click()
    app.processEvents()
    assert batch_asked == [(True, 2)] and single == []  # the batch authorization, naming the mode and the count
    assert row_counts(db_path) == (0, 0) and window._batch is None  # declined: nothing was registered or created
    batch_asked.clear()
    window._register_without_baseline_button.click()
    assert batch_asked == [(False, 2)] and row_counts(db_path) == (0, 0)


def test_one_eligible_file_among_a_selection_that_includes_a_registered_one_uses_the_single_file_flow(app, window, store, tmp_path, monkeypatch):
    folder = library_with_batch_candidates(tmp_path)
    add_to_library(store, folder / "a.txt", b"abc")
    scan(app, window, folder)
    single = authorize(monkeypatch, False)
    batch_asked = authorize_batch(monkeypatch, True)
    select_rows(window, "a.txt", "README")  # two rows, one eligible file
    window._register_with_baseline_button.click()
    app.processEvents()
    assert single == [str(folder / "README")] and batch_asked == []  # the registered file is never part of it


@pytest.mark.parametrize("with_baseline", [True, False])
def test_declining_the_single_file_authorization_registers_nothing(app, window, tmp_path, db_path, monkeypatch, with_baseline):
    scan(app, window, library_with_batch_candidates(tmp_path))
    authorize(monkeypatch, False)
    authorize_nobaseline(monkeypatch, False)
    select_rows(window, "a.txt")
    (window._register_with_baseline_button if with_baseline else window._register_without_baseline_button).click()
    wait_until_idle(app, window)
    assert row_counts(db_path) == (0, 0)


def test_nothing_is_registered_while_the_bar_is_only_looked_at(app, window, tmp_path, db_path, monkeypatch):
    scan(app, window, library_with_batch_candidates(tmp_path))
    single, batch_asked = authorize(monkeypatch, True), authorize_batch(monkeypatch, True)
    window.select_all_discovered()
    window.clear_discovery_selection()
    select_rows(window, "a.txt", "README")
    app.processEvents()
    assert single == [] and batch_asked == [] and row_counts(db_path) == (0, 0)  # selecting never registers


# -- the page's states -----------------------------------------------------------------------------------------------------------------


def slow_empty_discover(root, include_hidden=False, cancel_check=None, progress_callback=None):
    result = DiscoveryResult(root=root)
    if progress_callback:
        progress_callback(0, 1, root)
    while not cancel_check():
        time.sleep(0.005)
    result.cancelled = True
    return result


def test_the_scanning_state_is_distinct_and_shows_progress_and_the_chosen_folder(app, window, tmp_path, monkeypatch):
    monkeypatch.setattr(discovery_view, "discover", slow_discover)
    window.discover_folder(str(tmp_path))
    deadline = time.monotonic() + 5
    while not window._discovery_state.text().startswith("Looking in") and time.monotonic() < deadline:
        app.processEvents()  # the worker's first progress report arrives from its thread
        time.sleep(0.005)
    assert window._discovery_kind == "scanning" and window._discovery_pages.currentIndex() == 0
    # three places, three jobs: the panel says where, the card says how much, the global line says how to stop
    assert window._discovery_state.text() == f"Looking in: {tmp_path}"
    assert window._discovery_summary.text() == "Scanning… 1 file(s) in 1 folder(s) so far."
    assert "Cancel" in window._status.text() and window._cancel_button.isEnabled()  # the cancellation path
    assert window._discovery_path.toPlainText() == str(tmp_path)
    assert not window._register_with_baseline_button.isEnabled() and window._discovery_state.action_button().isHidden()
    window._cancel_hashing()
    wait_until_idle(app, window)


def test_a_cancelled_scan_with_partial_results_is_shown_as_incomplete_and_registers_nothing(app, window, tmp_path, db_path, monkeypatch):
    monkeypatch.setattr(discovery_view, "discover", slow_discover)
    authorize(monkeypatch, True), authorize_batch(monkeypatch, True)
    window.discover_folder(str(tmp_path))
    app.processEvents()
    window._cancel_hashing()
    wait_until_idle(app, window)
    assert window._discovery_kind == "results" and window._discovery_pages.currentIndex() == 1
    assert "Scan cancelled, so the results are incomplete" in window._discovery_summary.text()
    assert row_counts(db_path) == (0, 0) and not window._register_with_baseline_button.isEnabled()  # nothing selected, nothing done


def test_a_cancelled_scan_with_nothing_found_says_so_and_registers_nothing(app, window, tmp_path, db_path, monkeypatch):
    monkeypatch.setattr(discovery_view, "discover", slow_empty_discover)
    window.discover_folder(str(tmp_path))
    app.processEvents()
    window._cancel_hashing()
    wait_until_idle(app, window)
    assert window._discovery_kind == "cancelled" and window._discovery_pages.currentIndex() == 0
    assert window._discovery_state._title.text() == "Scan cancelled"
    assert window._status.text() == "Scan cancelled. Nothing was registered or stored."  # the global line
    assert "0 files found in" in window._discovery_summary.text()  # the card: the facts
    assert "stopped before any file was found" in window._discovery_state.text()  # the panel: what it means
    assert "complete" not in window._discovery_state.text()
    assert row_counts(db_path) == (0, 0)


def test_a_scan_that_finds_nothing_has_its_own_empty_result_state(app, window, tmp_path):
    folder = tmp_path / "nothing_here"
    folder.mkdir()
    scan(app, window, folder)
    assert window._discovery_kind == "empty" and window._discovery_pages.currentIndex() == 0
    assert window._discovery_state._title.text() == "Nothing to register here" and window._discovery_table.rowCount() == 0
    assert "No files were found" in window._discovery_summary.text()  # the card has the facts ...
    assert window._status.text() == "Scan finished. There are no files to list."  # ... the global line the state ...
    assert window._discovery_state.text() == "This folder has no ordinary files to register."  # ... the panel the meaning
    assert window._discovery_state.action_button().text() == "Choose another folder…"
    assert not window._register_with_baseline_button.isEnabled()


def test_a_scan_that_fails_has_its_own_failed_state_and_never_looks_complete(app, window, tmp_path, monkeypatch):
    monkeypatch.setattr(discovery_view, "discover", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    scan(app, window, tmp_path)
    assert window._discovery_kind == "failed" and window._discovery_pages.currentIndex() == 0
    assert window._discovery_state._title.text() == "The scan could not finish"
    assert "boom" in window._discovery_summary.text() and "boom" not in window._discovery_state.text()  # the reason is stated once
    assert window._status.text() == "Scan failed. Nothing was read or stored."
    assert "Choose another folder" in window._discovery_state.action_button().text()
    assert window._discover_button.isEnabled()


def test_a_scan_that_cannot_start_has_the_failed_state(app, window, tmp_path):
    scan(app, window, tmp_path / "no such folder")
    assert window._discovery_kind == "failed" and "Discovery could not start" in window._discovery_summary.text()


def test_a_new_scan_replaces_a_finished_one_with_the_scanning_state_first(app, window, tmp_path, monkeypatch):
    scan(app, window, library_with_batch_candidates(tmp_path))
    assert window._discovery_kind == "results"
    monkeypatch.setattr(discovery_view, "discover", slow_discover)
    window.discover_folder(str(tmp_path))
    app.processEvents()
    assert window._discovery_kind == "scanning" and window._discovery_table.rowCount() == 0  # the old list is gone
    window._cancel_hashing()
    wait_until_idle(app, window)


def three_texts(window):
    return [window._status.text(), window._discovery_summary.text(), window._discovery_state.text()]


def assert_no_sentence_is_repeated(window):
    """The global line, the scan card and the state panel each have their own job, so no sentence appears in two of them."""
    sentences = []
    for text in three_texts(window):
        sentences += [part.strip().rstrip(".").lower() for part in text.replace("\n", " ").split(". ") if part.strip()]
    assert len(sentences) == len(set(sentences)), three_texts(window)


def test_the_status_line_the_scan_card_and_the_state_panel_never_repeat_each_other(app, window, tmp_path, monkeypatch):
    empty = tmp_path / "nothing_here"
    empty.mkdir()
    scan(app, window, empty)
    assert_no_sentence_is_repeated(window)  # nothing found
    scan(app, window, tmp_path / "no such folder")
    assert_no_sentence_is_repeated(window)  # could not start
    monkeypatch.setattr(discovery_view, "discover", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("boom")))
    scan(app, window, tmp_path)
    assert_no_sentence_is_repeated(window)  # failed
    monkeypatch.setattr(discovery_view, "discover", slow_empty_discover)
    window.discover_folder(str(tmp_path))
    deadline = time.monotonic() + 5
    while not window._discovery_state.text().startswith("Looking in") and time.monotonic() < deadline:
        app.processEvents()
        time.sleep(0.005)
    assert_no_sentence_is_repeated(window)  # scanning
    window._cancel_hashing()
    wait_until_idle(app, window)
    assert_no_sentence_is_repeated(window)  # cancelled with nothing found
