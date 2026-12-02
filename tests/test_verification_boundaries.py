"""Verification history: the boundaries between hashing, saving, cancelling and closing.

Each failure ordering is forced deterministically (events and hooks on the database
connection, never sleeps) and what the window REPORTS is compared with what the
disposable database actually HOLDS. Synthetic files only.
"""

import sqlite3
import threading
import time

import pytest
from PySide6.QtWidgets import QApplication

from batch_support import StatementLog, check_integrity
from history_support import ABC, full_dump, history_counts, open_runs, rows
from hash_helper import main_window
from hash_helper.file_list import ATTEMPT, DEFINITIVE
from hash_helper.hashing import HashingCancelled, HashingError, hash_file
from hash_helper.main_window import PAGE_FILES, MainWindow
from hash_helper.storage import END_ABORTED, END_CANCELLED, StorageError, Store

UNIQUE_OTHER = "0" * 64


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
def window(app, store):
    w = MainWindow(store=store)
    w._tabs.setCurrentIndex(PAGE_FILES)  # these tests are about the Registered files page; the app opens on the Dashboard
    w.show()
    yield w
    w.close()


@pytest.fixture
def library(store, tmp_path):
    """One registered synthetic file with a baseline."""
    path = tmp_path / "abc.txt"
    path.write_bytes(b"abc")
    store.add_registration(hash_file(path))
    return path


def wait_until_idle(app, window, timeout=10.0):
    deadline = time.monotonic() + timeout
    while window._thread is not None:
        app.processEvents()
        assert time.monotonic() < deadline, "hashing did not finish"
        time.sleep(0.002)
    app.processEvents()


def verify(app, window, path):
    assert window.select_path(str(path))
    window.verify_selected()
    wait_until_idle(app, window)


def row(window):
    t = window._list
    return [t.cell_text(0, c) for c in range(t.columnCount())]


def cancelling_hash(path, progress_callback=None, cancel_check=None, **kwargs):
    while not cancel_check():
        time.sleep(0.002)
    raise HashingCancelled()


def forbid_hashing(monkeypatch):
    def refuse(*a, **k):
        raise AssertionError("the file must not be read")

    monkeypatch.setattr(main_window, "hash_file", refuse)


# -- starting: the run and its target are recorded BEFORE any hashing --------------------------------------------------


def test_the_run_and_target_exist_before_the_file_is_read(app, window, library, db_path, monkeypatch):
    seen = {}

    def inspecting_hash(path, progress_callback=None, cancel_check=None, **kwargs):
        seen["counts"] = history_counts(db_path)  # what the database holds while the file is being read
        return hash_file(path, progress_callback=progress_callback, cancel_check=cancel_check)

    monkeypatch.setattr(main_window, "hash_file", inspecting_hash)
    verify(app, window, library)
    assert seen["counts"] == (1, 1, 0, 0)  # run and target recorded, no result or end yet
    assert history_counts(db_path) == (1, 1, 1, 1)
    check_integrity(db_path)


def test_if_the_run_cannot_be_recorded_nothing_is_hashed(app, window, library, store, db_path, monkeypatch):
    forbid_hashing(monkeypatch)
    log = StatementLog(store)

    def fail():
        raise sqlite3.OperationalError("database is locked")

    log.before["INSERT INTO verification_runs"] = fail
    window.select_path(str(library))
    window.verify_selected()
    log.restore()
    assert window._thread is None
    assert "Verification did not start" in window._status.text() and "was not read" in window._status.text()
    assert history_counts(db_path) == (0, 0, 0, 0)
    assert row(window)[ATTEMPT] == "UNVERIFIED (never attempted)"


def test_if_the_target_cannot_be_recorded_the_run_is_rolled_back_too(app, window, library, store, db_path, monkeypatch):
    forbid_hashing(monkeypatch)
    log = StatementLog(store)

    def fail():
        raise sqlite3.OperationalError("disk I/O error")

    log.before["INSERT INTO verification_run_targets"] = fail
    window.select_path(str(library))
    window.verify_selected()
    log.restore()
    assert window._thread is None and "Verification did not start" in window._status.text()
    assert history_counts(db_path) == (0, 0, 0, 0)


# -- saving: failures between a finished hash and a saved result ----------------------------------------------------------


def first_commit_after_hashing(log, action):
    """Run ``action`` at the commit of the persist transaction (the second COMMIT: the first is the run's start)."""
    state = {"commits": 0}

    def hook():
        state["commits"] += 1
        if state["commits"] == 2:
            action()

    return hook


@pytest.mark.parametrize(
    "failing_statement",
    ["INSERT INTO verification_results", "INSERT INTO verification_run_ends"],
    ids=["result-insert-fails", "end-insert-fails"],
)
def test_a_failed_save_is_reported_as_not_saved_and_leaves_no_result(app, window, library, store, db_path, failing_statement):
    log = StatementLog(store)
    original_begin = store.begin_verification
    strikes = {"n": 0}

    def fail():
        strikes["n"] += 1
        if strikes["n"] == 1:  # the persist transaction; the best-effort 'aborted' end that follows must succeed
            raise sqlite3.OperationalError("disk is full")

    def begin_then_arm(*a, **k):
        run = original_begin(*a, **k)  # arm only after the run has started, so the failure strikes the SAVE
        log.before[failing_statement] = fail
        return run

    store.begin_verification = begin_then_arm
    verify(app, window, library)
    log.restore()
    store.begin_verification = original_begin

    assert "could NOT be saved" in window._status.text()
    assert "lost when the application closes" in window._status.text()
    assert "Saved to the verification history" not in window._status.text()
    assert window._values["Integrity status"].text() == "MATCH, NOT saved to history"
    assert history_counts(db_path)[2] == 0  # no result exists
    # the table shows only the database: no MATCH appears; the attempt is recorded as aborted
    assert row(window)[ATTEMPT].startswith("Aborted, no result") and row(window)[DEFINITIVE] == "None yet"
    assert rows(db_path, "SELECT state, reason FROM verification_run_ends") == [("aborted", "result_not_saved")]
    check_integrity(db_path)


def test_if_even_the_aborted_end_cannot_be_written_the_attempt_shows_no_completion(app, window, library, store, db_path):
    log = StatementLog(store)
    original_begin = store.begin_verification

    def begin_then_break(*a, **k):
        run = original_begin(*a, **k)

        def fail():
            raise sqlite3.OperationalError("disk is full")

        log.before["INSERT INTO verification_results"] = fail
        log.before["INSERT INTO verification_run_ends"] = fail
        return run

    store.begin_verification = begin_then_break
    verify(app, window, library)
    log.restore()
    store.begin_verification = original_begin
    assert "could NOT be saved" in window._status.text()
    assert history_counts(db_path) == (1, 1, 0, 0)
    assert row(window)[ATTEMPT].startswith("No completion recorded")  # unclassified, never "interrupted"
    assert "nterrupt" not in " ".join(row(window))
    check_integrity(db_path)
    assert open_runs(db_path) == [1]  # an unfinished run is a valid state


def test_a_commit_failure_before_the_commit_happened_is_reported_as_not_saved(app, window, library, store, db_path):
    log = StatementLog(store)
    log.before["COMMIT"] = first_commit_after_hashing(log, lambda: (_ for _ in ()).throw(sqlite3.OperationalError("disk I/O error")))
    verify(app, window, library)
    log.restore()
    assert history_counts(db_path)[2] == 0
    assert "could NOT be saved" in window._status.text() and "Saved to the verification history" not in window._status.text()
    assert row(window)[ATTEMPT] != "MATCH" and not row(window)[ATTEMPT].startswith("MATCH")


def test_a_commit_failure_AFTER_the_commit_happened_is_reported_as_saved(app, window, library, store, db_path):
    """The exception strikes after COMMIT succeeded: the database holds the result, so the report must say so."""
    log = StatementLog(store)
    log.after["COMMIT"] = first_commit_after_hashing(log, lambda: (_ for _ in ()).throw(sqlite3.OperationalError("connection lost")))
    verify(app, window, library)
    log.restore()
    assert history_counts(db_path) == (1, 1, 1, 1)
    assert "Saved to the verification history" in window._status.text()
    assert "could NOT be saved" not in window._status.text()
    assert row(window)[ATTEMPT].startswith("MATCH, ")
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("completed",)]  # not marked aborted
    check_integrity(db_path)


def test_when_the_database_cannot_be_read_back_the_report_says_it_is_unconfirmed(app, window, library, store, db_path, monkeypatch):
    log = StatementLog(store)

    def fail():
        raise sqlite3.OperationalError("disk is full")

    original_begin = store.begin_verification

    def begin_then_break(*a, **k):
        run = original_begin(*a, **k)
        log.before["INSERT INTO verification_results"] = fail
        return run

    store.begin_verification = begin_then_break
    monkeypatch.setattr(store, "find_result", lambda run: (_ for _ in ()).throw(StorageError("cannot read")))
    verify(app, window, library)
    log.restore()
    store.begin_verification = original_begin
    text = window._status.text()
    assert "not known whether" in text and "Saved to the verification history" not in text
    assert window._values["Integrity status"].text().endswith("could not be confirmed")


def test_an_incomplete_result_that_cannot_be_saved_is_not_reported_as_saved_either(app, window, library, store, db_path, monkeypatch):
    log = StatementLog(store)
    original_begin = store.begin_verification

    def begin_then_break(*a, **k):
        run = original_begin(*a, **k)

        def fail():
            raise sqlite3.OperationalError("disk is full")

        log.before["INSERT INTO verification_results"] = fail
        return run

    store.begin_verification = begin_then_break
    monkeypatch.setattr(
        main_window, "hash_file", lambda *a, **k: (_ for _ in ()).throw(HashingError("changed while read", "changed"))
    )
    verify(app, window, library)
    log.restore()
    store.begin_verification = original_begin
    assert "could NOT be saved" in window._status.text()
    assert history_counts(db_path)[2] == 0


# -- cancelling ----------------------------------------------------------------------------------------------------


def test_cancelling_during_hashing_records_a_cancelled_attempt_and_no_result(app, window, library, db_path, monkeypatch):
    monkeypatch.setattr(main_window, "hash_file", cancelling_hash)
    window.select_path(str(library))
    window.verify_selected()
    window._cancel_hashing()
    wait_until_idle(app, window)
    assert history_counts(db_path) == (1, 1, 0, 1)
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("cancelled",)]
    assert row(window)[ATTEMPT].startswith("Cancelled, no result") and row(window)[DEFINITIVE] == "None yet"
    assert "recorded in the history" in window._status.text()
    check_integrity(db_path)


def test_a_cancel_that_cannot_be_recorded_shows_no_completion_recorded(app, window, library, store, db_path, monkeypatch):
    monkeypatch.setattr(main_window, "hash_file", cancelling_hash)
    log = StatementLog(store)

    def fail():
        raise sqlite3.OperationalError("database is locked")

    log.before["INSERT INTO verification_run_ends"] = fail
    window.select_path(str(library))
    window.verify_selected()
    window._cancel_hashing()
    wait_until_idle(app, window)
    log.restore()
    assert "could not be recorded" in window._status.text()
    assert history_counts(db_path) == (1, 1, 0, 0)
    assert row(window)[ATTEMPT].startswith("No completion recorded")


def test_a_cancel_after_the_result_was_saved_changes_nothing(app, window, library, db_path):
    verify(app, window, library)
    before = full_dump(db_path)
    window._cancel_hashing()  # nothing is running
    app.processEvents()
    assert full_dump(db_path) == before
    assert row(window)[ATTEMPT].startswith("MATCH, ")


def test_a_cancelled_attempt_never_lets_an_older_match_look_current(app, window, library, db_path, monkeypatch):
    verify(app, window, library)
    first = row(window)
    monkeypatch.setattr(main_window, "hash_file", cancelling_hash)
    window.verify_selected()
    window._cancel_hashing()
    wait_until_idle(app, window)
    second = row(window)
    assert second[ATTEMPT].startswith("Cancelled, no result")  # the newest attempt is what it was
    assert second[DEFINITIVE] == first[DEFINITIVE].replace("historical,", "historical, older than the latest attempt,", 1)  # the MATCH keeps its own time and is labelled older


# -- closing the window ---------------------------------------------------------------------------------------------------


def test_closing_mid_verification_ends_the_attempt_as_cancelled_with_no_result(app, store, library, db_path, monkeypatch):
    monkeypatch.setattr(main_window, "hash_file", cancelling_hash)
    w = MainWindow(store=store)
    w.show()
    w.select_path(str(library))
    w.verify_selected()
    assert w._thread is not None
    w.close()
    assert history_counts(db_path) == (1, 1, 0, 1)
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("cancelled",)]
    check_integrity(db_path)


def test_a_hash_that_finished_but_was_not_yet_saved_is_discarded_on_close(app, store, library, db_path, monkeypatch):
    started, release = threading.Event(), threading.Event()
    real = hash_file

    def gated(path, progress_callback=None, cancel_check=None, **kwargs):
        started.set()
        assert release.wait(10)
        return real(path)  # completes even though a cancel was requested

    monkeypatch.setattr(main_window, "hash_file", gated)
    w = MainWindow(store=store)
    w.show()
    w.select_path(str(library))
    w.verify_selected()
    assert started.wait(10)
    release.set()
    w.close()  # the hash completes during close; its result must not be saved
    assert history_counts(db_path) == (1, 1, 0, 1)
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("cancelled",)]
    app.processEvents()
    assert history_counts(db_path) == (1, 1, 0, 1)  # and nothing arrives afterwards


def test_if_the_cancel_cannot_be_written_on_close_the_attempt_stays_unclassified(app, store, library, db_path, monkeypatch):
    monkeypatch.setattr(main_window, "hash_file", cancelling_hash)
    w = MainWindow(store=store)
    w.show()
    w.select_path(str(library))
    w.verify_selected()
    log = StatementLog(store)

    def fail():
        raise sqlite3.OperationalError("database is locked")

    log.before["INSERT INTO verification_run_ends"] = fail
    w.close()  # must not raise
    log.restore()
    assert history_counts(db_path) == (1, 1, 0, 0)
    check_integrity(db_path)
    assert open_runs(db_path) == [1]


# -- crash, other instances, opening --------------------------------------------------------------------------------------


def test_an_unfinished_run_is_shown_neutrally_and_opening_the_window_writes_nothing(app, store, library, db_path):
    record = store.get_by_path(library)
    store.begin_verification(record.id, ABC)  # as left by a crash, or by another instance still working
    before = full_dump(db_path)
    w = MainWindow(store=store)
    try:
        w.show()
        cells = [w._list.cell_text(0, c) for c in range(w._list.columnCount())]
        assert cells[ATTEMPT].startswith("No completion recorded")
        assert "nterrupt" not in " ".join(cells) and "abandon" not in " ".join(cells).lower()
        assert "another instance" in w._list.cell_tooltip(0, ATTEMPT)
        w._list.selectRow(0)
        assert w._list_verify_button.isEnabled()  # a new verification can be started at any time
    finally:
        w.close()
    assert full_dump(db_path) == before


def test_another_instance_finishing_its_run_replaces_no_completion_recorded(app, window, library, store, db_path):
    record = store.get_by_path(library)
    run = store.begin_verification(record.id, ABC)  # "another instance" starts a run
    window.refresh_list()
    assert row(window)[ATTEMPT].startswith("No completion recorded")
    store.record_verification_result(run, "MATCH", current_sha256=ABC, current_size=3)  # ...and finishes it
    window.refresh_list()
    assert row(window)[ATTEMPT].startswith("MATCH, ")


def test_a_new_verification_works_while_an_older_run_is_unfinished(app, window, library, store, db_path):
    store.begin_verification(store.get_by_path(library).id, ABC)  # an unfinished run from "earlier"
    verify(app, window, library)
    assert history_counts(db_path) == (2, 2, 1, 1)
    assert row(window)[ATTEMPT].startswith("MATCH, ")  # the newest attempt decides
    check_integrity(db_path)
    assert open_runs(db_path) == [1]


# -- what the user is told -------------------------------------------------------------------------------------------------


def test_a_saved_match_is_presented_as_a_timestamped_historical_record(app, window, library):
    import re

    verify(app, window, library)
    text = window._status.text()
    assert re.search(r"Saved to the verification history at \d{4}-\d\d-\d\d \d\d:\d\d:\d\d UTC", text)
    assert "historical record of that moment, not proof of the file's current state" in text
    assert row(window)[DEFINITIVE].startswith("MATCH, historical, ")
    assert "does not show the file's current state" in window._list.cell_tooltip(0, DEFINITIVE)


def test_every_verification_adds_a_new_run_and_never_edits_an_old_one(app, window, library, db_path):
    verify(app, window, library)
    first = full_dump(db_path)
    verify(app, window, library)
    second = full_dump(db_path)
    for table in ("verification_runs", "verification_run_targets", "verification_results", "verification_run_ends"):
        assert second["rows"][table][: len(first["rows"][table])] == first["rows"][table]  # old rows are identical
        assert len(second["rows"][table]) == len(first["rows"][table]) + 1
    assert second["rows"]["registered_files"] == first["rows"]["registered_files"]
    assert second["rows"]["baselines"] == first["rows"]["baselines"]


def test_the_list_reports_history_that_cannot_be_loaded_instead_of_never_attempted(app, window, library, store, monkeypatch):
    monkeypatch.setattr(store, "verification_overview", lambda: (_ for _ in ()).throw(StorageError("locked")))
    window.refresh_list()
    assert row(window)[ATTEMPT] == "History unavailable" == row(window)[DEFINITIVE]
    assert "verification history could not be loaded: locked" in window._list_note.text()
    assert window._list_note.isVisible()


# -- an uncertain run start that actually committed ------------------------------------------------------------------------


def test_a_run_start_that_committed_before_raising_is_reported_honestly(app, window, library, store, db_path, monkeypatch):
    """COMMIT succeeds, then the connection reports an error: the run exists, but nothing may be hashed."""
    forbid_hashing(monkeypatch)
    log = StatementLog(store)

    def fail():
        raise sqlite3.OperationalError("connection lost")

    log.after["COMMIT"] = fail  # strikes AFTER the start transaction's real COMMIT
    window.select_path(str(library))
    window.verify_selected()
    log.restore()
    text = window._status.text()
    assert window._thread is None  # nothing was hashed
    assert "Verification did not start" in text and "was not read" in text
    assert "A record of this attempt may exist" in text and "No completion recorded" in text
    assert history_counts(db_path) == (1, 1, 0, 0)  # the run really did commit
    check_integrity(db_path)
    assert open_runs(db_path) == [1]  # a valid, unfinished run: not corruption
    assert row(window)[ATTEMPT].startswith("No completion recorded") and row(window)[DEFINITIVE] == "None yet"
    # the user can simply try again, and the new attempt is independent of the unfinished one
    monkeypatch.setattr(main_window, "hash_file", hash_file)
    verify(app, window, library)
    assert history_counts(db_path) == (2, 2, 1, 1)
    assert row(window)[ATTEMPT].startswith("MATCH, ")
    check_integrity(db_path)
    assert open_runs(db_path) == [1]


def test_a_run_start_that_failed_before_committing_leaves_no_record_at_all(app, window, library, store, db_path, monkeypatch):
    forbid_hashing(monkeypatch)
    log = StatementLog(store)
    commits = []

    def fail():
        commits.append(1)
        raise sqlite3.OperationalError("disk I/O error")

    log.before["COMMIT"] = fail  # strikes BEFORE the real COMMIT: the transaction is rolled back
    window.select_path(str(library))
    window.verify_selected()
    log.restore()
    assert commits and window._thread is None
    assert "A record of this attempt may exist" not in window._status.text()
    assert history_counts(db_path) == (0, 0, 0, 0)


# -- Cancel pressed after hashing finished, but before the success slot runs ----------------------------------------------


def hash_finished_and_queued(app, window, library, monkeypatch, finish):
    """Start a verification, let its hash FINISH (result queued for the GUI thread, slot not yet run), and return.

    ``finish`` is "result" (a normal hash) or a HashingError to raise (a MISSING / INACCESSIBLE finding).
    """
    from PySide6.QtCore import Qt

    release, emitted = threading.Event(), threading.Event()

    def gated(path, progress_callback=None, cancel_check=None, **kwargs):
        assert release.wait(10)
        if finish != "result":
            raise finish
        return hash_file(path)  # completes: the cancel has not been requested yet

    monkeypatch.setattr(main_window, "hash_file", gated)
    window.select_path(str(library))
    window.verify_selected()  # the worker is now blocked inside the gated hash
    worker = window._worker
    signal = worker.succeeded if finish == "result" else worker.failed
    # a DIRECT connection runs in the worker thread at emit time, after the window's own (queued) slot was posted
    signal.connect(lambda *args: emitted.set(), Qt.ConnectionType.DirectConnection)
    release.set()
    assert emitted.wait(10)  # emitted and queued; the GUI thread has not processed it
    assert window._thread is not None and window._worker is worker


@pytest.mark.parametrize("finish", ["result", HashingError("not found", "missing")], ids=["MATCH-hash", "MISSING-finding"])
def test_a_cancel_before_persistence_begins_wins_and_the_unsaved_result_is_discarded(
    app, window, library, db_path, monkeypatch, finish
):
    """The rule: a cancel that arrives before the result transaction begins wins."""
    hash_finished_and_queued(app, window, library, monkeypatch, finish)
    assert history_counts(db_path) == (1, 1, 0, 0)  # nothing has been saved yet
    window._cancel_hashing()  # Cancel arrives after the hash finished, before the slot that would save it
    assert window._status.text() == "Cancelling…" and not window._cancel_button.isEnabled()
    wait_until_idle(app, window)  # the queued slot now runs, and finds the cancel
    assert history_counts(db_path) == (1, 1, 0, 1)  # the result was discarded; the attempt is recorded as cancelled
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("cancelled",)]
    assert "Cancelled" in window._status.text() and "Saved to the verification history" not in window._status.text()
    assert row(window)[ATTEMPT].startswith("Cancelled, no result") and window._digest.text() == ""
    assert window._select_button.isEnabled() and not window._cancel_button.isEnabled()
    check_integrity(db_path)


def test_a_cancel_once_persistence_has_begun_lets_that_transaction_finish(app, window, library, store, db_path, monkeypatch):
    """The other ordering: Cancel is pressed while the result transaction is running; it finishes and stands."""
    log = StatementLog(store)
    pressed = []

    def press_cancel_mid_transaction():
        pressed.append(window._status.text())
        window._cancel_hashing()  # the hash is done, so there is nothing left to cancel

    log.before["INSERT INTO verification_results"] = press_cancel_mid_transaction
    verify(app, window, library)
    log.restore()
    assert pressed  # the cancel was pressed during the transaction
    assert history_counts(db_path) == (1, 1, 1, 1)
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("completed",)]
    assert rows(db_path, "SELECT outcome FROM verification_results") == [("MATCH",)]
    assert "Saved to the verification history" in window._status.text() and "Cancelling" not in window._status.text()
    check_integrity(db_path)


def test_closing_the_window_once_persistence_has_begun_lets_that_transaction_finish(app, store, library, db_path, monkeypatch):
    w = MainWindow(store=store)
    w.show()
    log = StatementLog(store)
    commits = {"n": 0}

    def close_during_the_result_commit():
        commits["n"] += 1
        if commits["n"] == 2:  # 1 = the run's start, 2 = the result transaction
            w.close()

    log.before["COMMIT"] = close_during_the_result_commit
    verify(app, w, library)
    log.restore()
    assert commits["n"] >= 2
    assert history_counts(db_path) == (1, 1, 1, 1)  # the transaction finished: the result and its completed end
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("completed",)]  # not a contradictory second end
    check_integrity(db_path)


def test_a_cancel_that_wins_the_race_never_produces_a_result(app, window, library, db_path, monkeypatch):
    """The opposite ordering: the cancel is requested while hashing is still blocked."""
    release = threading.Event()

    def cancel_aware(path, progress_callback=None, cancel_check=None, **kwargs):
        assert release.wait(10)
        if cancel_check():
            raise HashingCancelled()
        return hash_file(path)

    monkeypatch.setattr(main_window, "hash_file", cancel_aware)
    window.select_path(str(library))
    window.verify_selected()
    window._cancel_hashing()  # before the hash can finish
    release.set()
    wait_until_idle(app, window)
    assert history_counts(db_path) == (1, 1, 0, 1)
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("cancelled",)]
    assert row(window)[ATTEMPT].startswith("Cancelled, no result") and "Saved to the verification history" not in window._status.text()
    check_integrity(db_path)


# -- an older definitive result is never presented as current (list level) ------------------------------------------------


OLDER = [("CHANGED", UNIQUE_OTHER, 9, None), ("MISSING", None, None, "missing"), ("INACCESSIBLE", None, None, "inaccessible")]


@pytest.mark.parametrize("older", OLDER, ids=[o[0] for o in OLDER])
@pytest.mark.parametrize("newer", ["cancelled", "aborted", "open"])
def test_the_list_never_presents_an_older_definitive_result_as_the_newest_attempt(app, window, library, store, older, newer):
    outcome, sha, size, reason = older
    record = store.get_by_path(library)
    run = store.begin_verification(record.id, ABC)
    store.record_verification_result(run, outcome, current_sha256=sha, current_size=size, reason=reason)
    newest = store.begin_verification(record.id, ABC)
    if newer != "open":
        store.end_verification(newest, END_CANCELLED if newer == "cancelled" else END_ABORTED)
    window.refresh_list()
    attempt_cell, definitive_cell = row(window)[ATTEMPT], row(window)[DEFINITIVE]
    label = {"cancelled": "Cancelled, no result", "aborted": "Aborted, no result", "open": "No completion recorded"}[newer]
    assert attempt_cell.startswith(label) and outcome not in attempt_cell  # the newest attempt is shown as what it was
    assert definitive_cell.startswith(f"{outcome}, historical") and ", historical" in definitive_cell
    assert ", older than the latest attempt, " in definitive_cell  # before the age: a cut-off column loses the age, never this
    assert "does not show the file's current state" in window._list.cell_tooltip(0, DEFINITIVE)
