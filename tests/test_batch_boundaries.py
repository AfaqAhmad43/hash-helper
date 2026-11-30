"""Cancellation and shutdown boundaries of batch registration (Slice 8 safety review).

Every race is forced into ONE specific order with events and connection hooks,
and every test then inspects the real disposable database: reported outcomes must
agree with what is actually committed, and nothing partial may remain.
"""

import os
import sqlite3
import sys
import time

import pytest
from PySide6.QtCore import QCoreApplication, QEvent, QObject, QThread, Signal, qInstallMessageHandler
from PySide6.QtWidgets import QApplication

from batch_support import (
    StatementLog,
    assert_outcomes_match_database,
    check_integrity,
    dump,
    make_files,
    new_event,
    pump,
    run_to_end,
)
from hash_helper import batch as batch_module
from hash_helper import hashing, main_window
from hash_helper.batch import (
    ALREADY_REGISTERED,
    CANCELLED,
    NOT_PROCESSED,
    REGISTERED_WITH_BASELINE,
    REGISTERED_WITHOUT_BASELINE,
    STORAGE_FAILED,
    BatchRegistrar,
)
from hash_helper.hashing import HashingCancelled, hash_file
from hash_helper.main_window import MainWindow
from hash_helper.storage import StorageError, Store

REAL_HASH = hash_file


@pytest.fixture(scope="session")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "appdata" / "boundaries.db"


@pytest.fixture
def store(db_path):
    s = Store.open(db_path)
    yield s
    s.close()


@pytest.fixture
def threads(monkeypatch):
    """Record every QThread the controller creates, to prove none outlives a shutdown."""
    created = []

    class RecordingThread(QThread):
        def __init__(self, *a, **k):
            super().__init__(*a, **k)
            created.append(self)

    monkeypatch.setattr(batch_module, "QThread", RecordingThread)
    return created


def _running(thread):
    try:
        return thread.isRunning()
    except RuntimeError:
        return False  # the C++ object is already gone: certainly not running


def assert_no_thread_running(threads):
    assert not [t for t in threads if _running(t)], "a worker thread is still running"


@pytest.fixture
def problems(monkeypatch):
    """Collect Python exceptions raised inside Qt callbacks and any Qt warnings."""
    errors, messages = [], []
    monkeypatch.setattr(sys, "excepthook", lambda *exc: errors.append(exc))
    previous = qInstallMessageHandler(lambda mode, ctx, msg: messages.append(msg))
    yield errors, messages
    qInstallMessageHandler(previous)


def make_registrar(store, paths, with_baseline, make_worker=None):
    return BatchRegistrar(store, paths, with_baseline, make_worker or (lambda p: main_window.HashWorker(p)))


def on_file_finished(registrar, action):
    """Run action(registrar, outcome, number_finished) each time a file gets its outcome."""
    seen = []
    registrar.file_finished.connect(lambda outcome: (seen.append(outcome), action(registrar, outcome, len(seen))))
    return seen


def gated_hash(monkeypatch):
    """Replace hashing by a version that waits for `release`, hashes for real, then sets `hashed`."""
    entered, release, hashed = new_event(), new_event(), new_event()
    real = main_window.hash_file

    def gated(path, **kwargs):
        entered.set()
        assert release.wait(15)
        try:
            return real(path, **kwargs)
        finally:
            hashed.set()

    monkeypatch.setattr(main_window, "hash_file", gated)
    return entered, release, hashed


# ===== A. cancellation before hashing starts ======================================================================


def test_A1_cancel_between_files_never_opens_or_reads_the_next_file(app, store, tmp_path, db_path, monkeypatch):
    paths = make_files(tmp_path, 3)
    opened = []
    real_open = open
    monkeypatch.setattr(
        hashing, "open",
        lambda f, *a, **k: (opened.append(os.path.basename(str(f))), real_open(f, *a, **k))[1], raising=False,
    )
    registrar = make_registrar(store, paths, with_baseline=True)
    on_file_finished(registrar, lambda r, o, n: r.request_cancel() if n == 1 else None)
    summary = run_to_end(app, registrar)
    assert opened == ["f0.bin"]  # f1 and f2 were never even opened
    assert [o.outcome for o in summary.outcomes] == [REGISTERED_WITH_BASELINE, NOT_PROCESSED, NOT_PROCESSED]
    assert_outcomes_match_database(store, db_path, summary)


def test_A2_cancel_after_the_worker_exists_but_before_hashing_begins(app, store, tmp_path, db_path, monkeypatch):
    paths = make_files(tmp_path, 3)
    opened = []
    real_open = open
    monkeypatch.setattr(
        hashing, "open",
        lambda f, *a, **k: (opened.append(os.path.basename(str(f))), real_open(f, *a, **k))[1], raising=False,
    )
    entered, release, hashed = gated_hash(monkeypatch)  # the worker thread is parked just before hashing
    registrar = make_registrar(store, paths, True)
    summaries = []
    registrar.finished.connect(summaries.append)
    registrar.start()
    pump(app, entered.is_set)  # the worker exists and is running, but has not read anything
    registrar.request_cancel()  # cancellation arrives before the first read
    release.set()
    pump(app, lambda: bool(summaries))
    summary = summaries[0]
    assert opened == []  # the file was never opened, let alone read
    assert [o.outcome for o in summary.outcomes] == [CANCELLED, NOT_PROCESSED, NOT_PROCESSED]
    assert "nothing was recorded" in summary.outcomes[0].detail.lower()
    assert dump(db_path) == ([], [])
    assert_outcomes_match_database(store, db_path, summary)


def test_A3_cancel_before_any_file_without_baseline_is_saved(app, store, tmp_path, db_path):
    paths = make_files(tmp_path, 3)
    registrar = make_registrar(store, paths, with_baseline=False)
    registrar.request_cancel()  # even before the batch starts
    summary = run_to_end(app, registrar)
    assert [o.outcome for o in summary.outcomes] == [NOT_PROCESSED] * 3 and summary.cancelled
    assert dump(db_path) == ([], [])


# ===== B. cancellation during hashing ================================================================================


def test_B1_cancel_during_hashing_stops_at_the_read_boundary_and_keeps_earlier_files(app, store, tmp_path, db_path, monkeypatch):
    paths = make_files(tmp_path, 3, size=10_000)
    holder, reads = {}, []

    def hash_in_small_chunks(path, **kwargs):
        name = os.path.basename(str(path))

        def progress(done, total):
            if name == "f1.bin":
                reads.append(done)
                if done == 3_000:
                    holder["registrar"].request_cancel()  # cancel arrives in the middle of the read loop

        return REAL_HASH(path, chunk_size=1_000, progress_callback=progress, cancel_check=kwargs["cancel_check"])

    monkeypatch.setattr(main_window, "hash_file", hash_in_small_chunks)
    registrar = make_registrar(store, paths, True)
    holder["registrar"] = registrar
    summary = run_to_end(app, registrar)
    assert reads == [0, 1_000, 2_000, 3_000]  # stopped at the very next boundary: there is no 4,000
    assert [o.outcome for o in summary.outcomes] == [REGISTERED_WITH_BASELINE, CANCELLED, NOT_PROCESSED]
    files, baselines = dump(db_path)
    assert len(files) == 1 and len(baselines) == 1  # f0 intact; nothing partial for f1
    assert store.get_by_path(paths[0]) is not None and store.get_by_path(paths[1]) is None
    assert_outcomes_match_database(store, db_path, summary)


def test_B2_cancel_on_the_final_chunk_is_still_observed_at_the_next_boundary(app, store, tmp_path, db_path, monkeypatch):
    paths = make_files(tmp_path, 2, size=5_000)
    holder = {}

    def cancel_on_last_chunk(path, **kwargs):
        def progress(done, total):
            if os.path.basename(str(path)) == "f0.bin" and done == total:
                holder["registrar"].request_cancel()  # the final chunk has just been read

        return REAL_HASH(path, chunk_size=1_000, progress_callback=progress, cancel_check=kwargs["cancel_check"])

    monkeypatch.setattr(main_window, "hash_file", cancel_on_last_chunk)
    registrar = make_registrar(store, paths, True)
    holder["registrar"] = registrar
    summary = run_to_end(app, registrar)
    assert [o.outcome for o in summary.outcomes] == [CANCELLED, NOT_PROCESSED]  # not saved: cancellation came first
    assert dump(db_path) == ([], [])
    assert_outcomes_match_database(store, db_path, summary)


# ===== C / D. after hashing, before registration; immediately before the transaction ================================


def test_C_cancel_between_hash_completion_and_registration_registers_nothing(app, store, tmp_path, db_path, monkeypatch):
    paths = make_files(tmp_path, 1)
    holder = {}

    def cancel_as_hash_completes(path, **kwargs):
        result = REAL_HASH(path, **kwargs)
        holder["registrar"].request_cancel()  # the digest exists; nothing has been saved yet
        return result

    monkeypatch.setattr(main_window, "hash_file", cancel_as_hash_completes)
    registrar = make_registrar(store, paths, True)
    holder["registrar"] = registrar
    log = StatementLog(store)
    try:
        summary = run_to_end(app, registrar)
    finally:
        log.restore()
    assert [o.outcome for o in summary.outcomes] == [CANCELLED]
    assert log.count("BEGIN") == 0 and log.count("INSERT") == 0  # no transaction was even started
    assert dump(db_path) == ([], [])
    assert_outcomes_match_database(store, db_path, summary)


def test_D_a_pending_cancel_cannot_slip_into_registration(app, store, tmp_path, db_path, monkeypatch):
    """The hash result is queued, then the user cancels, then the result is handled: the cancel wins."""
    paths = make_files(tmp_path, 3)
    entered, release, hashed = gated_hash(monkeypatch)
    registrar = make_registrar(store, paths, True)
    log = StatementLog(store)
    summaries = []
    registrar.finished.connect(summaries.append)
    try:
        registrar.start()
        pump(app, entered.is_set)  # the first file is being hashed (blocked in the stand-in)
        release.set()
        assert hashed.wait(15)  # hashing is done; the result is queued for this thread, unhandled
        registrar.request_cancel()  # accepted BEFORE the result is handled
        pump(app, lambda: bool(summaries))
    finally:
        release.set()
        log.restore()
    summary = summaries[0]
    assert [o.outcome for o in summary.outcomes] == [CANCELLED, NOT_PROCESSED, NOT_PROCESSED]
    assert log.count("BEGIN") == 0  # no transaction ever began for that file
    assert dump(db_path) == ([], [])
    assert_outcomes_match_database(store, db_path, summary)


def test_D_the_opposite_order_registers_and_is_reported_as_registered(app, store, tmp_path, db_path):
    """The result is handled and committed first; the cancel arrives right after: it stays registered."""
    paths = make_files(tmp_path, 3)
    registrar = make_registrar(store, paths, True)
    # The outcome callback runs synchronously after the commit and before the next file can start.
    on_file_finished(registrar, lambda r, o, n: r.request_cancel() if n == 1 else None)
    summary = run_to_end(app, registrar)
    assert [o.outcome for o in summary.outcomes] == [REGISTERED_WITH_BASELINE, NOT_PROCESSED, NOT_PROCESSED]
    assert store.get_by_path(paths[0]) is not None  # the committed registration is never undone
    assert summary.cancelled
    assert_outcomes_match_database(store, db_path, summary)


# ===== E. cancellation racing a transaction ======================================================================


@pytest.mark.parametrize("hook, where", [
    ("before", "BEGIN"),   # cancel lands after the decision point, just before the transaction starts
    ("before", "COMMIT"),  # ... in the middle of the transaction
    ("after", "COMMIT"),   # ... immediately after the commit, before the outcome is recorded
])
@pytest.mark.parametrize("with_baseline", [True, False])
def test_E_a_cancel_that_races_a_transaction_never_changes_its_outcome(app, store, tmp_path, db_path, with_baseline, hook, where):
    paths = make_files(tmp_path, 3)
    registrar = make_registrar(store, paths, with_baseline)
    log = StatementLog(store)
    fired = []

    def cancel_once():
        if not fired:
            fired.append(1)
            registrar.request_cancel()

    getattr(log, hook)[where] = cancel_once
    try:
        summary = run_to_end(app, registrar)
    finally:
        log.restore()
    committed = REGISTERED_WITH_BASELINE if with_baseline else REGISTERED_WITHOUT_BASELINE
    assert fired == [1]
    # The first file had passed the decision point: it stays committed and is reported as committed.
    assert summary.outcomes[0].outcome == committed, summary.outcomes[0]
    assert store.get_by_path(paths[0]) is not None
    assert [o.outcome for o in summary.outcomes[1:]] == [NOT_PROCESSED] * 2  # and nothing further starts
    assert summary.cancelled and CANCELLED not in [o.outcome for o in summary.outcomes]  # no contradictory report
    files, baselines = dump(db_path)
    assert len(files) == 1 and len(baselines) == (1 if with_baseline else 0)
    assert_outcomes_match_database(store, db_path, summary)


def test_E_if_the_commit_itself_fails_the_file_is_reported_as_failed_not_cancelled(app, store, tmp_path, db_path):
    paths = make_files(tmp_path, 2)
    registrar = make_registrar(store, paths, False)
    log = StatementLog(store)

    def cancel_then_fail():
        registrar.request_cancel()
        raise sqlite3.OperationalError("disk I/O error")

    log.before["COMMIT"] = cancel_then_fail
    try:
        summary = run_to_end(app, registrar)
    finally:
        log.restore()
    assert summary.outcomes[0].outcome == STORAGE_FAILED  # rolled back, and that is what is reported
    assert [o.outcome for o in summary.outcomes[1:]] == [NOT_PROCESSED]
    assert dump(db_path) == ([], [])
    assert not store._conn.in_transaction
    assert_outcomes_match_database(store, db_path, summary)


# ===== F. cancellation between files ====================================================================================


@pytest.mark.parametrize("with_baseline", [True, False])
def test_F_cancel_between_files_agrees_with_the_database(app, store, tmp_path, db_path, with_baseline):
    paths = make_files(tmp_path, 6)
    store.add_registration(REAL_HASH(paths[0]))  # a pre-existing baseline that must not change
    before = dump(db_path)
    registrar = make_registrar(store, paths, with_baseline)
    on_file_finished(registrar, lambda r, o, n: r.request_cancel() if n == 3 else None)
    summary = run_to_end(app, registrar)
    kinds = [o.outcome for o in summary.outcomes]
    assert kinds[0] == ALREADY_REGISTERED and kinds[3:] == [NOT_PROCESSED] * 3
    assert summary.cancelled and summary.registered == 2 and summary.unprocessed == 3
    files, baselines = dump(db_path)
    assert files[:1] == before[0] and baselines[:1] == before[1]  # the earlier registration is untouched
    assert_outcomes_match_database(store, db_path, summary, preexisting=(paths[0],))


def test_independent_transactions_survive_a_failure_between_them(app, store, tmp_path, db_path, monkeypatch):
    paths = make_files(tmp_path, 4)
    real = store.add_registration_without_baseline

    def fail_second(path, size):
        if os.path.basename(str(path)) == "f1.bin":
            raise StorageError("the database is locked")
        return real(path, size)

    monkeypatch.setattr(store, "add_registration_without_baseline", fail_second)
    registrar = make_registrar(store, paths, False)
    on_file_finished(registrar, lambda r, o, n: r.request_cancel() if n == 3 else None)
    summary = run_to_end(app, registrar)
    assert [o.outcome for o in summary.outcomes] == [
        REGISTERED_WITHOUT_BASELINE, STORAGE_FAILED, REGISTERED_WITHOUT_BASELINE, NOT_PROCESSED]
    assert_outcomes_match_database(store, db_path, summary)


# ===== defect regressions ===============================================================================================


def test_an_unexpected_error_cannot_stall_the_batch(app, store, tmp_path, db_path, monkeypatch):
    paths = make_files(tmp_path, 4)
    real = store.add_registration_without_baseline

    def explode(path, size):
        if os.path.basename(str(path)) == "f1.bin":
            raise RuntimeError("not a StorageError at all")
        return real(path, size)

    monkeypatch.setattr(store, "add_registration_without_baseline", explode)
    registrar = make_registrar(store, paths, False)
    summary = run_to_end(app, registrar, timeout=10)  # this hung forever before the fix
    assert [o.outcome for o in summary.outcomes] == [
        REGISTERED_WITHOUT_BASELINE, STORAGE_FAILED, REGISTERED_WITHOUT_BASELINE, REGISTERED_WITHOUT_BASELINE]
    assert "Unexpected error" in summary.outcomes[1].detail and "Nothing was recorded" in summary.outcomes[1].detail
    assert_outcomes_match_database(store, db_path, summary)


def test_an_unexpected_error_inside_a_transaction_rolls_back_and_the_batch_continues(app, store, tmp_path, db_path):
    paths = make_files(tmp_path, 3)
    registrar = make_registrar(store, paths, True)
    log = StatementLog(store)
    inserts = []

    def second_baseline_insert_explodes():
        inserts.append(1)
        if len(inserts) == 2:  # f1's baseline, after its file row was already inserted in the same transaction
            raise ValueError("unexpected failure inside the transaction")

    log.before["INSERT INTO baselines"] = second_baseline_insert_explodes
    try:
        summary = run_to_end(app, registrar)
    finally:
        log.restore()
    assert [o.outcome for o in summary.outcomes] == [REGISTERED_WITH_BASELINE, STORAGE_FAILED, REGISTERED_WITH_BASELINE]
    assert store.get_by_path(paths[1]) is None  # the file row inserted before the failure was rolled back
    assert not store._conn.in_transaction
    assert_outcomes_match_database(store, db_path, summary)


def test_an_unexpected_error_during_the_eligibility_check_is_reported_and_skipped(app, store, tmp_path, db_path, monkeypatch):
    paths = make_files(tmp_path, 3)
    real = store.get_by_path

    def explode_for_f1(path):
        if os.path.basename(str(path)) == "f1.bin":
            raise RuntimeError("the lookup blew up")
        return real(path)

    monkeypatch.setattr(store, "get_by_path", explode_for_f1)
    registrar = make_registrar(store, paths, False)
    summary = run_to_end(app, registrar, timeout=10)
    assert [o.outcome for o in summary.outcomes] == [REGISTERED_WITHOUT_BASELINE, STORAGE_FAILED, REGISTERED_WITHOUT_BASELINE]
    monkeypatch.undo()
    assert_outcomes_match_database(store, db_path, summary)


def test_hash_file_does_not_open_a_file_when_cancellation_is_already_pending(tmp_path, monkeypatch):
    path = make_files(tmp_path, 1)[0]
    opened = []
    real_open = open
    monkeypatch.setattr(hashing, "open", lambda f, *a, **k: (opened.append(f), real_open(f, *a, **k))[1], raising=False)
    with pytest.raises(HashingCancelled):
        hash_file(path, cancel_check=lambda: True)
    assert opened == []
    assert hash_file(path).sha256  # and without a pending cancel it hashes normally


# ===== window shutdown ====================================================================================================


def open_window(app, store, tmp_path, count=4):
    folder = tmp_path / "library"
    folder.mkdir(exist_ok=True)
    for i in range(count):
        (folder / f"f{i}.bin").write_bytes((f"data {i} ".encode() * 3_000)[:10_000])
    w = MainWindow(store=store)
    w.show()
    w.discover_folder(str(folder))
    pump(app, lambda: w._thread is None and w._discovery_table.rowCount() == count)
    w.select_all_discovered()
    return w, [str(folder / f"f{i}.bin") for i in range(count)]


def start_batch(w, monkeypatch, with_baseline):
    monkeypatch.setattr(MainWindow, "_confirm_batch", lambda self, wb, n: True)
    w.register_batch(with_baseline)
    assert w._batch is not None


def finish_shutdown(app, w, problems):
    errors, messages = problems
    w.deleteLater()
    for _ in range(30):
        app.processEvents()
        time.sleep(0.002)
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
    app.processEvents()
    assert errors == [], f"an exception escaped a Qt callback: {errors}"
    assert not [m for m in messages if "still running" in m or "Destroyed while thread" in m], messages


def test_the_exception_capture_used_below_really_works(app, problems):
    errors, _ = problems

    class Emitter(QObject):
        ping = Signal()

    emitter = Emitter()
    emitter.ping.connect(lambda: 1 / 0)
    emitter.ping.emit()
    assert errors and errors[0][0] is ZeroDivisionError


def test_W_A_closing_before_any_batch_starts_is_normal(app, store, tmp_path, db_path, problems):
    w, _ = open_window(app, store, tmp_path)
    assert w._batch is None
    w.close()
    finish_shutdown(app, w, problems)
    assert dump(db_path) == ([], [])


def test_W_B_closing_while_a_file_is_hashed_stops_it_and_starts_nothing_new(app, store, tmp_path, db_path, monkeypatch, threads, problems):
    w, paths = open_window(app, store, tmp_path)
    started, hashing_paths = new_event(), []

    def block_until_cancelled(path, **kwargs):
        hashing_paths.append(os.path.basename(str(path)))
        started.set()
        while not kwargs["cancel_check"]():
            time.sleep(0.001)  # stands in for a long read, interruptible only at read boundaries
        raise HashingCancelled()

    monkeypatch.setattr(main_window, "hash_file", block_until_cancelled)
    start_batch(w, monkeypatch, True)
    pump(app, started.is_set)
    began = time.monotonic()
    w.close()  # the batch is hashing f0.bin right now
    assert time.monotonic() - began < 10  # the wait is bounded: the read stopped at its boundary
    assert w._batch is None
    finish_shutdown(app, w, problems)
    assert hashing_paths == ["f0.bin"]  # no new file ever started
    assert dump(db_path) == ([], [])  # nothing was registered for the interrupted file
    assert_no_thread_running(threads)
    assert not store._conn.in_transaction
    check_integrity(db_path)


def test_W_C_closing_between_files_keeps_completed_registrations(app, store, tmp_path, db_path, monkeypatch, threads, problems):
    w, paths = open_window(app, store, tmp_path, count=5)
    monkeypatch.setattr(MainWindow, "_confirm_batch", lambda self, wb, n: True)
    saved = []
    real = store.add_registration_without_baseline
    monkeypatch.setattr(store, "add_registration_without_baseline",
                        lambda p, s: (saved.append(os.path.basename(p)), real(p, s))[1])
    w.register_batch(False)
    w._batch.file_finished.connect(lambda outcome: w.close() if len(saved) == 2 else None)  # after the 2nd file
    pump(app, lambda: w._batch is None)
    finish_shutdown(app, w, problems)
    assert saved == ["f0.bin", "f1.bin"]  # no third file was started
    files, baselines = dump(db_path)
    assert len(files) == 2 and baselines == []
    assert_no_thread_running(threads)
    check_integrity(db_path)


@pytest.mark.parametrize("hook", ["before", "after"])
def test_W_D_closing_around_transaction_completion_keeps_the_commit(app, store, tmp_path, db_path, monkeypatch, threads, problems, hook):
    w, paths = open_window(app, store, tmp_path, count=3)
    log = StatementLog(store)
    fired = []

    def close_once():
        if not fired:
            fired.append(1)
            w.close()

    getattr(log, hook)["COMMIT"] = close_once
    try:
        start_batch(w, monkeypatch, True)
        pump(app, lambda: w._batch is None)
    finally:
        log.restore()
    finish_shutdown(app, w, problems)
    files, baselines = dump(db_path)
    assert len(files) == 1 and len(baselines) == 1  # the transaction in flight committed and stays committed
    assert store.get_by_path(paths[0]) is not None  # ... and nothing after it started
    assert store.get_by_path(paths[1]) is None
    assert not store._conn.in_transaction
    assert_no_thread_running(threads)
    check_integrity(db_path)


def test_W_E_closing_while_a_finished_hash_is_still_queued_registers_nothing(app, store, tmp_path, db_path, monkeypatch, threads, problems):
    w, paths = open_window(app, store, tmp_path, count=3)
    entered, release, hashed = gated_hash(monkeypatch)
    monkeypatch.setattr(MainWindow, "_confirm_batch", lambda self, wb, n: True)
    w.register_batch(True)
    pump(app, entered.is_set)  # the first file is being hashed
    release.set()
    assert hashed.wait(15)  # its result is now queued for the GUI thread, unhandled
    w.close()  # the window closes before that result is handled
    finish_shutdown(app, w, problems)
    assert dump(db_path) == ([], [])  # the queued result was discarded, not registered
    assert_no_thread_running(threads)


def test_W_F_no_worker_outlives_the_window_and_the_wait_is_bounded(app, store, tmp_path, db_path, monkeypatch, threads, problems):
    w, paths = open_window(app, store, tmp_path)
    started = new_event()

    def slow_until_cancelled(path, **kwargs):
        started.set()
        while not kwargs["cancel_check"]():
            time.sleep(0.001)
        raise HashingCancelled()

    monkeypatch.setattr(main_window, "hash_file", slow_until_cancelled)
    start_batch(w, monkeypatch, True)
    pump(app, started.is_set)
    began = time.monotonic()
    w.close()
    assert time.monotonic() - began < 5
    assert threads and not [t for t in threads if _running(t)]
    finish_shutdown(app, w, problems)
    assert_no_thread_running(threads)
    assert dump(db_path) == ([], [])
