"""The one public integrity entry point (batch_support.check_integrity) runs the existing checks AND the history rules.

Violations are planted on disposable databases with a raw connection (foreign keys off, protections dropped where
needed), and each one must be reported through ``check_integrity`` itself. Legitimate unfinished, cancelled and
aborted runs must pass.
"""

import sqlite3

import pytest

import batch_support
from batch_support import check_integrity
from history_support import ABC, HELLO, open_runs
from hash_helper.hashing import hash_file
from hash_helper.storage import END_ABORTED, END_CANCELLED, Store


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "appdata" / "integrity.db"


def build(db_path, tmp_path, runs=()):
    """A database with two registered files, then the requested kinds of run."""
    store = Store.open(db_path)
    files = []
    for name, data in (("a.bin", b"abc"), ("b.bin", b"hello")):
        path = tmp_path / name
        path.write_bytes(data)
        files.append(store.add_registration(hash_file(path)))
    a, b = files
    for kind in runs:
        run = store.begin_verification(a.id, ABC)
        if kind == "match":
            store.record_verification_result(run, "MATCH", current_sha256=ABC, current_size=3)
        elif kind == "incomplete":
            store.record_verification_result(run, "INCOMPLETE", reason="changed")
        elif kind == "cancelled":
            store.end_verification(run, END_CANCELLED)
        elif kind == "aborted":
            store.end_verification(run, END_ABORTED, "result_not_saved")
        # "open": left without an end record
    store.close()
    return a, b


def tamper(db_path, *statements):
    conn = sqlite3.connect(db_path)  # foreign keys OFF: a careless external writer
    try:
        for sql in statements:
            conn.execute(sql)
        conn.commit()
    finally:
        conn.close()


def test_a_database_with_no_history_passes(db_path, tmp_path):
    build(db_path, tmp_path)
    check_integrity(db_path)


def test_legitimate_completed_unfinished_cancelled_and_aborted_runs_all_pass(db_path, tmp_path):
    build(db_path, tmp_path, runs=("match", "incomplete", "cancelled", "aborted", "open", "open"))
    check_integrity(db_path)  # nothing raised
    assert open_runs(db_path) == [5, 6]  # the unfinished runs are valid and simply reported


def test_the_entry_point_runs_the_history_rules(db_path, tmp_path, monkeypatch):
    build(db_path, tmp_path, runs=("match",))
    calls = []
    real = batch_support.check_history_rules
    monkeypatch.setattr(batch_support, "check_history_rules", lambda path: (calls.append(path), real(path)))
    check_integrity(db_path)
    assert calls == [db_path]


# existing checks still fire through the entry point

def test_an_orphaned_baseline_is_still_reported(db_path, tmp_path):
    build(db_path, tmp_path)
    tamper(db_path, "INSERT INTO baselines VALUES (99, 77, 'SHA-256', '" + "1" * 64 + "', 3, 't', 'initial_registration')")
    with pytest.raises(AssertionError):
        check_integrity(db_path)


def test_a_file_with_two_baselines_is_still_reported(db_path, tmp_path):
    a, _ = build(db_path, tmp_path)
    tamper(
        db_path,
        "DROP TRIGGER baselines_no_replace",
        "DROP INDEX baselines_one_initial_per_file",
        f"INSERT INTO baselines VALUES (99, {a.id}, 'SHA-256', '{'1' * 64}', 3, 't', 'explicit_later_creation')",
    )
    with pytest.raises(AssertionError, match="a file with two baselines"):
        check_integrity(db_path)


# the new relationships and constraints are checked through the same entry point

def test_a_foreign_key_orphan_in_the_history_is_reported(db_path, tmp_path):
    a, _ = build(db_path, tmp_path, runs=("match",))
    tamper(db_path, f"INSERT INTO verification_run_targets VALUES (999, {a.id}, 1)")  # no such run
    with pytest.raises(AssertionError):
        check_integrity(db_path)


def test_a_target_that_checks_another_files_baseline_is_reported(db_path, tmp_path):
    a, b = build(db_path, tmp_path, runs=("open",))
    tamper(db_path, "DROP TRIGGER verification_run_targets_no_update",
           f"UPDATE verification_run_targets SET baseline_id = (SELECT id FROM baselines WHERE file_id = {b.id})")
    with pytest.raises(AssertionError):  # the composite foreign key to baselines(id, file_id)
        check_integrity(db_path)


def test_a_run_without_targets_is_reported(db_path, tmp_path):
    build(db_path, tmp_path)
    tamper(db_path, "INSERT INTO verification_runs (scope, started_at) VALUES ('single_file', 't')")
    with pytest.raises(AssertionError, match="a run without targets"):
        check_integrity(db_path)


def test_a_completed_run_with_a_target_lacking_a_result_is_reported(db_path, tmp_path):
    build(db_path, tmp_path, runs=("open",))
    tamper(db_path, "DROP TRIGGER verification_run_ends_completed_needs_results",
           "INSERT INTO verification_run_ends (run_id, state, ended_at) VALUES (1, 'completed', 't')")
    with pytest.raises(AssertionError, match="completed run with a target that has no result"):
        check_integrity(db_path)


def test_a_match_that_disagrees_with_its_baseline_is_reported(db_path, tmp_path):
    a, _ = build(db_path, tmp_path, runs=("open",))
    tamper(
        db_path,
        "DROP TRIGGER verification_results_consistent",
        "INSERT INTO verification_results (run_id, file_id, baseline_id, outcome, current_sha256, current_size, checked_at) "
        f"VALUES (1, {a.id}, (SELECT baseline_id FROM verification_run_targets), 'MATCH', '{HELLO}', 3, 't')",
    )
    with pytest.raises(AssertionError, match="disagrees with its baseline"):
        check_integrity(db_path)


def test_a_changed_that_equals_its_baseline_is_reported(db_path, tmp_path):
    a, _ = build(db_path, tmp_path, runs=("open",))
    tamper(
        db_path,
        "DROP TRIGGER verification_results_consistent",
        "INSERT INTO verification_results (run_id, file_id, baseline_id, outcome, current_sha256, current_size, checked_at) "
        f"VALUES (1, {a.id}, (SELECT baseline_id FROM verification_run_targets), 'CHANGED', '{ABC}', 3, 't')",
    )
    with pytest.raises(AssertionError, match="disagrees with its baseline"):
        check_integrity(db_path)
