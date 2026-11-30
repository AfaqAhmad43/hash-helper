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
    before, changes = db_dump(db_path), store._conn.total_changes
    verify(app, window, abc_file)
    assert integrity(window).startswith("MATCH")
    assert window._status.text().startswith("MATCH:")
    assert window._digest.text() == ABC
    assert window._values["Baseline SHA-256"].text() == ABC
    assert "not saved" in window._status.text()
    assert db_dump(db_path) == before  # nothing written
    assert store._conn.total_changes == changes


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
    assert "Size at registration: 3 bytes" in window._status.text()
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
    assert integrity(window) == "—"
    assert "could not be completed" in window._status.text()
    assert "No MATCH or CHANGED result" in window._status.text()
    assert window._digest.text() == ""
    assert db_dump(db_path) == before


def test_unexpected_error_during_verification_gives_no_result(app, window, abc_file, db_path, monkeypatch):
    register(app, window, abc_file, monkeypatch)
    monkeypatch.setattr(main_window, "hash_file", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("surprise")))
    verify(app, window, abc_file)
    assert integrity(window) == "—"
    assert "could not be completed" in window._status.text()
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
    assert integrity(window) == "—"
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
    assert re.fullmatch(r"MATCH \(verified \d{4}-\d\d-\d\d \d\d:\d\d:\d\d; not stored\)", integrity(window))


def test_already_registered_message_does_not_overwrite_a_verification_result(app, window, abc_file, monkeypatch):
    register(app, window, abc_file, monkeypatch)
    verify(app, window, abc_file)
    window.register_selected()
    assert "already registered" in window._status.text()
    assert integrity(window).startswith("MATCH")  # still the real, timestamped result


def test_verification_attempts_no_database_write_at_all(app, window, abc_file, store, monkeypatch):
    """Deny every write at the SQLite level; a verification must not even try one."""
    register(app, window, abc_file, monkeypatch)
    attempts = []
    write_actions = {
        sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE,
        sqlite3.SQLITE_CREATE_TABLE, sqlite3.SQLITE_DROP_TABLE, sqlite3.SQLITE_ALTER_TABLE,
        sqlite3.SQLITE_CREATE_INDEX, sqlite3.SQLITE_CREATE_TRIGGER, sqlite3.SQLITE_PRAGMA,
        sqlite3.SQLITE_TRANSACTION,
    }

    def authorizer(action, *args):
        if action in write_actions:
            attempts.append((action, args))
            return sqlite3.SQLITE_DENY
        return sqlite3.SQLITE_OK

    store._conn.set_authorizer(authorizer)
    try:
        verify(app, window, abc_file)
        abc_file.write_bytes(b"abd")
        verify(app, window, abc_file)
        assert integrity(window).startswith("CHANGED")
    finally:
        store._conn.set_authorizer(None)
    assert attempts == []
