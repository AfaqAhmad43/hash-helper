"""GUI tests (offscreen Qt). Only synthetic files in temp directories."""

import time

import pytest
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import QApplication, QFileDialog

from hash_helper import main_window
from hash_helper.hashing import HashingCancelled, HashingError
from hash_helper.main_window import MainWindow, format_size

ABC = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


@pytest.fixture(scope="session")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def window(app):
    w = MainWindow()
    w.show()
    yield w
    w.close()


def wait_until_idle(app, window, timeout=10.0):
    deadline = time.monotonic() + timeout
    while window._thread is not None:
        app.processEvents()
        assert time.monotonic() < deadline, "hashing did not finish"
        time.sleep(0.005)
    app.processEvents()


def test_format_size():
    assert format_size(0) == "0 bytes"
    assert format_size(1023) == "1,023 bytes"
    assert format_size(1536) == "1.50 KiB (1,536 bytes)"
    assert format_size(5 * 1024 * 1024) == "5.00 MiB (5,242,880 bytes)"


def test_initial_state(window):
    assert window._digest.text() == ""
    assert not window._copy_button.isEnabled()
    assert not window._cancel_button.isEnabled()
    assert window._select_button.isEnabled()


def test_hash_and_display(app, window, tmp_path):
    path = tmp_path / "abc.txt"
    path.write_bytes(b"abc")
    window.hash_path(str(path))
    wait_until_idle(app, window)
    assert window._digest.text() == ABC
    assert window._values["File name"].text() == "abc.txt"
    assert window._values["Size"].text() == "3 bytes"
    assert window._copy_button.isEnabled()
    assert window._select_button.isEnabled()
    assert path.read_bytes() == b"abc"


def test_copy_hash(app, window, tmp_path):
    path = tmp_path / "abc.txt"
    path.write_bytes(b"abc")
    window.hash_path(str(path))
    wait_until_idle(app, window)
    QGuiApplication.clipboard().setText("")
    window.copy_hash()
    assert QGuiApplication.clipboard().text() == ABC


def test_dialog_cancel_does_nothing(app, window, monkeypatch):
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: ("", ""))
    window.choose_file()
    assert window._thread is None
    assert window._digest.text() == ""


def test_dialog_selection_is_hashed(app, window, tmp_path, monkeypatch):
    path = tmp_path / "abc.txt"
    path.write_bytes(b"abc")
    monkeypatch.setattr(QFileDialog, "getOpenFileName", lambda *a, **k: (str(path), ""))
    window.choose_file()
    wait_until_idle(app, window)
    assert window._digest.text() == ABC


def test_missing_file_reports_error(app, window, tmp_path):
    window.hash_path(str(tmp_path / "gone.bin"))
    wait_until_idle(app, window)
    assert window._digest.text() == ""
    assert "Could not access" in window._status.text()
    assert window._select_button.isEnabled()


def test_directory_reports_error(app, window, tmp_path):
    window.hash_path(str(tmp_path))
    wait_until_idle(app, window)
    assert window._digest.text() == ""
    assert "Could not hash" in window._status.text()


def test_hashing_error_in_worker(app, window, tmp_path, monkeypatch):
    path = tmp_path / "f.bin"
    path.write_bytes(b"data")

    def boom(*a, **k):
        raise HashingError("Access denied: f.bin")

    monkeypatch.setattr(main_window, "hash_file", boom)
    window.hash_path(str(path))
    wait_until_idle(app, window)
    assert "Access denied" in window._status.text()
    assert window._digest.text() == ""
    assert not window._copy_button.isEnabled()


def test_unexpected_error_does_not_crash(app, window, tmp_path, monkeypatch):
    path = tmp_path / "f.bin"
    path.write_bytes(b"data")

    def boom(*a, **k):
        raise RuntimeError("surprise")

    monkeypatch.setattr(main_window, "hash_file", boom)
    window.hash_path(str(path))
    wait_until_idle(app, window)
    assert "Unexpected error" in window._status.text()
    assert window._select_button.isEnabled()


def test_cancel_during_hashing(app, window, tmp_path, monkeypatch):
    path = tmp_path / "f.bin"
    path.write_bytes(b"data")

    def slow(path, progress_callback=None, cancel_check=None, **k):
        while not cancel_check():
            time.sleep(0.005)
        raise HashingCancelled()

    monkeypatch.setattr(main_window, "hash_file", slow)
    window.hash_path(str(path))
    assert window._cancel_button.isEnabled()
    window._cancel_hashing()
    wait_until_idle(app, window)
    assert "Cancelled" in window._status.text()
    assert window._digest.text() == ""
    assert window._select_button.isEnabled()
    assert not window._cancel_button.isEnabled()


def test_new_file_clears_previous_result(app, window, tmp_path):
    a = tmp_path / "a.txt"
    a.write_bytes(b"abc")
    window.hash_path(str(a))
    wait_until_idle(app, window)
    window.hash_path(str(tmp_path / "missing.bin"))
    wait_until_idle(app, window)
    assert window._digest.text() == ""
    assert not window._copy_button.isEnabled()
