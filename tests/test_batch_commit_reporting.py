"""Batch registration: a COMMITTED registration must be reported as committed, always.

An unexpected exception can strike (a) before the commit, which must roll back and
be reported as a failure with nothing left behind, or (b) after the commit has
succeeded, which must never turn a committed registration into a "failed" or
"cancelled" report, and must never cause a retry or an undo. These tests force
each case deterministically and then compare what is REPORTED with what is
actually in the disposable database.
"""

import os
import sqlite3
import sys

import pytest
from PySide6.QtWidgets import QApplication

from batch_support import (
    StatementLog,
    assert_outcomes_match_database,
    check_integrity,
    dump,
    make_files,
    run_to_end,
)
from hash_helper import main_window, storage
from hash_helper.batch import (
    CANCELLED,
    NOT_PROCESSED,
    REGISTERED_WITH_BASELINE,
    REGISTERED_WITHOUT_BASELINE,
    STORAGE_FAILED,
    BatchRegistrar,
)
from hash_helper.hashing import HashResult, hash_file
from hash_helper.storage import StorageError, Store

BOTH_MODES = pytest.mark.parametrize("with_baseline", [True, False], ids=["with-baseline", "without-baseline"])


@pytest.fixture(scope="session")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "appdata" / "reporting.db"


@pytest.fixture
def store(db_path):
    s = Store.open(db_path)
    yield s
    s.close()


@pytest.fixture
def errors(monkeypatch):
    """Exceptions that escape into Qt callbacks (printed by PySide) are collected, not hidden."""
    seen = []
    monkeypatch.setattr(sys, "excepthook", lambda *exc: seen.append(exc))
    return seen


def make_registrar(store, paths, with_baseline):
    return BatchRegistrar(store, paths, with_baseline, make_worker=lambda p: main_window.HashWorker(p))


def committed_kind(with_baseline):
    return REGISTERED_WITH_BASELINE if with_baseline else REGISTERED_WITHOUT_BASELINE


def inject(store, where, hook_name, error, only_first=True):
    """Make `error` happen just before/after the first COMMIT (the file in flight is the first one)."""
    log = StatementLog(store)
    fired = []

    def raiser():
        if only_first and fired:
            return
        fired.append(1)
        raise error

    getattr(log, hook_name)[where] = raiser
    return log, fired


# ===== (b) an exception AFTER the commit =============================================================================


@BOTH_MODES
@pytest.mark.parametrize("error", [
    RuntimeError("something unrelated blew up right after the commit"),
    sqlite3.OperationalError("a sqlite3 error reported after the commit"),  # the storage layer maps these to "nothing recorded"
], ids=["runtime-error", "sqlite-error"])
def test_an_exception_right_after_a_successful_commit_is_still_reported_as_registered(app, store, tmp_path, db_path, with_baseline, error):
    paths = make_files(tmp_path, 3)
    registrar = make_registrar(store, paths, with_baseline)
    log, fired = inject(store, "COMMIT", "after", error)
    try:
        summary = run_to_end(app, registrar)
    finally:
        log.restore()
    assert fired == [1]
    first = summary.outcomes[0]
    assert first.outcome == committed_kind(with_baseline), first  # NOT failed, NOT cancelled
    assert first.record is not None and first.record.baseline_sha256 == (None if not with_baseline else first.record.baseline_sha256)
    assert "committed" in first.detail.lower()  # the report says an error happened after the commit
    files, baselines = dump(db_path)
    assert len(files) == 3 and len(baselines) == (3 if with_baseline else 0)  # nothing retried, nothing undone, others fine
    assert [o.outcome for o in summary.outcomes] == [committed_kind(with_baseline)] * 3
    assert_outcomes_match_database(store, db_path, summary)


@BOTH_MODES
def test_a_post_commit_exception_with_a_pending_cancel_is_still_registered_not_cancelled(app, store, tmp_path, db_path, with_baseline):
    paths = make_files(tmp_path, 3)
    registrar = make_registrar(store, paths, with_baseline)
    log = StatementLog(store)
    fired = []

    def cancel_then_explode():
        if not fired:
            fired.append(1)
            registrar.request_cancel()
            raise RuntimeError("exception after the commit, with a cancel pending")

    log.after["COMMIT"] = cancel_then_explode
    try:
        summary = run_to_end(app, registrar)
    finally:
        log.restore()
    assert summary.outcomes[0].outcome == committed_kind(with_baseline)
    assert CANCELLED not in [o.outcome for o in summary.outcomes] and STORAGE_FAILED not in [o.outcome for o in summary.outcomes]
    assert [o.outcome for o in summary.outcomes[1:]] == [NOT_PROCESSED] * 2 and summary.cancelled
    assert store.get_by_path(paths[0]) is not None
    assert_outcomes_match_database(store, db_path, summary)


@BOTH_MODES
def test_if_the_database_cannot_be_asked_afterwards_the_report_is_honest_not_a_false_claim(app, store, tmp_path, db_path, with_baseline, monkeypatch):
    """Post-commit error AND the confirmation lookup fails: say plainly that it could not be confirmed."""
    paths = make_files(tmp_path, 2)
    registrar = make_registrar(store, paths, with_baseline)
    log, fired = inject(store, "COMMIT", "after", RuntimeError("boom after commit"))
    real_get = store.get_by_path
    state = {"after_failure": False}

    def get_by_path(path):
        if fired and os.path.basename(str(path)) == "f0.bin" and state["after_failure"] is False:
            state["after_failure"] = True
            raise StorageError("the database could not be read")
        return real_get(path)

    monkeypatch.setattr(store, "get_by_path", get_by_path)
    try:
        summary = run_to_end(app, registrar)
    finally:
        log.restore()
    first = summary.outcomes[0]
    assert first.outcome == STORAGE_FAILED
    assert "could not be confirmed" in first.detail and "Nothing was recorded" not in first.detail  # no false "nothing"
    assert CANCELLED != first.outcome
    assert summary.outcomes[1].outcome == committed_kind(with_baseline)  # the batch carried on
    check_integrity(db_path)


@BOTH_MODES
def test_a_record_that_is_not_ours_is_never_claimed_as_our_success(app, store, db_path, tmp_path, with_baseline):
    """Our store call fails, and the lookup finds a record that is NOT what we tried to save."""
    (path,) = make_files(tmp_path, 1)
    other = HashResult(path=path, size=1, sha256="f" * 64)  # someone else's registration, different baseline
    real_add = store.add_registration
    name = "add_registration" if with_baseline else "add_registration_without_baseline"

    def someone_else_wins_then_ours_fails(*args):
        real_add(other)
        raise StorageError("our own call failed")

    setattr(store, name, someone_else_wins_then_ours_fails)
    try:
        summary = run_to_end(app, make_registrar(store, [path], with_baseline))
    finally:
        delattr(store, name)  # back to the class method
    # With a baseline: a different digest is not our registration. Without: a record that HAS a baseline is not ours.
    outcome = summary.outcomes[0]
    assert outcome.outcome == STORAGE_FAILED and outcome.record is None
    assert "different registration" in outcome.detail  # says what is really there, not "nothing for this file"
    kept = store.get_by_path(path)
    assert kept is not None and kept.baseline_sha256 == "f" * 64  # the other registration was left untouched


# ===== (a) an exception BEFORE the commit still rolls back ======================================================================


@BOTH_MODES
@pytest.mark.parametrize("hook, where", [("before", "COMMIT"), ("before", "INSERT INTO registered_files")], ids=["before-commit", "before-first-insert"])
@pytest.mark.parametrize("error", [RuntimeError("unexpected"), sqlite3.OperationalError("disk I/O error")], ids=["runtime-error", "sqlite-error"])
def test_an_exception_before_the_commit_rolls_back_and_is_reported_as_failed(app, store, tmp_path, db_path, with_baseline, hook, where, error):
    paths = make_files(tmp_path, 3)
    registrar = make_registrar(store, paths, with_baseline)
    log, fired = inject(store, where, hook, error)
    try:
        summary = run_to_end(app, registrar)
    finally:
        log.restore()
    assert fired == [1]
    first = summary.outcomes[0]
    assert first.outcome == STORAGE_FAILED and "Nothing was recorded for this file" in first.detail
    assert store.get_by_path(paths[0]) is None  # no partial file record
    files, baselines = dump(db_path)
    assert len(files) == 2 and len(baselines) == (2 if with_baseline else 0)  # only the two files that succeeded
    assert not store._conn.in_transaction
    assert_outcomes_match_database(store, db_path, summary)


def test_an_exception_between_the_two_inserts_leaves_no_file_row_and_no_baseline(app, store, tmp_path, db_path):
    paths = make_files(tmp_path, 2)
    registrar = make_registrar(store, paths, True)
    log, fired = inject(store, "INSERT INTO baselines", "before", RuntimeError("fails after the file row was inserted"))
    try:
        summary = run_to_end(app, registrar)
    finally:
        log.restore()
    assert [o.outcome for o in summary.outcomes] == [STORAGE_FAILED, REGISTERED_WITH_BASELINE]
    assert store.get_by_path(paths[0]) is None
    assert_outcomes_match_database(store, db_path, summary)


# ===== (c) exceptions in reporting AFTER the outcome was decided ===================================================================


@BOTH_MODES
def test_a_failing_reporting_slot_cannot_change_a_committed_outcome_or_stall_the_batch(app, store, tmp_path, db_path, with_baseline, errors):
    paths = make_files(tmp_path, 3)
    registrar = make_registrar(store, paths, with_baseline)
    registrar.file_finished.connect(lambda outcome: 1 / 0)  # a UI handler that always raises
    registrar.progress.connect(lambda *a: 1 / 0)
    summary = run_to_end(app, registrar, timeout=10)
    assert [o.outcome for o in summary.outcomes] == [committed_kind(with_baseline)] * 3
    assert errors  # the handler errors were seen (and reported by Qt), not swallowed silently
    assert_outcomes_match_database(store, db_path, summary)


@BOTH_MODES
def test_an_exception_while_reporting_a_committed_file_does_not_add_a_failure_or_stall(app, store, tmp_path, db_path, with_baseline, errors, monkeypatch):
    paths = make_files(tmp_path, 3)
    registrar = make_registrar(store, paths, with_baseline)
    real_emit = registrar._emit_progress
    calls = {"n": 0}

    def flaky_progress(name):
        calls["n"] += 1
        if name == "" and calls["n"] <= 3:  # the "file finished" progress report of the first file(s)
            raise RuntimeError("the progress report itself failed")
        return real_emit(name)

    registrar._emit_progress = flaky_progress
    summary = run_to_end(app, registrar, timeout=10)
    kinds = [o.outcome for o in summary.outcomes]
    assert kinds == [committed_kind(with_baseline)] * 3  # exactly one outcome per file, none turned into failures
    assert len(summary.outcomes) == 3 and len({o.path for o in summary.outcomes}) == 3  # no duplicate reports
    assert_outcomes_match_database(store, db_path, summary)


# ===== the storage methods ==========================================================================================================


@pytest.mark.parametrize("method", ["add_registration", "add_registration_without_baseline"])
def test_the_returned_record_is_built_before_the_commit_so_nothing_can_fail_afterwards(store, tmp_path, db_path, monkeypatch, method):
    (path,) = make_files(tmp_path, 1)

    def exploding_record(*args, **kwargs):
        raise RuntimeError("could not build the record")

    monkeypatch.setattr(storage, "RegisteredFile", exploding_record)
    call = (lambda: store.add_registration(hash_file(path))) if method == "add_registration" else (lambda: store.add_registration_without_baseline(path, 3))
    with pytest.raises(RuntimeError):
        call()
    # Because the record is built INSIDE the transaction, its failure rolled everything back.
    assert dump(db_path) == ([], [])
    assert not store._conn.in_transaction


@pytest.mark.parametrize("method", ["add_registration", "add_registration_without_baseline"])
def test_the_store_itself_leaves_a_committed_row_when_something_fails_after_the_commit(store, tmp_path, db_path, method):
    """The store cannot undo a commit; it is the CALLER's job to report the truth (tested above)."""
    (path,) = make_files(tmp_path, 1)
    log = StatementLog(store)
    log.after["COMMIT"] = lambda: (_ for _ in ()).throw(RuntimeError("after the commit"))
    try:
        with pytest.raises(RuntimeError):
            if method == "add_registration":
                store.add_registration(hash_file(path))
            else:
                store.add_registration_without_baseline(path, 3)
    finally:
        log.restore()
    files, _ = dump(db_path)
    assert len(files) == 1  # committed, and untouched by the exception
    assert store.get_by_path(path) is not None
    check_integrity(db_path)
