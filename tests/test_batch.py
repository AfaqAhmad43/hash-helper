"""Tests for hash_helper.batch: reviewed batch registration, one transaction per file.

Synthetic files and disposable databases only. Hashing goes through the real
HashWorker; individual failures are injected by patching hash_file.
"""

import hashlib
import os
import sqlite3
import time

import pytest
from PySide6.QtCore import QTimer
from PySide6.QtWidgets import QApplication

from hash_helper import batch as batch_module
from hash_helper import hashing, main_window
from hash_helper.batch import (
    ALREADY_REGISTERED,
    CANCELLED,
    CHANGED_DURING_HASHING,
    FAILED_OUTCOMES,
    HASHING_FAILED,
    INACCESSIBLE,
    MISSING,
    NOT_ELIGIBLE,
    NOT_PROCESSED,
    REGISTERED_WITH_BASELINE,
    REGISTERED_WITHOUT_BASELINE,
    STORAGE_FAILED,
    BatchRegistrar,
    outcome_for_hashing_failure,
)
from hash_helper.hashing import HashingCancelled, HashingError, HashResult, hash_file
from hash_helper.storage import StorageError, Store


@pytest.fixture(scope="session")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "appdata" / "batch.db"


@pytest.fixture
def store(db_path):
    s = Store.open(db_path)
    yield s
    s.close()


def make_files(tmp_path, count=3, prefix="f"):
    folder = tmp_path / "files"
    folder.mkdir(exist_ok=True)
    paths = []
    for i in range(count):
        p = folder / f"{prefix}{i}.bin"
        p.write_bytes(f"content {i}".encode())
        paths.append(str(p))
    return paths


def counts(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return tuple(conn.execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in ("registered_files", "baselines"))
    finally:
        conn.close()


def rows(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return (conn.execute("SELECT * FROM registered_files ORDER BY id").fetchall(),
                conn.execute("SELECT * FROM baselines ORDER BY id").fetchall())
    finally:
        conn.close()


def snapshot(paths):
    return {p: (open(p, "rb").read(), os.stat(p).st_mtime_ns) for p in paths if os.path.exists(p)}


class Run:
    def __init__(self, registrar):
        self.registrar = registrar
        self.outcomes, self.progress, self.summaries = [], [], []
        registrar.file_finished.connect(self.outcomes.append)
        registrar.progress.connect(lambda *a: self.progress.append(a))
        registrar.finished.connect(self.summaries.append)

    @property
    def summary(self):
        return self.summaries[0]

    def by_name(self):
        return {os.path.basename(o.path): o for o in self.summary.outcomes}


def run_batch(app, store, paths, with_baseline, *, on_file=None, setup=None, timeout=20):
    registrar = BatchRegistrar(store, paths, with_baseline, make_worker=lambda p: main_window.HashWorker(p))
    run = Run(registrar)
    if on_file:
        registrar.file_finished.connect(lambda outcome: on_file(registrar, outcome, len(run.outcomes)))
    if setup:
        setup(registrar)
    registrar.start()
    deadline = time.monotonic() + timeout
    while not run.summaries:
        app.processEvents()
        assert time.monotonic() < deadline, "the batch did not finish"
        time.sleep(0.002)
    app.processEvents()
    return run


def slow_hash_factory(delay_for=None, seconds=0.0):
    """A hash_file stand-in: real hashing, but waits (honouring cancellation) before reading."""
    real = hash_file

    def fake(path, **kwargs):
        cancel = kwargs.get("cancel_check")
        if delay_for is None or os.path.basename(str(path)) in delay_for:
            end = time.monotonic() + seconds
            while time.monotonic() < end:
                if cancel and cancel():
                    raise HashingCancelled()
                time.sleep(0.005)
        return real(path, **kwargs)

    return fake


# -- both modes -----------------------------------------------------------------------------------------------------


def test_registration_without_baselines_never_reads_the_files(app, store, tmp_path, db_path, monkeypatch):
    paths = make_files(tmp_path)
    before = snapshot(paths)

    def forbidden(*a, **k):
        raise AssertionError("file contents must not be read")

    monkeypatch.setattr(main_window, "hash_file", forbidden)
    monkeypatch.setattr(hashing, "open", forbidden, raising=False)
    run = run_batch(app, store, paths, with_baseline=False)
    assert [o.outcome for o in run.summary.outcomes] == [REGISTERED_WITHOUT_BASELINE] * 3
    assert counts(db_path) == (3, 0)  # file records, and no baseline of any kind
    assert snapshot(paths) == before
    assert (run.summary.registered, run.summary.skipped, run.summary.failed, run.summary.unprocessed) == (3, 0, 0, 0)
    assert not run.summary.cancelled
    for p in paths:
        assert store.get_by_path(p).baseline_sha256 is None


def test_registration_with_baselines_hashes_each_file(app, store, tmp_path, db_path):
    paths = make_files(tmp_path)
    before = snapshot(paths)
    run = run_batch(app, store, paths, with_baseline=True)
    assert [o.outcome for o in run.summary.outcomes] == [REGISTERED_WITH_BASELINE] * 3
    assert counts(db_path) == (3, 3)
    for p in paths:
        assert store.get_by_path(p).baseline_sha256 == hashlib.sha256(open(p, "rb").read()).hexdigest()
    assert snapshot(paths) == before  # the files were only read


def test_records_are_independent_per_location_even_for_identical_content(app, store, tmp_path, db_path):
    a, b = tmp_path / "a.bin", tmp_path / "b.bin"
    a.write_bytes(b"same")
    b.write_bytes(b"same")
    run_batch(app, store, [str(a), str(b)], with_baseline=True)
    assert counts(db_path) == (2, 2) and store.get_by_path(a).id != store.get_by_path(b).id


def test_progress_is_reported_for_every_file(app, store, tmp_path):
    paths = make_files(tmp_path, 4)
    run = run_batch(app, store, paths, with_baseline=False)
    done_values = [p[0] for p in run.progress]
    assert done_values == sorted(done_values) and done_values[-1] == 4
    assert {p[1] for p in run.progress} == {4}  # the total never changes
    started = [p[2] for p in run.progress if p[2]]
    assert started == [os.path.basename(p) for p in paths]  # each file was announced by name
    assert run.progress[-1][3:] == (4, 0, 0)  # registered, skipped, failed


# -- per-file outcomes and isolation ---------------------------------------------------------------------------------


def test_every_kind_of_outcome_is_distinguished_and_only_good_files_are_saved(app, store, tmp_path, db_path, monkeypatch):
    ok, already, gone, locked, moving, odd, storage_bad, folder = (str(tmp_path / n) for n in
        ["ok.bin", "already.bin", "gone.bin", "locked.bin", "moving.bin", "odd.bin", "storage.bin", "a_folder"])
    for p in (ok, already, locked, moving, odd, storage_bad):
        open(p, "wb").write(b"data " + os.path.basename(p).encode())
    os.mkdir(folder)
    store.add_registration(hash_file(already))  # registered after "discovery"
    before_already = store.get_by_path(already)

    real = hash_file

    def hash_with_faults(path, **kwargs):
        name = os.path.basename(str(path))
        if name == "locked.bin":
            raise HashingError("Access denied: locked.bin", hashing.REASON_INACCESSIBLE)
        if name == "moving.bin":
            raise HashingError("The file changed while it was being read.", hashing.REASON_CHANGED)
        if name == "odd.bin":
            raise RuntimeError("something nobody expected")
        return real(path, **kwargs)

    monkeypatch.setattr(main_window, "hash_file", hash_with_faults)
    real_add = store.add_registration

    def add_with_fault(result):
        if os.path.basename(str(result.path)) == "storage.bin":
            raise StorageError("disk full")
        return real_add(result)

    monkeypatch.setattr(store, "add_registration", add_with_fault)
    run = run_batch(app, store, [ok, already, gone, locked, moving, odd, storage_bad, folder], with_baseline=True)
    got = run.by_name()
    assert got["ok.bin"].outcome == REGISTERED_WITH_BASELINE
    assert got["already.bin"].outcome == ALREADY_REGISTERED
    assert got["gone.bin"].outcome == MISSING
    assert got["locked.bin"].outcome == INACCESSIBLE
    assert got["moving.bin"].outcome == CHANGED_DURING_HASHING
    assert got["odd.bin"].outcome == HASHING_FAILED  # an unknown error is never a success
    assert got["storage.bin"].outcome == STORAGE_FAILED
    assert got["a_folder"].outcome == NOT_ELIGIBLE
    assert (run.summary.registered, run.summary.skipped, run.summary.failed, run.summary.unprocessed) == (1, 2, 5, 0)
    # Only the good file was added; the earlier registration is untouched; failed files left nothing behind.
    assert counts(db_path) == (2, 2)
    assert store.get_by_path(already) == before_already
    for name in ("gone.bin", "locked.bin", "moving.bin", "odd.bin", "storage.bin"):
        assert store.get_by_path(str(tmp_path / name)) is None
    assert all(o.outcome in FAILED_OUTCOMES for o in run.summary.outcomes if o.outcome not in
               (REGISTERED_WITH_BASELINE, ALREADY_REGISTERED, NOT_ELIGIBLE))


def test_a_failure_does_not_roll_back_earlier_files_or_stop_later_ones(app, store, tmp_path, db_path, monkeypatch):
    paths = make_files(tmp_path, 5)
    real_add = store.add_registration_without_baseline

    def flaky(path, size):
        if os.path.basename(str(path)) == "f2.bin":
            raise StorageError("the database is locked")
        return real_add(path, size)

    monkeypatch.setattr(store, "add_registration_without_baseline", flaky)
    run = run_batch(app, store, paths, with_baseline=False)
    assert [o.outcome for o in run.summary.outcomes] == [
        REGISTERED_WITHOUT_BASELINE, REGISTERED_WITHOUT_BASELINE, STORAGE_FAILED,
        REGISTERED_WITHOUT_BASELINE, REGISTERED_WITHOUT_BASELINE]
    assert counts(db_path) == (4, 0)
    assert "Nothing was recorded for this file" in run.summary.outcomes[2].detail


def test_a_baseline_that_cannot_be_stored_leaves_no_partial_record(app, store, tmp_path, db_path, monkeypatch):
    paths = make_files(tmp_path, 3)
    real = hash_file

    def corrupt_digest_for_middle(path, **kwargs):
        result = real(path, **kwargs)
        if os.path.basename(str(path)) == "f1.bin":
            return HashResult(path=result.path, size=result.size, sha256="not-a-sha256")
        return result

    monkeypatch.setattr(main_window, "hash_file", corrupt_digest_for_middle)
    run = run_batch(app, store, paths, with_baseline=True)
    assert [o.outcome for o in run.summary.outcomes] == [REGISTERED_WITH_BASELINE, STORAGE_FAILED, REGISTERED_WITH_BASELINE]
    assert counts(db_path) == (2, 2)  # the file record of the bad one was rolled back with its baseline
    assert store.get_by_path(paths[1]) is None


@pytest.mark.parametrize("with_baseline", [False, True])
def test_the_same_file_twice_is_registered_once(app, store, tmp_path, db_path, with_baseline):
    (path,) = make_files(tmp_path, 1)
    run = run_batch(app, store, [path, path], with_baseline=with_baseline)
    first = REGISTERED_WITH_BASELINE if with_baseline else REGISTERED_WITHOUT_BASELINE
    assert [o.outcome for o in run.summary.outcomes] == [first, ALREADY_REGISTERED]
    assert counts(db_path) == (1, 1 if with_baseline else 0)
    again = run_batch(app, store, [path], with_baseline=not with_baseline)  # the other mode must not add a baseline either
    assert [o.outcome for o in again.summary.outcomes] == [ALREADY_REGISTERED]
    assert counts(db_path) == (1, 1 if with_baseline else 0)


def test_eligibility_is_rechecked_against_the_database_for_every_file(app, store, tmp_path, db_path):
    paths = make_files(tmp_path, 3)

    def register_the_last_one_meanwhile(registrar, outcome, finished_count):
        if finished_count == 1:
            store.add_registration(hash_file(paths[2]))  # someone else registers it mid-batch

    run = run_batch(app, store, paths, with_baseline=True, on_file=register_the_last_one_meanwhile)
    assert [o.outcome for o in run.summary.outcomes] == [REGISTERED_WITH_BASELINE, REGISTERED_WITH_BASELINE, ALREADY_REGISTERED]
    assert counts(db_path) == (3, 3)  # one baseline each, none replaced


def test_eligibility_is_rechecked_against_the_file_system_for_every_file(app, store, tmp_path, db_path):
    paths = make_files(tmp_path, 3)

    def delete_the_next_file(registrar, outcome, finished_count):
        if finished_count == 1:
            os.unlink(paths[1])  # the test's own synthetic file vanishes after the batch was queued

    run = run_batch(app, store, paths, with_baseline=False, on_file=delete_the_next_file)
    assert [o.outcome for o in run.summary.outcomes] == [REGISTERED_WITHOUT_BASELINE, MISSING, REGISTERED_WITHOUT_BASELINE]
    assert counts(db_path) == (2, 0)


# -- cancellation ---------------------------------------------------------------------------------------------------------


def test_cancelling_between_files_keeps_earlier_registrations_and_leaves_the_rest_untouched(app, store, tmp_path, db_path):
    paths = make_files(tmp_path, 6)
    before = snapshot(paths)

    def cancel_after_two(registrar, outcome, finished_count):
        if finished_count == 2:
            registrar.request_cancel()

    run = run_batch(app, store, paths, with_baseline=False, on_file=cancel_after_two)
    names = [o.outcome for o in run.summary.outcomes]
    assert names == [REGISTERED_WITHOUT_BASELINE] * 2 + [NOT_PROCESSED] * 4
    assert run.summary.cancelled and (run.summary.registered, run.summary.unprocessed) == (2, 4)
    assert counts(db_path) == (2, 0)  # earlier successes are never rolled back
    for p in paths[2:]:
        assert store.get_by_path(p) is None
    assert snapshot(paths) == before
    assert "cancelled" in run.summary.text().lower() and "4 not processed" in run.summary.text()


def test_cancelling_while_a_file_is_being_hashed_registers_nothing_for_it(app, store, tmp_path, db_path, monkeypatch):
    paths = make_files(tmp_path, 4)
    monkeypatch.setattr(main_window, "hash_file", slow_hash_factory(delay_for={"f1.bin"}, seconds=30))
    holder = {}

    def setup(registrar):
        holder["r"] = registrar
        QTimer.singleShot(400, registrar.request_cancel)  # while f1.bin is "being read"

    started = time.monotonic()
    run = run_batch(app, store, paths, with_baseline=True, setup=setup)
    assert time.monotonic() - started < 10  # the hash was interrupted, not waited out
    assert [o.outcome for o in run.summary.outcomes] == [REGISTERED_WITH_BASELINE, CANCELLED, NOT_PROCESSED, NOT_PROCESSED]
    assert counts(db_path) == (1, 1) and store.get_by_path(paths[0]) is not None and store.get_by_path(paths[1]) is None
    assert run.summary.cancelled and run.summary.unprocessed == 3


def test_nothing_is_committed_after_cancellation_even_if_the_hash_just_finished(app, store, tmp_path, db_path, monkeypatch):
    paths = make_files(tmp_path, 3)
    real = hash_file
    holder = {}

    def cancel_as_the_hash_completes(path, **kwargs):
        result = real(path, **kwargs)
        if os.path.basename(str(path)) == "f1.bin":
            holder["r"].request_cancel()  # the user cancels just as this hash finishes
        return result

    monkeypatch.setattr(main_window, "hash_file", cancel_as_the_hash_completes)
    run = run_batch(app, store, paths, with_baseline=True, setup=lambda r: holder.update(r=r))
    assert [o.outcome for o in run.summary.outcomes] == [REGISTERED_WITH_BASELINE, CANCELLED, NOT_PROCESSED]
    assert counts(db_path) == (1, 1)  # not even the file whose hash had just completed


def test_cancelling_after_the_last_file_is_not_a_cancelled_batch(app, store, tmp_path):
    paths = make_files(tmp_path, 2)

    def cancel_at_the_end(registrar, outcome, finished_count):
        if finished_count == 2:
            registrar.request_cancel()

    run = run_batch(app, store, paths, with_baseline=False, on_file=cancel_at_the_end)
    assert not run.summary.cancelled and run.summary.registered == 2


def test_aborting_emits_nothing_and_leaves_no_thread_behind(app, store, tmp_path, db_path, monkeypatch):
    paths = make_files(tmp_path, 3)
    monkeypatch.setattr(main_window, "hash_file", slow_hash_factory(seconds=30))
    registrar = BatchRegistrar(store, paths, True, make_worker=lambda p: main_window.HashWorker(p))
    run = Run(registrar)
    registrar.start()
    for _ in range(60):  # let the first file start hashing
        app.processEvents()
        time.sleep(0.005)
    started = time.monotonic()
    registrar.abort()
    assert time.monotonic() - started < 10
    for _ in range(40):
        app.processEvents()
        time.sleep(0.005)
    assert run.summaries == [] and registrar._thread is None
    assert counts(db_path) == (0, 0)


# -- responsiveness and database restrictions ------------------------------------------------------------------------------


def test_the_event_loop_keeps_running_while_files_are_hashed(app, store, tmp_path, monkeypatch):
    """HASHING responsiveness: reading and hashing a file must never block the event loop.

    The database is made instantaneous BY CONSTRUCTION (no journal file and no disk sync, on this test's own connection
    only), so what is measured is hashing alone. Whether the loop also survives a slow database commit is a separate
    requirement with its own tests: tests/test_ui_responsiveness.py (the commits currently run on the UI thread).
    """
    store._conn.execute("PRAGMA journal_mode = MEMORY")
    store._conn.execute("PRAGMA synchronous = OFF")
    paths = make_files(tmp_path, 3)
    monkeypatch.setattr(main_window, "hash_file", slow_hash_factory(seconds=0.25))
    ticks = []
    timer = QTimer()
    timer.setInterval(10)
    timer.timeout.connect(lambda: ticks.append(time.monotonic()))
    timer.start()
    try:
        run = run_batch(app, store, paths, with_baseline=True)
    finally:
        timer.stop()
    assert run.summary.registered == 3
    assert len(ticks) >= 25  # ~0.75 s of hashing; a blocked loop would have produced almost none
    assert max(b - a for a, b in zip(ticks, ticks[1:])) < 0.2  # and never stalled for long


@pytest.mark.parametrize("with_baseline, expected", [(False, {"registered_files", "activity_log"}), (True, {"registered_files", "baselines", "activity_log"})])
def test_only_the_expected_tables_are_ever_written_and_nothing_is_changed_or_deleted(app, store, tmp_path, with_baseline, expected):
    paths = make_files(tmp_path, 2)
    seen = []

    def authorizer(action, table, *rest):
        if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
            seen.append((action, table))
        return sqlite3.SQLITE_OK

    store._conn.set_authorizer(authorizer)
    try:
        run_batch(app, store, paths, with_baseline=with_baseline)
    finally:
        store._conn.set_authorizer(None)
    # (SQLite reports a statement once, when it is prepared, so repeats are not listed again.)
    assert {t for a, t in seen if a == sqlite3.SQLITE_INSERT} == expected  # without baselines, never the baselines table
    assert not [a for a, t in seen if a != sqlite3.SQLITE_INSERT]  # no UPDATE and no DELETE, ever


def test_existing_registrations_and_baselines_are_never_touched(app, store, tmp_path, db_path):
    paths = make_files(tmp_path, 4)
    store.add_registration(hash_file(paths[0]))
    store.add_registration_without_baseline(paths[1], 9)
    before_files, before_baselines = rows(db_path)
    run = run_batch(app, store, paths, with_baseline=True)
    assert [o.outcome for o in run.summary.outcomes[:2]] == [ALREADY_REGISTERED, ALREADY_REGISTERED]
    after_files, after_baselines = rows(db_path)
    assert after_files[:2] == before_files and after_baselines[:1] == before_baselines  # byte-for-byte the same
    assert len(after_files) == 4 and len(after_baselines) == 3


# -- classification and summary ---------------------------------------------------------------------------------------------


@pytest.mark.parametrize("reason, expected", [
    (hashing.REASON_MISSING, MISSING), (hashing.REASON_INACCESSIBLE, INACCESSIBLE), (hashing.REASON_READ_ERROR, INACCESSIBLE),
    (hashing.REASON_CHANGED, CHANGED_DURING_HASHING), (hashing.REASON_NOT_A_FILE, NOT_ELIGIBLE),
    ("unexpected", HASHING_FAILED), ("something new", HASHING_FAILED), ("", HASHING_FAILED)])
def test_hashing_failures_are_classified_and_unknown_ones_are_never_successes(reason, expected):
    outcome = outcome_for_hashing_failure(reason)
    assert outcome == expected and outcome not in batch_module.SUCCESS_OUTCOMES


def test_summary_text_mentions_every_group():
    summary = batch_module.BatchSummary(total=6, outcomes=[
        batch_module.FileOutcome("a", REGISTERED_WITH_BASELINE), batch_module.FileOutcome("b", REGISTERED_WITHOUT_BASELINE),
        batch_module.FileOutcome("c", ALREADY_REGISTERED), batch_module.FileOutcome("d", MISSING),
        batch_module.FileOutcome("e", CANCELLED), batch_module.FileOutcome("f", NOT_PROCESSED)], cancelled=True)
    text = summary.text()
    assert "2 registered (1 with baseline, 1 without)" in text and "1 skipped" in text
    assert "1 failed" in text and "2 not processed (of 6)" in text and text.startswith("Batch cancelled.")
