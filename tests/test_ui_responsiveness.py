"""PERSISTENCE responsiveness: saving a result must not freeze the window.

Hashing runs on a worker thread, but every result is saved (committed) by a synchronous store call on the UI thread
(see the cancellation-boundary rules in batch.py and multi_verify.py). On a slow or busy disk each commit therefore
freezes the window for as long as its disk syncs take: measured at a median of 334 ms (worst about 1 s) on a hard disk,
and 270 ms median under disk contention on an SSD.

These tests state the requirement and make it deterministic and machine-independent: every commit is slowed by a fixed
delay (the sync of a slow disk), and the largest gap between timer ticks must stay small. They FAIL today, so they are
recorded as strict expected failures with the reason. When the writer-thread slice lands they will pass, the strict
marker then turns that into a failure on purpose, and the marker must be removed. They are NOT weakened to hide the
stall, and the hashing-only guarantee is tested separately (test_batch.py).
"""

import time
from contextlib import contextmanager

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from hash_helper import main_window
from hash_helper.main_window import MainWindow
from hash_helper.storage import Store
from multi_support import make_library, pump_until, wait_run
from test_batch import make_files, run_batch

COMMIT_DELAY = 0.3  # seconds a (simulated) slow disk takes to sync one commit
LIMIT = 0.2  # the window may not stop answering for longer than this
KNOWN_DEFECT = (
    "known defect: database commits run on the UI thread, so a slow disk freezes the window per saved file. "
    "Fixed by the writer-thread slice, after which this strict marker must be removed."
)


@pytest.fixture(scope="session")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def store(tmp_path):
    s = Store.open(tmp_path / "responsive.db")
    yield s
    s.close()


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


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=KNOWN_DEFECT)
def test_saving_batch_registrations_on_a_slow_disk_does_not_freeze_the_window(app, store, tmp_path, slow_disk):
    paths = make_files(tmp_path, 3)
    with Ticker() as ticker:
        run = run_batch(app, store, paths, with_baseline=True)
    assert run.summary.registered == 3  # the work itself is right, whatever the responsiveness
    assert ticker.worst_gap < LIMIT, f"the window stopped answering for {ticker.worst_gap * 1000:.0f} ms"


@pytest.fixture
def window(app, store):
    w = MainWindow(store=store)
    w.show()
    app.processEvents()
    yield w
    w.close()


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=KNOWN_DEFECT)
def test_saving_multi_file_verification_results_on_a_slow_disk_does_not_freeze_the_window(app, window, store, tmp_path, monkeypatch):
    make_library(store, tmp_path, [("a.bin", b"abc", True), ("b.bin", b"hello", True), ("c.bin", b"abc", True)])
    window.refresh_list()
    with monkeypatch.context() as m:
        original = Store._transaction

        @contextmanager
        def slow(self):
            with original(self):
                yield
                time.sleep(COMMIT_DELAY)

        window.verify_all_registered()  # the run's own start is recorded here, before the heartbeat is measured
        m.setattr(Store, "_transaction", slow)
        with Ticker() as ticker:
            wait_run(app, window)
    assert not window._busy()
    assert ticker.worst_gap < LIMIT, f"the window stopped answering for {ticker.worst_gap * 1000:.0f} ms"


@pytest.mark.xfail(strict=True, raises=AssertionError, reason=KNOWN_DEFECT)
def test_saving_a_single_file_verification_on_a_slow_disk_does_not_freeze_the_window(app, window, store, tmp_path, monkeypatch):
    lib = make_library(store, tmp_path, [("a.bin", b"abc", True)])
    window.refresh_list()
    window.select_path(str(lib["a.bin"][1]))
    window.verify_selected()  # the run's own start is recorded here, before the heartbeat is measured
    original = Store._transaction

    @contextmanager
    def slow(self):
        with original(self):
            yield
            time.sleep(COMMIT_DELAY)

    monkeypatch.setattr(Store, "_transaction", slow)
    with Ticker() as ticker:
        pump_until(app, lambda: not window._busy())
    assert ticker.worst_gap < LIMIT, f"the window stopped answering for {ticker.worst_gap * 1000:.0f} ms"
