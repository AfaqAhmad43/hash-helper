"""PERSISTENCE responsiveness: saving a result must not freeze the window.

Every database read and write runs on the database thread (``dbthread``); the UI thread only submits commands and
renders replies. Before that, results were committed by synchronous store calls on the UI thread, so on a slow or busy
disk each commit froze the window for as long as its disk sync took (measured at a median of 334 ms, worst about 1 s,
on a hard disk, and 270 ms median under disk contention on an SSD).

These tests state the requirement and make it deterministic and machine-independent: every commit is slowed by a fixed
delay (the sync of a slow disk, applied to whichever thread commits), and the largest gap between timer ticks must stay
small. They run against a REAL database thread. The hashing-only guarantee is tested separately (test_batch.py).
"""

import time
from contextlib import contextmanager

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from db_support import close_window, start_database, stop_database
from hash_helper.main_window import MainWindow
from hash_helper.storage import Store
from multi_support import make_library, pump_until, wait_run
from test_batch import make_files, run_batch

COMMIT_DELAY = 0.3  # seconds a (simulated) slow disk takes to sync one commit
LIMIT = 0.2  # the window may not stop answering for longer than this


@pytest.fixture(scope="session")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def store(tmp_path):
    """A store for SEEDING a library before the database thread takes over the file (closed when it does)."""
    s = Store.open(tmp_path / "responsive.db")
    yield s
    s.close()


@pytest.fixture
def open_database(app, tmp_path, store):
    """Hand the file over to a real database thread (the startup handover); stopped again after the test."""
    started = []

    def start():
        store.close()
        database = start_database(tmp_path / "responsive.db")
        started.append(database)
        return database

    yield start
    for database in started:
        stop_database(app, database)


@pytest.fixture
def slow_disk(monkeypatch):
    """Every transaction takes COMMIT_DELAY to commit, whichever thread commits it."""
    original = Store._transaction

    @contextmanager
    def slow(self):
        with original(self):
            yield
            time.sleep(COMMIT_DELAY)  # the disk sync inside the commit

    monkeypatch.setattr(Store, "_transaction", slow)
    return COMMIT_DELAY


class Ticker:
    """Counts the event loop's heartbeats: a 10 ms timer, and the largest gap between two of its ticks."""

    def __enter__(self):
        self.ticks = [time.monotonic()]
        self.timer = QTimer()
        self.timer.setInterval(10)
        self.timer.timeout.connect(lambda: self.ticks.append(time.monotonic()))
        self.timer.start()
        return self

    def __exit__(self, *exc):
        self.timer.stop()

    @property
    def worst_gap(self) -> float:
        return max((b - a for a, b in zip(self.ticks, self.ticks[1:])), default=0.0)


def test_the_probe_really_sees_a_blocked_loop(app):
    """A control: the measurement catches a UI-thread stall (so an expected failure below is for the right reason)."""
    with Ticker() as ticker:
        QTimer.singleShot(30, lambda: time.sleep(0.3))
        pump_until(app, lambda: len(ticker.ticks) > 60 or ticker.worst_gap > 0.25, timeout=10)
    assert ticker.worst_gap >= 0.25


def test_an_ordinary_loop_with_no_blocking_work_shows_small_gaps(app):
    with Ticker() as ticker:
        end = time.monotonic() + 0.4
        while time.monotonic() < end:
            app.processEvents()
            time.sleep(0.002)
    assert ticker.worst_gap < LIMIT


def test_saving_batch_registrations_on_a_slow_disk_does_not_freeze_the_window(app, open_database, tmp_path, slow_disk):
    database = open_database()
    paths = make_files(tmp_path, 3)
    with Ticker() as ticker:
        run = run_batch(app, database, paths, with_baseline=True)
    assert run.summary.registered == 3  # the work itself is right, whatever the responsiveness
    assert ticker.worst_gap < LIMIT, f"the window stopped answering for {ticker.worst_gap * 1000:.0f} ms"


@pytest.fixture
def window_for(app, open_database):
    """Build a window over a real database thread; closing it waits for the thread to stop."""
    windows = []

    def build():
        w = MainWindow(database=open_database())
        w.show()
        pump_until(app, lambda: w._list_loaded)
        windows.append(w)
        return w

    yield build
    for w in windows:
        close_window(app, w)


def slow_commits(monkeypatch):
    """Every transaction on any thread takes COMMIT_DELAY to commit (the sync of a slow disk)."""
    original = Store._transaction

    @contextmanager
    def slow(self):
        with original(self):
            yield
            time.sleep(COMMIT_DELAY)

    monkeypatch.setattr(Store, "_transaction", slow)


def test_saving_multi_file_verification_results_on_a_slow_disk_does_not_freeze_the_window(app, window_for, store, tmp_path, monkeypatch):
    make_library(store, tmp_path, [("a.bin", b"abc", True), ("b.bin", b"hello", True), ("c.bin", b"abc", True)])
    window = window_for()
    slow_commits(monkeypatch)  # from here on every commit (the run's start and each result) is slow
    window.verify_all_registered()
    pump_until(app, lambda: window._verifier is not None)  # the run's own start has been recorded; results come next
    with Ticker() as ticker:
        wait_run(app, window)
    assert not window._busy()
    assert ticker.worst_gap < LIMIT, f"the window stopped answering for {ticker.worst_gap * 1000:.0f} ms"


def test_saving_a_single_file_verification_on_a_slow_disk_does_not_freeze_the_window(app, window_for, store, tmp_path, monkeypatch):
    lib = make_library(store, tmp_path, [("a.bin", b"abc", True)])
    window = window_for()
    window.select_path(str(lib["a.bin"][1]))
    slow_commits(monkeypatch)
    window.verify_selected()
    with Ticker() as ticker:
        pump_until(app, lambda: window._verify_run is not None or window._thread is not None)
        pump_until(app, lambda: not window._busy())
    assert ticker.worst_gap < LIMIT, f"the window stopped answering for {ticker.worst_gap * 1000:.0f} ms"
    assert "saved to history" in window._values["Integrity status"].text().lower()
