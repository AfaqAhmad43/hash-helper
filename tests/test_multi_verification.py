"""Multi-file verification (Slice 10): workflows, preflight, lifecycle, boundaries and failures.

Synthetic files and disposable databases only. Orderings are forced with events and hooks,
never with sleeps.
"""

import sqlite3
import threading

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from batch_support import StatementLog, check_integrity
from history_support import ABC, HELLO, full_dump, history_counts, open_runs, rows
from multi_support import (
    ControlledHash,
    make_library,
    pump_until,
    rows_by_name,
    select_names,
    snapshot,
    wait_run,
)
from hash_helper import main_window, storage
from hash_helper.hashing import hash_file
from hash_helper.main_window import MainWindow
from hash_helper.multi_verify import RunSummary, VerificationRunner
from hash_helper.storage import (
    SKIP_NO_BASELINE,
    SKIP_NOT_REGISTERED,
    StorageError,
    Store,
)


@pytest.fixture(scope="session")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "appdata" / "multi.db"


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
def hasher(monkeypatch):
    controlled = ControlledHash()
    monkeypatch.setattr(main_window, "hash_file", controlled)
    return controlled


def abc_set(store, tmp_path, with_baseline=(True, True, True)):
    """Three registered files: a, b, c (b and c share content with different names)."""
    return make_library(
        store,
        tmp_path,
        [("a.bin", b"abc", with_baseline[0]), ("b.bin", b"hello", with_baseline[1]), ("c.bin", b"abc", with_baseline[2])],
    )


def run_all(app, window):
    window.refresh_list()
    window.verify_all_registered()
    wait_run(app, window)


def run_rows(db_path, sql):
    return rows(db_path, sql)


# -- store: starting a multi-file run ---------------------------------------------------------------------------------------


def test_the_start_records_one_multi_file_run_with_every_eligible_target(store, db_path, tmp_path):
    lib = abc_set(store, tmp_path, with_baseline=(True, False, True))
    ids = [lib[n][0].id for n in ("a.bin", "b.bin", "c.bin")]
    started = store.begin_multi_verification(ids)
    assert started.run_id == 1 and [t.record.file_name for t in started.targets] == ["a.bin", "c.bin"]
    assert [(s.path, s.reason) for s in started.skipped] == [(str(lib["b.bin"][1]), SKIP_NO_BASELINE)]
    assert history_counts(db_path) == (1, 2, 0, 0)  # recorded before anything is hashed; no result, no end
    assert rows(db_path, "SELECT scope FROM verification_runs") == [("multi_file",)]
    assert rows(db_path, "SELECT file_id FROM verification_run_targets ORDER BY file_id") == [(ids[0],), (ids[2],)]
    check_integrity(db_path)
    assert open_runs(db_path) == [1]  # unfinished: valid


def test_each_target_carries_the_baseline_and_registration_as_re_read_at_start(store, db_path, tmp_path):
    lib = abc_set(store, tmp_path)
    started = store.begin_multi_verification([lib["a.bin"][0].id])
    target = started.targets[0]
    assert target.record.baseline_sha256 == ABC and target.run.baseline_id == 1 and target.record.path == str(lib["a.bin"][1])
    assert rows(db_path, "SELECT baseline_id FROM verification_run_targets") == [(1,)]


def test_nothing_eligible_means_no_run_at_all(store, db_path, tmp_path):
    lib = abc_set(store, tmp_path, with_baseline=(False, False, False))
    started = store.begin_multi_verification([r[0].id for r in lib.values()] + [999])
    assert started.run_id is None and started.targets == ()
    assert sorted(s.reason for s in started.skipped) == [SKIP_NOT_REGISTERED, SKIP_NO_BASELINE, SKIP_NO_BASELINE, SKIP_NO_BASELINE]
    assert history_counts(db_path) == (0, 0, 0, 0)  # no empty run
    assert store.begin_multi_verification([]).run_id is None and history_counts(db_path) == (0, 0, 0, 0)


def test_a_file_listed_twice_is_one_target(store, db_path, tmp_path):
    lib = abc_set(store, tmp_path)
    fid = lib["a.bin"][0].id
    started = store.begin_multi_verification([fid, fid, fid])
    assert len(started.targets) == 1 and history_counts(db_path) == (1, 1, 0, 0)


def test_the_start_re_reads_the_database_and_ignores_what_the_caller_remembered(store, db_path, tmp_path):
    """A file that had no baseline when the list was drawn, and has one now, is eligible; an unknown id is skipped."""
    lib = abc_set(store, tmp_path, with_baseline=(True, False, True))
    stale_record = lib["b.bin"][0]
    assert stale_record.baseline_sha256 is None  # what a stale list would show
    store.add_initial_baseline(stale_record.id, hash_file(lib["b.bin"][1]))  # e.g. another instance, meanwhile
    started = store.begin_multi_verification([stale_record.id, 12345])
    assert [t.record.file_name for t in started.targets] == ["b.bin"]
    assert started.targets[0].record.baseline_sha256 == HELLO
    assert [(s.file_id, s.reason) for s in started.skipped] == [(12345, SKIP_NOT_REGISTERED)]


def test_starting_never_creates_or_changes_a_baseline(store, db_path, tmp_path):
    lib = abc_set(store, tmp_path, with_baseline=(True, False, True))
    before = full_dump(db_path, ["registered_files", "baselines"])
    store.begin_multi_verification([r[0].id for r in lib.values()])
    assert full_dump(db_path, ["registered_files", "baselines"]) == before


def test_if_the_run_cannot_be_recorded_nothing_is_recorded(store, db_path, tmp_path):
    lib = abc_set(store, tmp_path)
    log = StatementLog(store)

    def fail():
        raise sqlite3.OperationalError("disk I/O error")

    log.before["INSERT INTO verification_run_targets"] = fail
    with pytest.raises(StorageError, match="could not be started and no file was read"):
        store.begin_multi_verification([r[0].id for r in lib.values()])
    log.restore()
    assert history_counts(db_path) == (0, 0, 0, 0)  # the run insert was rolled back with the failed target


def test_a_start_that_committed_before_raising_says_a_record_may_exist(store, db_path, tmp_path):
    lib = abc_set(store, tmp_path)
    log = StatementLog(store)

    def lose():
        raise sqlite3.OperationalError("connection lost")

    log.after["COMMIT"] = lose
    with pytest.raises(StorageError, match="A record of this run may exist"):
        store.begin_multi_verification([r[0].id for r in lib.values()])
    log.restore()
    assert history_counts(db_path) == (1, 3, 0, 0)  # it did commit
    check_integrity(db_path)


def test_results_commit_independently_and_the_last_one_completes_the_run(store, db_path, tmp_path):
    lib = abc_set(store, tmp_path)
    started = store.begin_multi_verification([lib[n][0].id for n in ("a.bin", "b.bin", "c.bin")])
    first, second, third = (t.run for t in started.targets)
    store.record_verification_result(first, "MATCH", current_sha256=ABC, current_size=3, complete_run=False)
    assert history_counts(db_path) == (1, 3, 1, 0)  # saved on its own; the run is still open
    store.record_verification_result(second, "INCOMPLETE", reason="changed", complete_run=False)
    with pytest.raises(sqlite3.DatabaseError, match="needs a result for every target"):
        store._conn.execute("INSERT INTO verification_run_ends (run_id, state, ended_at) VALUES (1, 'completed', 't')")
    store.record_verification_result(third, "MATCH", current_sha256=ABC, current_size=3)  # the last one completes it
    assert history_counts(db_path) == (1, 3, 3, 1)
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("completed",)]
    check_integrity(db_path)


def test_a_filtered_overview_agrees_with_the_full_one(store, tmp_path):
    lib = abc_set(store, tmp_path)
    started = store.begin_multi_verification([r[0].id for r in lib.values()])
    store.record_verification_result(started.targets[0].run, "MATCH", current_sha256=ABC, current_size=3, complete_run=False)
    full = store.verification_overview()
    ids = [r[0].id for r in lib.values()]
    assert store.verification_overview([ids[0]]) == {ids[0]: full[ids[0]]}
    assert store.verification_overview(ids) == full
    assert store.verification_overview([]) == {} and store.verification_overview([9999]) == {}


# -- the workflows: Verify All Registered Files and Verify Selected -----------------------------------------------------------


def test_verify_all_runs_every_eligible_file_in_one_multi_file_run(app, window, store, db_path, tmp_path, hasher):
    lib = abc_set(store, tmp_path)
    run_all(app, window)
    assert hasher.calls == ["a.bin", "b.bin", "c.bin"]  # sequential, in registration order
    assert history_counts(db_path) == (1, 3, 3, 1)
    assert rows(db_path, "SELECT scope FROM verification_runs") == [("multi_file",)]
    assert rows(db_path, "SELECT state, reason FROM verification_run_ends") == [("completed", None)]
    assert [r[0] for r in rows(db_path, "SELECT outcome FROM verification_results ORDER BY id")] == ["MATCH"] * 3
    states = rows_by_name(window)
    assert all(c3.startswith("MATCH, recorded ") and "(historical)" in c4 for c3, c4 in states.values())
    assert "Verification run completed: 3 of 3 files have a saved result (3 MATCH" in window._status.text()
    assert "not proof of the files' current state" in window._status.text()
    assert window._verifier is None and window._select_button.isEnabled() and not window._cancel_button.isEnabled()
    check_integrity(db_path)


def test_verify_selected_only_touches_the_selected_files(app, window, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path)
    window.refresh_list()
    select_names(window, "a.bin", "c.bin")
    assert window._list.selected_count() == 2 and window._list_verify_selected_button.isEnabled()
    window.verify_selected_files()
    wait_run(app, window)
    assert hasher.calls == ["a.bin", "c.bin"]
    assert history_counts(db_path) == (1, 2, 2, 1)
    states = rows_by_name(window)
    assert states["a.bin"][0].startswith("MATCH") and states["c.bin"][0].startswith("MATCH")
    assert states["b.bin"] == ("UNVERIFIED (never attempted)", "None yet")  # not selected: no attempt at all
    assert [window._list.cell_text(r, 0) for r in range(3) if window._list.item(r, 0).isSelected()] == ["a.bin", "c.bin"]
    check_integrity(db_path)


def test_both_workflows_use_the_same_multi_file_run_implementation(app, window, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path)
    window.refresh_list()
    select_names(window, "a.bin")
    window.verify_selected_files()  # one file is still a multi_file run
    wait_run(app, window)
    window.verify_all_registered()
    wait_run(app, window)
    assert rows(db_path, "SELECT scope FROM verification_runs ORDER BY id") == [("multi_file",), ("multi_file",)]
    assert history_counts(db_path) == (2, 4, 4, 2)


def test_mixed_eligible_and_unbaselined_registrations(app, window, store, db_path, tmp_path, hasher):
    lib = abc_set(store, tmp_path, with_baseline=(True, False, True))
    run_all(app, window)
    assert hasher.calls == ["a.bin", "c.bin"]  # the unbaselined file is never read
    assert history_counts(db_path) == (1, 2, 2, 1)
    text = window._status.text()
    assert "Skipped 1 file with no trusted baseline" in text and "b.bin" in text and "Create Baseline" in text
    assert rows_by_name(window)["b.bin"] == ("No baseline", "No baseline")
    assert store.get_by_path(lib["b.bin"][1]).baseline_sha256 is None  # no baseline was created
    assert rows(db_path, "SELECT count(*) FROM baselines") == [(2,)]
    check_integrity(db_path)


def test_selected_with_mixed_eligibility_reports_counts_and_reasons(app, window, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path, with_baseline=(True, False, False))
    window.refresh_list()
    select_names(window, "a.bin", "b.bin", "c.bin")
    seen = {}
    window.verify_selected_files()
    seen["start"] = window._status.text()
    wait_run(app, window)
    assert "Verifying 1 eligible file" in seen["start"] and "2 files skipped" in seen["start"]
    assert "Skipped 2 files with no trusted baseline" in seen["start"] and "b.bin, c.bin" in seen["start"]
    assert "Skipped 2 files with no trusted baseline" in window._status.text()


def test_no_selection_starts_nothing(app, window, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path)
    window.refresh_list()
    window._list.clearSelection()
    window._update_buttons()
    assert not window._list_verify_selected_button.isEnabled()
    window.verify_selected_files()
    assert "Select one or more registered files" in window._status.text()
    assert window._verifier is None and history_counts(db_path) == (0, 0, 0, 0) and hasher.calls == []


def test_no_eligible_files_explains_why_and_creates_no_run(app, window, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path, with_baseline=(False, False, False))
    window.refresh_list()
    select_names(window, "a.bin", "b.bin")
    window.verify_selected_files()
    text = window._status.text()
    assert "Verification did not start" in text and "none of the 2 files can be verified" in text
    assert "Skipped 2 files with no trusted baseline" in text and "Nothing was read or recorded" in text
    assert window._verifier is None and history_counts(db_path) == (0, 0, 0, 0) and hasher.calls == []
    window.verify_all_registered()
    assert "none of the 3 files can be verified" in window._status.text()
    assert history_counts(db_path) == (0, 0, 0, 0)


def test_verify_all_with_nothing_registered(app, window, db_path, hasher):
    assert not window._list_verify_all_button.isEnabled()
    window.verify_all_registered()
    assert "nothing to verify" in window._status.text()
    assert history_counts(db_path) == (0, 0, 0, 0) and hasher.calls == []


def test_verify_all_reads_the_database_not_the_stale_list(app, window, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path)
    window.refresh_list()
    late = make_library(store, tmp_path, [("late.bin", b"hello", True)])  # registered after the list was drawn
    assert window._list.rowCount() == 3
    window.verify_all_registered()
    wait_run(app, window)
    assert hasher.calls == ["a.bin", "b.bin", "c.bin", "late.bin"]
    assert window._list.rowCount() == 4 and rows_by_name(window)["late.bin"][0].startswith("MATCH")


def test_verify_selected_revalidates_a_stale_selection(app, window, store, db_path, tmp_path, hasher):
    lib = abc_set(store, tmp_path, with_baseline=(True, False, True))
    window.refresh_list()
    select_names(window, "b.bin")  # the list says: no baseline
    assert rows_by_name(window)["b.bin"][0] == "No baseline"
    store.add_initial_baseline(lib["b.bin"][0].id, hash_file(lib["b.bin"][1]))  # it has one by the time of the click
    window.verify_selected_files()
    wait_run(app, window)
    assert hasher.calls == ["b.bin"] and rows_by_name(window)["b.bin"][0].startswith("MATCH")
    # and a selection naming a registration that no longer exists is simply set aside
    window._start_multi_verification([lib["a.bin"][0].id, 4242])
    wait_run(app, window)
    assert "no longer registered" not in window._status.text() or "file #4242" in window._status.text()
    assert "file #4242" in window._status.text()


# -- outcomes ---------------------------------------------------------------------------------------------------------------


def test_all_five_outcomes_in_one_run(app, window, store, db_path, tmp_path, hasher):
    lib = make_library(
        store,
        tmp_path,
        [(f"{n}.bin", b"abc", True) for n in ("match", "changed", "missing", "locked", "unstable")],
    )
    lib["changed.bin"][1].write_bytes(b"different")
    lib["missing.bin"][1].unlink()
    hasher.fail("locked.bin", "inaccessible")
    hasher.fail("unstable.bin", "changed", "The file changed while it was being read.")
    run_all(app, window)
    found = dict(rows(db_path, "SELECT f.file_name, r.outcome FROM verification_results r "
                                "JOIN registered_files f ON f.id = r.file_id"))
    assert found == {
        "match.bin": "MATCH",
        "changed.bin": "CHANGED",
        "missing.bin": "MISSING",
        "locked.bin": "INACCESSIBLE",
        "unstable.bin": "INCOMPLETE",
    }
    detail = dict(rows(db_path, "SELECT f.file_name, r.current_sha256 IS NOT NULL FROM verification_results r "
                                 "JOIN registered_files f ON f.id = r.file_id"))
    assert detail == {"match.bin": 1, "changed.bin": 1, "missing.bin": 0, "locked.bin": 0, "unstable.bin": 0}
    assert rows(db_path, "SELECT reason FROM verification_results WHERE outcome = 'INCOMPLETE'") == [("changed",)]
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("completed",)]  # INCOMPLETE is valid in a completed run
    assert "(1 MATCH, 1 CHANGED, 1 MISSING, 1 INACCESSIBLE, 1 could not be completed)" in window._status.text()
    states = rows_by_name(window)
    assert states["unstable.bin"][0].startswith("Could not be completed") and states["unstable.bin"][1] == "None yet"
    assert states["changed.bin"][0].startswith("CHANGED, recorded") and states["missing.bin"][0].startswith("MISSING, recorded")
    check_integrity(db_path)


def test_a_baseline_is_never_replaced_even_when_every_file_changed(app, window, store, db_path, tmp_path, hasher):
    lib = abc_set(store, tmp_path)
    for _, path in lib.values():
        path.write_bytes(b"completely different")
    before = full_dump(db_path, ["registered_files", "baselines"])
    run_all(app, window)
    assert [r[0] for r in rows(db_path, "SELECT outcome FROM verification_results")] == ["CHANGED"] * 3
    assert full_dump(db_path, ["registered_files", "baselines"]) == before


def test_user_files_are_never_modified(app, window, store, tmp_path, hasher):
    lib = abc_set(store, tmp_path, with_baseline=(True, False, True))
    lib["a.bin"][1].chmod(0o444)
    try:
        before = snapshot([p for _, p in lib.values()])
        run_all(app, window)
        assert snapshot([p for _, p in lib.values()]) == before
        assert sorted(p.name for p in (tmp_path / "lib").iterdir()) == ["a.bin", "b.bin", "c.bin"]
    finally:
        lib["a.bin"][1].chmod(0o666)


# -- progress and state -------------------------------------------------------------------------------------------------------


def test_progress_and_buttons_during_a_run(app, window, store, tmp_path, hasher):
    abc_set(store, tmp_path)
    window.refresh_list()
    hasher.block("b.bin")
    seen = []
    window.verify_all_registered()
    window._verifier.progress.connect(lambda done, total, name: seen.append((done, total, name)))
    pump_until(app, lambda: hasher.started["b.bin"].is_set())
    assert seen[-1] == (1, 3, "b.bin")  # one file done of three; b.bin is the one being read
    assert window._progress.value() == 33 and "Verifying file 2 of 3: b.bin" in window._status.text()
    assert window._cancel_button.isEnabled() and not window._list.isEnabled()
    for button in (window._list_verify_button, window._list_verify_selected_button, window._list_verify_all_button,
                   window._select_button, window._discover_button):
        assert not button.isEnabled()
    assert rows_by_name(window)["a.bin"][0].startswith("MATCH")  # already stored, and shown from the database
    assert rows_by_name(window)["b.bin"] == ("Verification in progress…", "None yet")  # known in memory; not stored
    assert rows_by_name(window)["c.bin"][0] == "Verification in progress…"
    hasher.release("b.bin")
    wait_run(app, window)
    assert window._list.isEnabled() and window._list_verify_all_button.isEnabled()
    assert [s[2] for s in seen if s[2]] == ["a.bin", "b.bin", "c.bin"]
    assert seen[-1] == (3, 3, "")


def test_selection_buttons_follow_the_selection(app, window, store, tmp_path):
    abc_set(store, tmp_path, with_baseline=(True, False, True))
    window.refresh_list()
    select_names(window, "a.bin")
    assert window._list_verify_button.isEnabled() and window._list_verify_selected_button.isEnabled()
    select_names(window, "a.bin", "c.bin")  # several rows: single-file actions need exactly one
    assert not window._list_verify_button.isEnabled() and not window._list_baseline_button.isEnabled()
    assert window._list_verify_selected_button.isEnabled() and window._list.selected_record() is None
    select_names(window, "b.bin")
    assert window._list_baseline_button.isEnabled()  # exactly one, and it has no baseline


# -- cancellation boundaries ------------------------------------------------------------------------------------------------


def test_cancel_before_the_first_file_starts(app, window, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path)
    window.refresh_list()
    window.verify_all_registered()
    window._cancel_hashing()  # before the event loop has started the first file
    wait_run(app, window)
    assert hasher.calls == []  # nothing was read
    assert history_counts(db_path) == (1, 3, 0, 1)
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("cancelled",)]
    assert all(c3.startswith("Cancelled, no result") for c3, _ in rows_by_name(window).values())
    assert "Verification run cancelled: 0 of 3" in window._status.text() and "3 not processed" in window._status.text()
    check_integrity(db_path)


def test_cancel_between_files_keeps_saved_results_and_starts_no_new_file(app, window, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path)
    window.refresh_list()
    first_id = store.get_by_path(tmp_path / "lib" / "a.bin").id
    window.verify_all_registered()
    window._verifier.file_saved.connect(lambda fid: window._cancel_hashing() if fid == first_id else None)
    wait_run(app, window)
    assert hasher.calls == ["a.bin"]  # b and c never started
    assert history_counts(db_path) == (1, 3, 1, 1)
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("cancelled",)]
    states = rows_by_name(window)
    assert states["a.bin"][0].startswith("MATCH, recorded ")  # the committed result survived the cancellation
    assert states["b.bin"][0].startswith("Cancelled, no result") and states["c.bin"][0].startswith("Cancelled, no result")
    assert "1 of 3 files have a saved result" in window._status.text() and "2 not processed" in window._status.text()
    check_integrity(db_path)


def test_cancel_during_a_hash_does_not_record_that_file(app, window, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path)
    window.refresh_list()
    hasher.block("b.bin")
    window.verify_all_registered()
    pump_until(app, lambda: hasher.started["b.bin"].is_set())
    window._cancel_hashing()  # a.bin is saved; b.bin is being read
    wait_run(app, window)
    assert hasher.calls == ["a.bin", "b.bin"]
    assert history_counts(db_path) == (1, 3, 1, 1)
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("cancelled",)]
    states = rows_by_name(window)
    assert states["a.bin"][0].startswith("MATCH") and states["b.bin"][0].startswith("Cancelled, no result")
    check_integrity(db_path)


def test_cancel_after_a_hash_finished_but_before_its_result_is_saved_saves_nothing_for_it(app, window, store, db_path, tmp_path, hasher):
    """The decision point: the cancel flag is checked immediately before the transaction."""
    abc_set(store, tmp_path)
    window.refresh_list()
    hasher.block("b.bin")
    emitted = threading.Event()
    window.verify_all_registered()
    pump_until(app, lambda: hasher.started["b.bin"].is_set())
    worker = window._verifier._worker
    worker.succeeded.connect(lambda result: emitted.set(), Qt.ConnectionType.DirectConnection)
    hasher.release("b.bin")  # the hash completes (no cancel was requested yet)...
    assert emitted.wait(10)  # ...its result is queued for the GUI thread, which has not processed it
    assert history_counts(db_path) == (1, 3, 1, 0)
    window._cancel_hashing()  # Cancel arrives in exactly that window
    wait_run(app, window)
    assert history_counts(db_path) == (1, 3, 1, 1)  # b's result was NOT saved
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("cancelled",)]
    assert rows_by_name(window)["b.bin"][0].startswith("Cancelled, no result")
    assert hasher.calls == ["a.bin", "b.bin"]
    check_integrity(db_path)


def test_a_cancel_after_the_last_result_changes_nothing(app, window, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path)
    run_all(app, window)
    before = full_dump(db_path)
    window._cancel_hashing()  # nothing is running
    app.processEvents()
    assert full_dump(db_path) == before
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("completed",)]


def test_a_run_whose_last_file_was_cancelled_is_not_completed(app, window, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path)
    window.refresh_list()
    hasher.block("c.bin")
    window.verify_all_registered()
    pump_until(app, lambda: hasher.started["c.bin"].is_set())
    window._cancel_hashing()
    wait_run(app, window)
    assert history_counts(db_path) == (1, 3, 2, 1) and rows(db_path, "SELECT state FROM verification_run_ends") == [("cancelled",)]


# -- window closure ---------------------------------------------------------------------------------------------------------


def test_closing_during_a_hash_ends_the_run_as_cancelled_and_keeps_saved_results(app, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path)
    w = MainWindow(store=store)
    w.show()
    hasher.block("b.bin")
    w.verify_all_registered()
    pump_until(app, lambda: hasher.started["b.bin"].is_set())
    w.close()
    assert w._verifier is None
    assert history_counts(db_path) == (1, 3, 1, 1)  # a.bin kept; b.bin not recorded; c.bin never started
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("cancelled",)]
    assert hasher.calls == ["a.bin", "b.bin"]
    app.processEvents()
    assert history_counts(db_path) == (1, 3, 1, 1)  # nothing arrives afterwards
    check_integrity(db_path)


def test_closing_between_files_ends_the_run_as_cancelled(app, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path)
    w = MainWindow(store=store)
    w.show()
    first_id = store.get_by_path(tmp_path / "lib" / "a.bin").id
    w.verify_all_registered()
    w._verifier.file_saved.connect(lambda fid: w.close() if fid == first_id else None)
    pump_until(app, lambda: rows(db_path, "SELECT count(*) FROM verification_run_ends") == [(1,)])
    app.processEvents()
    assert hasher.calls == ["a.bin"]
    assert history_counts(db_path) == (1, 3, 1, 1)
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("cancelled",)]
    check_integrity(db_path)


def test_closing_after_a_hash_finished_but_before_it_was_saved_discards_it(app, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path)
    w = MainWindow(store=store)
    w.show()
    hasher.block("b.bin")
    emitted = threading.Event()
    w.verify_all_registered()
    pump_until(app, lambda: hasher.started["b.bin"].is_set())
    w._verifier._worker.succeeded.connect(lambda result: emitted.set(), Qt.ConnectionType.DirectConnection)
    hasher.release("b.bin")
    assert emitted.wait(10)
    w.close()  # the hash completed; its result must not be saved
    assert history_counts(db_path) == (1, 3, 1, 1)
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("cancelled",)]
    app.processEvents()
    assert history_counts(db_path) == (1, 3, 1, 1)
    check_integrity(db_path)


def test_if_the_cancel_cannot_be_written_on_close_the_run_stays_unclassified(app, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path)
    w = MainWindow(store=store)
    w.show()
    hasher.block("a.bin")
    w.verify_all_registered()
    pump_until(app, lambda: hasher.started["a.bin"].is_set())
    log = StatementLog(store)

    def fail():
        raise sqlite3.OperationalError("database is locked")

    log.before["INSERT INTO verification_run_ends"] = fail
    w.close()  # must not raise
    log.restore()
    assert history_counts(db_path) == (1, 3, 0, 0)
    check_integrity(db_path)
    assert open_runs(db_path) == [1]  # a valid unfinished run, never inferred to be interrupted


# -- storage failures ------------------------------------------------------------------------------------------------------


def test_a_run_that_cannot_start_hashes_nothing(app, window, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path)
    window.refresh_list()
    log = StatementLog(store)

    def fail():
        raise sqlite3.OperationalError("database is locked")

    log.before["INSERT INTO verification_runs"] = fail
    window.verify_all_registered()
    log.restore()
    assert window._verifier is None and hasher.calls == []
    assert "Verification did not start" in window._status.text() and "No file was read" in window._status.text()
    assert history_counts(db_path) == (0, 0, 0, 0)


def test_a_start_that_committed_before_raising_hashes_nothing_and_leaves_a_valid_open_run(app, window, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path)
    window.refresh_list()
    log = StatementLog(store)

    def lose():
        raise sqlite3.OperationalError("connection lost")

    log.after["COMMIT"] = lose
    window.verify_all_registered()
    log.restore()
    assert window._verifier is None and hasher.calls == []
    assert "A record of this run may exist" in window._status.text() and "No completion recorded" in window._status.text()
    assert history_counts(db_path) == (1, 3, 0, 0)
    check_integrity(db_path)
    assert all(c3.startswith("No completion recorded") for c3, _ in rows_by_name(window).values())


def fail_nth_result_insert(store, n, statement="INSERT INTO verification_results"):
    log = StatementLog(store)
    count = {"n": 0}

    def hook():
        count["n"] += 1
        if count["n"] == n:
            raise sqlite3.OperationalError("disk is full")

    log.before[statement] = hook
    return log


def test_a_result_that_cannot_be_saved_aborts_the_run_and_is_never_shown_as_saved(app, window, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path)
    window.refresh_list()
    log = fail_nth_result_insert(store, 2)  # b.bin's result
    window.verify_all_registered()
    wait_run(app, window)
    log.restore()
    assert hasher.calls == ["a.bin", "b.bin"]  # c.bin was never started
    assert history_counts(db_path) == (1, 3, 1, 1)
    assert rows(db_path, "SELECT state, reason FROM verification_run_ends") == [("aborted", "result_not_saved")]
    text = window._status.text()
    assert "Verification run stopped: 1 of 3 files have a saved result" in text and "2 not processed" in text
    assert "WARNING" in text and "b.bin" in text and "calculated as MATCH but its result is NOT saved" in text
    states = rows_by_name(window)
    assert states["a.bin"][0].startswith("MATCH, recorded ")
    assert states["b.bin"][0].startswith("Aborted, no result") and states["c.bin"][0].startswith("Aborted, no result")
    assert not any("MATCH" in states[n][0] for n in ("b.bin", "c.bin"))  # the unsaved MATCH is nowhere in the list
    check_integrity(db_path)


def test_a_failure_saving_the_last_result_leaves_the_run_aborted_not_completed(app, window, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path)
    window.refresh_list()
    log = fail_nth_result_insert(store, 3)
    window.verify_all_registered()
    wait_run(app, window)
    log.restore()
    assert history_counts(db_path) == (1, 3, 2, 1)
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("aborted",)]
    assert "Verification run stopped" in window._status.text() and "Verification run completed" not in window._status.text()
    check_integrity(db_path)


def test_a_commit_failure_before_the_commit_aborts_and_saves_nothing_for_that_file(app, window, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path)
    window.refresh_list()
    log = StatementLog(store)
    commits = {"n": 0}

    def hook():
        commits["n"] += 1
        if commits["n"] == 3:  # 1 = the start, 2 = a.bin's result, 3 = b.bin's result
            raise sqlite3.OperationalError("disk I/O error")

    log.before["COMMIT"] = hook
    window.verify_all_registered()
    wait_run(app, window)
    log.restore()
    assert history_counts(db_path) == (1, 3, 1, 1)
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("aborted",)]
    assert "NOT saved" in window._status.text()
    check_integrity(db_path)


def test_a_commit_failure_after_the_commit_is_reconciled_as_saved_and_the_run_carries_on(app, window, store, db_path, tmp_path, hasher):
    """The exception strikes after COMMIT succeeded: the database holds the result, so the run must continue."""
    abc_set(store, tmp_path)
    window.refresh_list()
    log = StatementLog(store)
    commits = {"n": 0}

    def hook():
        commits["n"] += 1
        if commits["n"] == 3:  # b.bin's result has just been committed
            raise sqlite3.OperationalError("connection lost")

    log.after["COMMIT"] = hook
    window.verify_all_registered()
    wait_run(app, window)
    log.restore()
    assert hasher.calls == ["a.bin", "b.bin", "c.bin"]  # nothing stopped
    assert history_counts(db_path) == (1, 3, 3, 1)
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("completed",)]
    assert "WARNING" not in window._status.text() and "NOT saved" not in window._status.text()
    assert "3 of 3 files have a saved result" in window._status.text()
    check_integrity(db_path)


def test_a_failed_save_with_an_unreadable_database_is_reported_as_unknown(app, window, store, db_path, tmp_path, hasher, monkeypatch):
    abc_set(store, tmp_path)
    window.refresh_list()
    log = fail_nth_result_insert(store, 1)
    monkeypatch.setattr(store, "find_result", lambda run: (_ for _ in ()).throw(StorageError("cannot read")))
    window.verify_all_registered()
    wait_run(app, window)
    log.restore()
    text = window._status.text()
    assert "not known" in text and "Verification run stopped" in text
    assert rows(db_path, "SELECT state, reason FROM verification_run_ends") == [("aborted", "result_save_unconfirmed")]
    assert history_counts(db_path)[2] == 0


def test_if_even_the_aborted_end_cannot_be_written_the_run_shows_no_completion_recorded(app, window, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path)
    window.refresh_list()
    log = fail_nth_result_insert(store, 1)
    ends = StatementLog  # noqa: F841 - documentation: the same connection wrapper is reused below

    def fail_end():
        raise sqlite3.OperationalError("disk is full")

    log.before["INSERT INTO verification_run_ends"] = fail_end
    window.verify_all_registered()
    wait_run(app, window)
    log.restore()
    assert "could not be recorded" in window._status.text() and "No completion recorded" in window._status.text()
    assert history_counts(db_path) == (1, 3, 0, 0)
    check_integrity(db_path)
    assert open_runs(db_path) == [1]
    assert all(c3.startswith("No completion recorded") for c3, _ in rows_by_name(window).values())


def test_a_cancel_that_cannot_be_recorded_is_reported(app, window, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path)
    window.refresh_list()
    window.verify_all_registered()
    log = StatementLog(store)

    def fail():
        raise sqlite3.OperationalError("database is locked")

    log.before["INSERT INTO verification_run_ends"] = fail
    window._cancel_hashing()
    wait_run(app, window)
    log.restore()
    assert "The end of the run could not be recorded" in window._status.text()
    assert history_counts(db_path) == (1, 3, 0, 0)
    check_integrity(db_path)


# -- history display and regressions ------------------------------------------------------------------------------------------


def test_an_older_single_file_match_is_never_shown_as_the_latest_attempt_of_a_cancelled_run(app, window, store, db_path, tmp_path, hasher):
    lib = abc_set(store, tmp_path)
    window.refresh_list()
    window.select_path(str(lib["a.bin"][1]))
    window.verify_selected()  # the existing single-file workflow
    pump_until(app, lambda: window._thread is None)
    assert rows(db_path, "SELECT scope FROM verification_runs") == [("single_file",)]
    earlier = rows_by_name(window)["a.bin"]
    assert earlier[0].startswith("MATCH, recorded ")
    window.verify_all_registered()
    window._cancel_hashing()  # cancelled before any file starts
    wait_run(app, window)
    now = rows_by_name(window)["a.bin"]
    assert now[0].startswith("Cancelled, no result")  # the newest attempt is what it was
    assert now[1] == earlier[1] + ", older than the latest attempt"
    assert rows(db_path, "SELECT scope FROM verification_runs ORDER BY id") == [("single_file",), ("multi_file",)]


def test_a_completed_run_replaces_older_attempts_as_the_latest(app, window, store, db_path, tmp_path, hasher):
    lib = abc_set(store, tmp_path)
    window.refresh_list()
    lib["a.bin"][1].write_bytes(b"changed now")
    window.verify_all_registered()
    window._cancel_hashing()
    wait_run(app, window)
    run_all(app, window)
    states = rows_by_name(window)
    assert states["a.bin"][0].startswith("CHANGED, recorded ")
    assert "older than" not in states["a.bin"][1] and states["a.bin"][1].startswith("CHANGED, recorded ")
    assert states["b.bin"][0].startswith("MATCH, recorded ")
    check_integrity(db_path)


def test_every_affected_file_has_a_consistent_latest_attempt_and_definitive_result(app, window, store, db_path, tmp_path, hasher):
    lib = abc_set(store, tmp_path)
    window.refresh_list()
    run_all(app, window)  # all three MATCH
    lib["b.bin"][1].write_bytes(b"x")
    hasher.block("c.bin")
    window.verify_all_registered()
    pump_until(app, lambda: hasher.started["c.bin"].is_set())
    window._cancel_hashing()
    wait_run(app, window)
    overview = store.verification_overview()
    a, b, c = (overview[lib[n][0].id] for n in ("a.bin", "b.bin", "c.bin"))
    assert (a.attempt_state, b.attempt_state, c.attempt_state) == ("MATCH", "CHANGED", "CANCELLED")
    assert a.definitive_is_latest_attempt and b.definitive_is_latest_attempt and not c.definitive_is_latest_attempt
    assert c.definitive.outcome == "MATCH" and c.definitive.run_id < c.attempt_run_id
    states = rows_by_name(window)
    assert states["c.bin"][1].endswith("older than the latest attempt") and "older than" not in states["a.bin"][1]
    check_integrity(db_path)


def test_the_single_file_workflow_is_unchanged(app, window, store, db_path, tmp_path, hasher):
    lib = abc_set(store, tmp_path)
    window.refresh_list()
    select_names(window, "a.bin")
    window.verify_list_selection()
    pump_until(app, lambda: window._thread is None)
    assert history_counts(db_path) == (1, 1, 1, 1) and rows(db_path, "SELECT scope FROM verification_runs") == [("single_file",)]
    assert "Saved to the verification history" in window._status.text()
    assert window._verifier is None


# -- the runner itself --------------------------------------------------------------------------------------------------------


def test_a_runner_needs_a_recorded_run(store, tmp_path):
    lib = abc_set(store, tmp_path, with_baseline=(False, False, False))
    nothing = store.begin_multi_verification([r[0].id for r in lib.values()])
    with pytest.raises(ValueError):
        VerificationRunner(store, nothing, lambda path: None)


def test_runner_summary_wording_never_calls_an_unsaved_result_saved():
    summary = RunSummary(run_id=1, total=3, state="aborted", reason="the result for x could not be saved (disk full).")
    from hash_helper.multi_verify import FileVerification

    summary.results = [
        FileVerification(1, "a", "MATCH", True),
        FileVerification(2, "b", "CHANGED", False),
    ]
    summary.not_processed = 2
    text = summary.text()
    assert "1 of 3 files have a saved result (1 MATCH, 0 CHANGED" in text  # the unsaved CHANGED is not counted
    assert "b was calculated as CHANGED but its result is NOT saved" in text


# -- the cancellation rule, both orderings -----------------------------------------------------------------------------------
#
# 1. Cancel before result persistence begins: cancellation wins and the unsaved result is discarded
#    (test_cancel_after_a_hash_finished_but_before_its_result_is_saved_saves_nothing_for_it and
#     test_closing_after_a_hash_finished_but_before_it_was_saved_discards_it, above).
# 2. Once persistence has begun: that transaction finishes, cancellation (or closing) only prevents further
#    files, and results already committed are never rolled back. Persistence is one synchronous transaction on the
#    GUI thread, so Cancel or close cannot normally land inside it; these tests force that ordering with hooks.


def do_on_nth(store, statement, n, action, when="before"):
    """Run ``action`` at the n-th execution of a statement prefix (before or after the real statement)."""
    log = StatementLog(store)
    count = {"n": 0}

    def hook():
        count["n"] += 1
        if count["n"] == n:
            action()

    getattr(log, when)[statement] = hook
    return log


def test_a_cancel_during_a_result_transaction_lets_it_finish_and_stops_further_files(app, window, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path)
    window.refresh_list()
    log = do_on_nth(store, "INSERT INTO verification_results", 2, window._cancel_hashing)  # while b.bin is being saved
    window.verify_all_registered()
    wait_run(app, window)
    log.restore()
    assert hasher.calls == ["a.bin", "b.bin"]  # c.bin never started
    assert history_counts(db_path) == (1, 3, 2, 1)  # b's transaction finished and stands; a's was never rolled back
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("cancelled",)]
    states = rows_by_name(window)
    assert states["a.bin"][0].startswith("MATCH, recorded ") and states["b.bin"][0].startswith("MATCH, recorded ")
    assert states["c.bin"][0].startswith("Cancelled, no result")
    assert "2 of 3 files have a saved result" in window._status.text() and "1 not processed" in window._status.text()
    check_integrity(db_path)


def test_a_cancel_during_the_last_result_transaction_changes_nothing(app, window, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path)
    window.refresh_list()
    log = do_on_nth(store, "INSERT INTO verification_results", 3, window._cancel_hashing)  # the last file
    window.verify_all_registered()
    wait_run(app, window)
    log.restore()
    assert history_counts(db_path) == (1, 3, 3, 1)
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("completed",)]  # the last result completed the run
    assert "Verification run completed: 3 of 3" in window._status.text()
    check_integrity(db_path)


def test_a_failed_save_after_a_cancel_aborts_the_run_and_keeps_earlier_results(app, window, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path)
    window.refresh_list()
    count = {"n": 0}

    def cancel_then_fail():
        count["n"] += 1
        if count["n"] == 2:
            window._cancel_hashing()
            raise sqlite3.OperationalError("disk is full")

    log = StatementLog(store)
    log.before["INSERT INTO verification_results"] = cancel_then_fail
    window.verify_all_registered()
    wait_run(app, window)
    log.restore()
    assert history_counts(db_path) == (1, 3, 1, 1)  # a.bin survives; b.bin was not saved
    assert rows(db_path, "SELECT state, reason FROM verification_run_ends") == [("aborted", "result_not_saved")]
    assert "NOT saved" in window._status.text() and rows_by_name(window)["a.bin"][0].startswith("MATCH, recorded ")
    check_integrity(db_path)


def test_closing_during_a_result_transaction_lets_it_finish_then_ends_the_run_as_cancelled(app, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path)
    w = MainWindow(store=store)
    w.show()
    commits = {"n": 0}

    def close_during_b_commit():
        commits["n"] += 1
        if commits["n"] == 3:  # 1 = the start, 2 = a.bin's result, 3 = b.bin's result (being committed right now)
            w.close()  # re-entrant: closeEvent runs while the transaction is open

    log = StatementLog(store)
    log.before["COMMIT"] = close_during_b_commit
    w.verify_all_registered()
    pump_until(app, lambda: rows(db_path, "SELECT count(*) FROM verification_run_ends") == [(1,)])
    app.processEvents()
    log.restore()
    assert hasher.calls == ["a.bin", "b.bin"]  # c.bin never started
    assert history_counts(db_path) == (1, 3, 2, 1)  # b's transaction finished; nothing was rolled back
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("cancelled",)]
    check_integrity(db_path)


def test_closing_right_after_a_result_committed_ends_the_run_as_cancelled_and_keeps_it(app, store, db_path, tmp_path, hasher):
    abc_set(store, tmp_path)
    w = MainWindow(store=store)
    w.show()
    log = do_on_nth(store, "COMMIT", 3, w.close, when="after")  # b.bin's result has just been committed
    w.verify_all_registered()
    pump_until(app, lambda: rows(db_path, "SELECT count(*) FROM verification_run_ends") == [(1,)])
    app.processEvents()
    log.restore()
    assert hasher.calls == ["a.bin", "b.bin"]
    assert history_counts(db_path) == (1, 3, 2, 1)
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("cancelled",)]
    check_integrity(db_path)


@pytest.mark.parametrize("when, statement", [("before", "COMMIT"), ("after", "COMMIT")], ids=["before-commit", "after-commit"])
def test_closing_during_the_last_result_transaction_leaves_one_consistent_completed_run(app, store, db_path, tmp_path, hasher, when, statement):
    abc_set(store, tmp_path)
    w = MainWindow(store=store)
    w.show()
    log = do_on_nth(store, statement, 4, w.close, when=when)  # 1 = start, 2..4 = the three results; 4 is the last
    w.verify_all_registered()
    pump_until(app, lambda: rows(db_path, "SELECT count(*) FROM verification_run_ends") == [(1,)])
    app.processEvents()
    log.restore()
    assert hasher.calls == ["a.bin", "b.bin", "c.bin"]
    assert history_counts(db_path) == (1, 3, 3, 1)
    assert rows(db_path, "SELECT state FROM verification_run_ends") == [("completed",)]  # no contradictory second end
    check_integrity(db_path)
