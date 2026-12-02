"""Verification history (schema 4): schema rules, migration from 3, and the Store API.

Synthetic files and disposable databases only.
"""

import sqlite3

import pytest

from batch_support import check_integrity
from history_support import (
    ABC,
    HELLO,
    HISTORY_TABLES,
    build_v3_database,
    full_dump,
    history_counts,
    open_runs,
    rows,
)
from hash_helper import storage
from hash_helper.hashing import hash_file
from hash_helper.storage import (
    ATTEMPT_ABORTED,
    ATTEMPT_CANCELLED,
    ATTEMPT_NO_COMPLETION,
    END_ABORTED,
    END_CANCELLED,
    NoBaselineError,
    NotRegisteredError,
    StorageError,
    Store,
)

UNIQUE_OTHER = "0" * 64  # a hash that is neither ABC nor HELLO


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "appdata" / "history.db"


@pytest.fixture
def store(db_path):
    s = Store.open(db_path)
    yield s
    s.close()


def register(store, tmp_path, name="a.bin", data=b"abc"):
    path = tmp_path / name
    path.write_bytes(data)
    return store.add_registration(hash_file(path))


def unbaselined(store, tmp_path, name="nb.bin"):
    path = tmp_path / name
    path.write_bytes(b"abc")
    return store.add_registration_without_baseline(path, 3)


def raw(store):
    """The store's connection, with foreign keys on (as in the application)."""
    return store._conn


# -- schema ---------------------------------------------------------------------------------------------------------


def test_fresh_database_has_exactly_four_new_history_tables(db_path, store):
    tables = {r[0] for r in rows(db_path, "SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert tables == {"registered_files", "baselines", *HISTORY_TABLES, "activity_log"}  # the activity log arrived in schema 5
    assert len(HISTORY_TABLES) == 4
    assert rows(db_path, "PRAGMA user_version") == [(7,)]


def test_foreign_keys_are_enforced_on_the_application_connection(store):
    assert raw(store).execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_target_columns_are_not_null(store, tmp_path):
    f = register(store, tmp_path)
    conn = raw(store)
    run = conn.execute("INSERT INTO verification_runs (scope, started_at) VALUES ('single_file', 't')").lastrowid
    info = {r[1]: r[3] for r in conn.execute("PRAGMA table_info(verification_run_targets)")}
    assert info["run_id"] == info["file_id"] == info["baseline_id"] == 1  # notnull flags
    for values in ((run, None, 1), (run, f.id, None), (None, f.id, 1)):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute("INSERT INTO verification_run_targets (run_id, file_id, baseline_id) VALUES (?,?,?)", values)


def test_target_has_a_direct_foreign_key_to_the_registered_file(store, tmp_path):
    register(store, tmp_path)
    conn = raw(store)
    run = conn.execute("INSERT INTO verification_runs (scope, started_at) VALUES ('single_file', 't')").lastrowid
    with pytest.raises(sqlite3.IntegrityError):  # file 99 does not exist
        conn.execute("INSERT INTO verification_run_targets (run_id, file_id, baseline_id) VALUES (?, 99, 1)", (run,))
    targets = {r[2]: r[3] for r in conn.execute("PRAGMA foreign_key_list(verification_run_targets)")}
    assert targets["registered_files"] == "file_id"  # declared directly, beside the composite baseline key


def test_target_cannot_use_another_files_baseline(store, tmp_path):
    a = register(store, tmp_path, "a.bin", b"abc")
    b = register(store, tmp_path, "b.bin", b"hello")
    conn = raw(store)
    base_a = conn.execute("SELECT id FROM baselines WHERE file_id = ?", (a.id,)).fetchone()[0]
    base_b = conn.execute("SELECT id FROM baselines WHERE file_id = ?", (b.id,)).fetchone()[0]
    run = conn.execute("INSERT INTO verification_runs (scope, started_at) VALUES ('single_file', 't')").lastrowid
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO verification_run_targets VALUES (?,?,?)", (run, a.id, base_b))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO verification_run_targets VALUES (?,?,?)", (run, b.id, base_a))
    conn.execute("INSERT INTO verification_run_targets VALUES (?,?,?)", (run, a.id, base_a))  # its own: accepted


def test_result_must_match_its_target_including_the_baseline(store, tmp_path):
    a = register(store, tmp_path, "a.bin", b"abc")
    b = register(store, tmp_path, "b.bin", b"hello")
    run = store.begin_verification(a.id, ABC)
    other = store.begin_verification(b.id, HELLO)
    conn = raw(store)
    insert = (
        "INSERT INTO verification_results (run_id, file_id, baseline_id, outcome, current_sha256, current_size, "
        "checked_at) VALUES (?,?,?,?,?,?,'t')"
    )
    with pytest.raises(sqlite3.IntegrityError):  # the other file's baseline
        conn.execute(insert, (run.run_id, a.id, other.baseline_id, "MATCH", ABC, 3))
    with pytest.raises(sqlite3.IntegrityError):  # a file that is not a target of this run
        conn.execute(insert, (run.run_id, b.id, other.baseline_id, "MATCH", HELLO, 5))
    with pytest.raises(sqlite3.IntegrityError):  # no such run
        conn.execute(insert, (999, a.id, run.baseline_id, "MATCH", ABC, 3))
    assert history_counts_of(store) == (2, 2, 0, 0)


def history_counts_of(store):
    return tuple(raw(store).execute(f"SELECT count(*) FROM {t}").fetchone()[0] for t in HISTORY_TABLES)


def test_match_and_changed_must_agree_with_the_baseline_that_was_checked(store, tmp_path):
    f = register(store, tmp_path)
    conn = raw(store)
    insert = (
        "INSERT INTO verification_results (run_id, file_id, baseline_id, outcome, current_sha256, current_size, "
        "checked_at) VALUES (?,?,?,?,?,?,'t')"
    )
    run = store.begin_verification(f.id, ABC)
    for outcome, sha in (("MATCH", UNIQUE_OTHER), ("CHANGED", ABC), ("MATCH", None), ("MATCH", "ABC")):
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, (run.run_id, f.id, run.baseline_id, outcome, sha, 3))
    for outcome in ("MISSING", "INACCESSIBLE", "INCOMPLETE"):  # these carry no hash and no size
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(insert, (run.run_id, f.id, run.baseline_id, outcome, ABC, 3))
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute(insert, (run.run_id, f.id, run.baseline_id, "BOGUS", None, None))
    assert history_counts_of(store)[2] == 0
    conn.execute(insert, (run.run_id, f.id, run.baseline_id, "CHANGED", UNIQUE_OTHER, 9))  # a real CHANGED is accepted


@pytest.mark.parametrize("table", HISTORY_TABLES)
def test_history_rows_can_never_be_updated_or_deleted(store, tmp_path, table):
    f = register(store, tmp_path)
    run = store.begin_verification(f.id, ABC)
    store.record_verification_result(run, "MATCH", current_sha256=ABC, current_size=3)
    conn = raw(store)
    with pytest.raises(sqlite3.DatabaseError, match="cannot be changed"):
        conn.execute(f"UPDATE {table} SET rowid = rowid")
    with pytest.raises(sqlite3.DatabaseError, match="cannot be deleted"):
        conn.execute(f"DELETE FROM {table}")
    assert history_counts_of(store) == (1, 1, 1, 1)


def test_an_end_is_final(store, tmp_path):
    a = register(store, tmp_path)
    run = store.begin_verification(a.id, ABC)
    store.end_verification(run, END_CANCELLED)
    conn = raw(store)
    with pytest.raises(sqlite3.IntegrityError):  # a second end
        conn.execute("INSERT INTO verification_run_ends (run_id, state, ended_at) VALUES (?, 'aborted', 't')", (run.run_id,))
    with pytest.raises(sqlite3.DatabaseError, match="already ended"):  # a result after the end
        conn.execute(
            "INSERT INTO verification_results (run_id, file_id, baseline_id, outcome, current_sha256, current_size, "
            "checked_at) VALUES (?,?,?,'MATCH',?,3,'t')", (run.run_id, a.id, run.baseline_id, ABC),
        )
    b = register(store, tmp_path, "b.bin", b"hello")
    with pytest.raises(sqlite3.DatabaseError, match="already ended"):  # a target after the end
        conn.execute(
            "INSERT INTO verification_run_targets VALUES (?, ?, (SELECT id FROM baselines WHERE file_id = ?))",
            (run.run_id, b.id, b.id),
        )
    with pytest.raises(StorageError):
        store.record_verification_result(run, "MATCH", current_sha256=ABC, current_size=3)  # the API refuses too
    assert history_counts_of(store) == (1, 1, 0, 1)


def test_completed_means_processed_not_verified(store, tmp_path):
    """INCOMPLETE is a valid result inside a completed run; a completed end still needs a result for every target."""
    f = register(store, tmp_path)
    conn = raw(store)
    run = store.begin_verification(f.id, ABC)
    with pytest.raises(sqlite3.DatabaseError, match="needs a result for every target"):
        conn.execute("INSERT INTO verification_run_ends (run_id, state, ended_at) VALUES (?, 'completed', 't')", (run.run_id,))
    empty = conn.execute("INSERT INTO verification_runs (scope, started_at) VALUES ('single_file', 't')").lastrowid
    with pytest.raises(sqlite3.DatabaseError, match="needs a result for every target"):  # no targets at all
        conn.execute("INSERT INTO verification_run_ends (run_id, state, ended_at) VALUES (?, 'completed', 't')", (empty,))
    saved = store.record_verification_result(run, "INCOMPLETE", reason="changed", detail="changed while read")
    assert saved.outcome == "INCOMPLETE" and not saved.definitive
    assert rows_of(store, "SELECT state FROM verification_run_ends WHERE run_id = ?", (run.run_id,)) == [("completed",)]


def rows_of(store, sql, params=()):
    return raw(store).execute(sql, params).fetchall()


def test_a_run_can_hold_several_results(store, tmp_path):
    """The schema supports multi-file runs now (the application only creates single-file runs)."""
    a = register(store, tmp_path, "a.bin", b"abc")
    b = register(store, tmp_path, "b.bin", b"hello")
    conn = raw(store)
    run = conn.execute("INSERT INTO verification_runs (scope, started_at) VALUES ('multi_file', 't')").lastrowid
    for f in (a, b):
        conn.execute(
            "INSERT INTO verification_run_targets VALUES (?, ?, (SELECT id FROM baselines WHERE file_id = ?))",
            (run, f.id, f.id),
        )
    for f, sha in ((a, ABC), (b, HELLO)):
        conn.execute(
            "INSERT INTO verification_results (run_id, file_id, baseline_id, outcome, current_sha256, current_size, "
            "checked_at) VALUES (?, ?, (SELECT id FROM baselines WHERE file_id = ?), 'MATCH', ?, 3, 't')",
            (run, f.id, f.id, sha),
        )
    conn.execute("INSERT INTO verification_run_ends (run_id, state, ended_at) VALUES (?, 'completed', 't')", (run,))
    with pytest.raises(sqlite3.IntegrityError):  # one result per file per run
        conn.execute(
            "INSERT INTO verification_results (run_id, file_id, baseline_id, outcome, current_sha256, current_size, "
            "checked_at) VALUES (?, ?, (SELECT id FROM baselines WHERE file_id = ?), 'MATCH', ?, 3, 't')",
            (run, a.id, a.id, ABC),
        )
    assert history_counts_of(store) == (1, 2, 2, 1)
    with pytest.raises(sqlite3.IntegrityError):
        conn.execute("INSERT INTO verification_runs (scope, started_at) VALUES ('bulk', 't')")  # unknown scope


# -- the Store API ---------------------------------------------------------------------------------------------------


def test_begin_records_the_run_and_its_target_before_anything_is_hashed(store, db_path, tmp_path):
    f = register(store, tmp_path)
    run = store.begin_verification(f.id, ABC)
    assert history_counts(db_path) == (1, 1, 0, 0)  # recorded, with no result and no end yet
    assert rows(db_path, "SELECT scope FROM verification_runs") == [("single_file",)]
    assert rows(db_path, "SELECT file_id, baseline_id FROM verification_run_targets") == [(f.id, run.baseline_id)]
    check_integrity(db_path)
    assert open_runs(db_path) == [run.run_id]  # an unfinished run is VALID, not corruption


def test_begin_refuses_without_writing_anything(store, db_path, tmp_path):
    nb = unbaselined(store, tmp_path)
    f = register(store, tmp_path, "a.bin")
    with pytest.raises(NoBaselineError):
        store.begin_verification(nb.id, ABC)
    with pytest.raises(NotRegisteredError):
        store.begin_verification(999, ABC)
    with pytest.raises(StorageError, match="not the one this verification was prepared with"):
        store.begin_verification(f.id, HELLO)
    assert history_counts(db_path) == (0, 0, 0, 0)


def test_begin_failure_means_nothing_is_recorded(store, db_path, tmp_path, monkeypatch):
    f = register(store, tmp_path)
    log = StatementHook(store)
    log.fail_on("INSERT INTO verification_run_targets", sqlite3.OperationalError("disk I/O error"))
    with pytest.raises(StorageError, match="could not be started and the file was not read"):
        store.begin_verification(f.id, ABC)
    log.restore()
    assert history_counts(db_path) == (0, 0, 0, 0)  # the run insert was rolled back with the failed target


class StatementHook:
    """Wraps the store's connection to fail, or run a hook, at exactly one chosen statement."""

    def __init__(self, store):
        self.store, self._real = store, store._conn
        self.fail = {}
        self.after = {}
        store._conn = self

    def fail_on(self, prefix, exc):
        self.fail[prefix] = exc

    def execute(self, sql, *args):
        text = sql.lstrip()
        for prefix, exc in list(self.fail.items()):
            if text.startswith(prefix):
                raise exc
        result = self._real.execute(sql, *args)
        for prefix, hook in list(self.after.items()):
            if text.startswith(prefix):
                hook()
        return result

    def __getattr__(self, name):
        return getattr(self._real, name)

    def restore(self):
        self.store._conn = self._real


def test_result_and_completed_end_are_written_together_or_not_at_all(store, db_path, tmp_path):
    f = register(store, tmp_path)
    run = store.begin_verification(f.id, ABC)
    hook = StatementHook(store)
    hook.fail_on("INSERT INTO verification_run_ends", sqlite3.OperationalError("disk is full"))
    with pytest.raises(StorageError, match="could not be saved"):
        store.record_verification_result(run, "MATCH", current_sha256=ABC, current_size=3)
    hook.restore()
    assert history_counts(db_path) == (1, 1, 0, 0)  # the result insert was rolled back too
    assert store.find_result(run) is None
    saved = store.record_verification_result(run, "MATCH", current_sha256=ABC, current_size=3)
    assert store.find_result(run) == saved and history_counts(db_path) == (1, 1, 1, 1)
    check_integrity(db_path)


def test_end_verification_accepts_only_cancelled_or_aborted(store, tmp_path):
    f = register(store, tmp_path)
    run = store.begin_verification(f.id, ABC)
    with pytest.raises(ValueError):
        store.end_verification(run, "completed")
    store.end_verification(run, END_ABORTED, "result_not_saved")
    assert rows_of(store, "SELECT state, reason FROM verification_run_ends") == [("aborted", "result_not_saved")]
    with pytest.raises(StorageError):  # already ended
        store.end_verification(run, END_CANCELLED)


def test_verification_never_touches_registrations_or_baselines(store, db_path, tmp_path):
    f = register(store, tmp_path)
    before = full_dump(db_path, ["registered_files", "baselines"])
    run = store.begin_verification(f.id, ABC)
    store.record_verification_result(run, "CHANGED", current_sha256=UNIQUE_OTHER, current_size=9)
    assert full_dump(db_path, ["registered_files", "baselines"]) == before


# -- latest attempt / latest recorded result / latest definitive verification ----------------------------------------


def attempt(store, f, outcome, sha=None, size=None, reason=None):
    run = store.begin_verification(f.id, f.baseline_sha256)
    store.record_verification_result(run, outcome, current_sha256=sha, current_size=size, reason=reason)
    return run


def test_no_attempts_means_no_history(store, tmp_path):
    register(store, tmp_path)
    assert store.verification_overview() == {}


def test_a_match_is_the_latest_attempt_when_nothing_newer_exists(store, tmp_path):
    f = register(store, tmp_path)
    attempt(store, f, "MATCH", ABC, 3)
    h = store.verification_overview()[f.id]
    assert h.attempt_state == "MATCH" and h.definitive_is_latest_attempt
    assert h.latest_result == h.definitive and h.definitive.outcome == "MATCH"


@pytest.mark.parametrize(
    "newer, expected",
    [("cancelled", ATTEMPT_CANCELLED), ("aborted", ATTEMPT_ABORTED), ("open", ATTEMPT_NO_COMPLETION), ("incomplete", "INCOMPLETE")],
)
def test_a_newer_attempt_without_a_finding_is_never_hidden_by_an_older_match(store, tmp_path, newer, expected):
    f = register(store, tmp_path)
    attempt(store, f, "MATCH", ABC, 3)
    if newer == "incomplete":
        attempt(store, f, "INCOMPLETE", reason="changed")
    else:
        run = store.begin_verification(f.id, ABC)
        if newer != "open":
            store.end_verification(run, END_CANCELLED if newer == "cancelled" else END_ABORTED)
    h = store.verification_overview()[f.id]
    assert h.attempt_state == expected  # the NEWEST attempt, not the older MATCH
    assert h.definitive.outcome == "MATCH" and not h.definitive_is_latest_attempt
    assert h.attempt_run_id > h.definitive.run_id
    assert h.latest_result.outcome == ("INCOMPLETE" if newer == "incomplete" else "MATCH")


def test_the_three_definitions_differ_after_an_incomplete_attempt(store, tmp_path):
    f = register(store, tmp_path)
    attempt(store, f, "CHANGED", UNIQUE_OTHER, 9)
    attempt(store, f, "INCOMPLETE", reason="unexpected")
    h = store.verification_overview()[f.id]
    assert h.attempt_state == "INCOMPLETE"  # latest attempt
    assert h.latest_result.outcome == "INCOMPLETE"  # latest recorded result (any outcome)
    assert h.definitive.outcome == "CHANGED"  # latest definitive verification


def test_missing_and_inaccessible_are_definitive_but_incomplete_is_not(store, tmp_path):
    f = register(store, tmp_path)
    attempt(store, f, "INCOMPLETE", reason="changed")
    h = store.verification_overview()[f.id]
    assert h.definitive is None and h.latest_result.outcome == "INCOMPLETE"
    attempt(store, f, "MISSING", reason="missing")
    assert store.verification_overview()[f.id].definitive.outcome == "MISSING"
    attempt(store, f, "INACCESSIBLE", reason="inaccessible")
    assert store.verification_overview()[f.id].definitive.outcome == "INACCESSIBLE"


def test_an_aborted_or_cancelled_first_attempt_leaves_no_definitive_result(store, tmp_path):
    f = register(store, tmp_path)
    store.end_verification(store.begin_verification(f.id, ABC), END_CANCELLED)
    h = store.verification_overview()[f.id]
    assert h.attempt_state == ATTEMPT_CANCELLED and h.definitive is None and h.latest_result is None


def test_files_are_independent(store, tmp_path):
    a = register(store, tmp_path, "a.bin", b"abc")
    b = register(store, tmp_path, "b.bin", b"hello")
    attempt(store, a, "MATCH", ABC, 3)
    store.begin_verification(b.id, HELLO)  # b: an open run
    overview = store.verification_overview()
    assert overview[a.id].attempt_state == "MATCH" and overview[b.id].attempt_state == ATTEMPT_NO_COMPLETION


def test_latest_means_the_highest_id_not_the_timestamp(store, db_path, tmp_path):
    f = register(store, tmp_path)
    first = attempt(store, f, "CHANGED", UNIQUE_OTHER, 9)
    second = attempt(store, f, "MATCH", ABC, 3)
    # a clock that went backwards must not reorder history: ids decide
    conn = sqlite3.connect(db_path)
    conn.execute("DROP TRIGGER verification_results_no_update")  # test-only: age the newer row's timestamp
    conn.execute("UPDATE verification_results SET checked_at = '2000-01-01T00:00:00+00:00' WHERE run_id = ?", (second.run_id,))
    conn.commit()
    conn.close()
    h = store.verification_overview()[f.id]
    assert h.attempt_run_id == second.run_id > first.run_id and h.attempt_state == "MATCH"


# -- migration 3 -> 4 ------------------------------------------------------------------------------------------------


@pytest.fixture
def v3_path(tmp_path):
    path = tmp_path / "v3" / "hash_helper.db"
    path.parent.mkdir()
    build_v3_database(path)
    return path


def test_v3_database_migrates_to_v4_preserving_every_record(v3_path):
    before = full_dump(v3_path)
    assert before["version"] == 3
    s = Store.open(v3_path)
    try:
        assert s.migrated_from == 3
    finally:
        s.close()
    after = full_dump(v3_path)
    assert after["version"] == 7  # 3 -> 4 -> 5 -> 6 -> 7
    assert after["rows"]["registered_files"] == before["rows"]["registered_files"]  # registrations
    assert after["rows"]["baselines"] == before["rows"]["baselines"]  # hashes, timestamps, ids and provenance
    assert [b[6] for b in after["rows"]["baselines"]] == ["initial_registration", "initial_registration", "explicit_later_creation"]
    assert all(after["rows"][t] == [] for t in HISTORY_TABLES)  # history starts empty
    # nothing was rebuilt: the existing objects are byte-for-byte the same
    old = {(t, n): sql for t, n, sql in before["objects"]}
    new = {(t, n): sql for t, n, sql in after["objects"]}
    assert all(new[key] == sql for key, sql in old.items())
    assert set(new) - set(old) >= {("table", t) for t in HISTORY_TABLES} | {("index", "baselines_id_file")}
    check_integrity(v3_path)


def test_migrated_and_fresh_databases_have_identical_schemas(v3_path, tmp_path):
    Store.open(v3_path).close()
    Store.open(tmp_path / "fresh.db").close()
    migrated, fresh = full_dump(v3_path)["objects"], full_dump(tmp_path / "fresh.db")["objects"]
    squash = lambda objects: {(t, n): " ".join((sql or "").split()) for t, n, sql in objects}
    new_only = lambda d: {k: v for k, v in d.items() if "verification" in k[1] or k[1] == "baselines_id_file"}
    assert set(squash(migrated)) == set(squash(fresh))
    assert new_only(squash(migrated)) == new_only(squash(fresh))  # the new objects are textually identical


def test_a_migrated_database_works_for_verification_and_keeps_its_protections(v3_path):
    s = Store.open(v3_path)
    try:
        record = s.get_by_path(r"C:\synthetic\a.bin")
        run = s.begin_verification(record.id, ABC)
        s.record_verification_result(run, "MATCH", current_sha256=ABC, current_size=3)
        with pytest.raises(NoBaselineError):  # b.bin was registered without a baseline
            s.begin_verification(2, ABC)
        with pytest.raises(sqlite3.DatabaseError, match="cannot be changed"):
            s._conn.execute("UPDATE baselines SET sha256 = ?", ("f" * 64,))
    finally:
        s.close()
    check_integrity(v3_path)


def test_migration_happens_once_and_a_reopen_changes_nothing(v3_path):
    Store.open(v3_path).close()
    once = full_dump(v3_path)
    again = Store.open(v3_path)
    try:
        assert again.migrated_from is None
    finally:
        again.close()
    assert full_dump(v3_path) == once


def test_a_failure_during_migration_leaves_the_v3_database_unchanged(v3_path, monkeypatch):
    before = full_dump(v3_path)
    broken = storage._VERIFICATION_SCHEMA[:6] + ("CREATE TABLE verification_broken (",)
    monkeypatch.setattr(storage, "_VERIFICATION_SCHEMA", broken)
    with pytest.raises(StorageError):
        Store.open(v3_path)
    assert full_dump(v3_path) == before  # same version, same objects, same rows


@pytest.mark.parametrize("error", [KeyboardInterrupt, RuntimeError])
def test_an_interrupt_after_the_migration_ran_rolls_everything_back(v3_path, monkeypatch, error):
    before = full_dump(v3_path)
    real = storage._MIGRATIONS[3]

    def migrate_then_fail(conn):
        real(conn)
        raise error("stopped after the new tables were created")

    monkeypatch.setitem(storage._MIGRATIONS, 3, migrate_then_fail)
    with pytest.raises(BaseException):
        Store.open(v3_path)
    assert full_dump(v3_path) == before


def test_a_v3_database_that_is_not_the_expected_shape_is_rejected_untouched(v3_path):
    conn = sqlite3.connect(v3_path)
    conn.execute("DROP TRIGGER baselines_no_update")
    conn.commit()
    conn.close()
    before = full_dump(v3_path)
    with pytest.raises(StorageError, match="does not match the expected Hash-Helper schema"):
        Store.open(v3_path)
    assert full_dump(v3_path) == before


def test_opening_a_database_with_open_runs_writes_nothing(store, db_path, tmp_path):
    f = register(store, tmp_path)
    store.begin_verification(f.id, ABC)  # a run that never ended: a crash, or another instance
    store.close()
    before = full_dump(db_path)
    again = Store.open(db_path)  # must neither reject, repair, nor mark anything
    try:
        assert again.migrated_from is None
        assert again.verification_overview()[f.id].attempt_state == ATTEMPT_NO_COMPLETION
    finally:
        again.close()
    assert full_dump(db_path) == before
    check_integrity(db_path)
    assert open_runs(db_path) != []  # still open, and still valid


def test_foreign_key_orphans_are_detected_even_if_a_writer_ignored_the_rules(store, db_path, tmp_path):
    f = register(store, tmp_path)
    run = store.begin_verification(f.id, ABC)
    store.close()
    conn = sqlite3.connect(db_path)  # foreign keys OFF here, like a careless external tool
    conn.execute("INSERT INTO verification_run_targets VALUES (999, ?, ?)", (f.id, run.baseline_id))
    conn.commit()
    conn.close()
    with pytest.raises(AssertionError):  # the entry point's foreign-key check (which also covers the new tables)
        check_integrity(db_path)


# -- insert-only holds under REPLACE, too -------------------------------------------------------------------------------
#
# INSERT OR REPLACE (and REPLACE INTO) delete a conflicting row WITHOUT firing delete triggers, because
# recursive_triggers is off by default. Each table therefore has an explicit BEFORE INSERT trigger on every key that
# could conflict. These tests prove the original rows survive every conflict path, and that the tests would notice
# if the protection were missing.


def rich_database(store, tmp_path):
    """A completed run, a cancelled run, an open run with a result, and an open run without one."""
    a = register(store, tmp_path, "a.bin", b"abc")
    b = register(store, tmp_path, "b.bin", b"hello")
    attempt(store, a, "MATCH", ABC, 3)  # a completed run with a result
    store.end_verification(store.begin_verification(b.id, HELLO), END_CANCELLED)  # a cancelled run
    conn = raw(store)
    open_run = conn.execute("INSERT INTO verification_runs (scope, started_at) VALUES ('multi_file', 't')").lastrowid
    conn.execute("INSERT INTO verification_run_targets VALUES (?, ?, (SELECT id FROM baselines WHERE file_id = ?))",
                 (open_run, a.id, a.id))
    conn.execute(
        "INSERT INTO verification_results (run_id, file_id, baseline_id, outcome, current_sha256, current_size, "
        "checked_at) VALUES (?, ?, (SELECT id FROM baselines WHERE file_id = ?), 'MATCH', ?, 3, 't')",
        (open_run, a.id, a.id, ABC),
    )  # a result inside a run that has NOT ended (the case closed-run triggers do not cover)
    store.begin_verification(b.id, HELLO)  # an open run with no result
    return a, b, open_run


def conflict_attempts(store):
    """Statements that conflict with an existing row on each primary or unique key of each protected table."""
    c = raw(store)
    one = lambda sql: c.execute(sql).fetchone()
    run = one("SELECT id FROM verification_runs ORDER BY id LIMIT 1")
    target = one("SELECT run_id, file_id, baseline_id FROM verification_run_targets ORDER BY run_id LIMIT 1")
    closed = one("SELECT id, run_id, file_id, baseline_id FROM verification_results WHERE run_id IN "
                 "(SELECT run_id FROM verification_run_ends) ORDER BY id LIMIT 1")
    open_ = one("SELECT id, run_id, file_id, baseline_id FROM verification_results WHERE run_id NOT IN "
                "(SELECT run_id FROM verification_run_ends) ORDER BY id LIMIT 1")
    end = one("SELECT run_id FROM verification_run_ends WHERE state = 'cancelled' LIMIT 1")
    base = one("SELECT id, file_id FROM baselines ORDER BY id LIMIT 1")
    new_id = 10_000
    result_sql = (
        "INSERT OR REPLACE INTO verification_results (id, run_id, file_id, baseline_id, outcome, current_sha256, "
        "current_size, checked_at) VALUES (?, ?, ?, ?, 'CHANGED', ?, 9, 'tampered')"
    )
    baseline_sql = (
        "INSERT OR REPLACE INTO baselines (id, file_id, algorithm, sha256, size_bytes, created_at, origin) "
        "VALUES (?, ?, 'SHA-256', ?, 3, 'tampered', 'initial_registration')"
    )
    return {
        "runs: same id": ("INSERT OR REPLACE INTO verification_runs (id, scope, started_at) VALUES (?, 'multi_file', 'tampered')", run),
        "targets: same run and file": ("INSERT OR REPLACE INTO verification_run_targets (run_id, file_id, baseline_id) VALUES (?, ?, ?)", target),
        "results (ended run): same id": (result_sql, (closed[0], closed[1], closed[2], closed[3], UNIQUE_OTHER)),
        "results (ended run): same run and file, new id": (result_sql, (new_id, closed[1], closed[2], closed[3], UNIQUE_OTHER)),
        "results (OPEN run): same id": (result_sql, (open_[0], open_[1], open_[2], open_[3], UNIQUE_OTHER)),
        "results (OPEN run): same run and file, new id": (result_sql, (new_id, open_[1], open_[2], open_[3], UNIQUE_OTHER)),
        "ends: same run": ("INSERT OR REPLACE INTO verification_run_ends (run_id, state, ended_at, reason) VALUES (?, 'aborted', 'tampered', 'tampered')", end),
        "baselines: same id": (baseline_sql, (base[0], base[1], "1" * 64)),
        "baselines: same file, new id": (baseline_sql, (new_id, base[1], "1" * 64)),
    }


def all_rows(store):
    return {
        t: raw(store).execute(f"SELECT rowid, * FROM {t} ORDER BY rowid").fetchall()
        for t in (*HISTORY_TABLES, "baselines", "registered_files")
    }


REPLACE_FORMS = [
    pytest.param(lambda sql: sql, id="INSERT OR REPLACE"),
    pytest.param(lambda sql: sql.replace("INSERT OR REPLACE INTO", "REPLACE INTO"), id="REPLACE INTO"),
    pytest.param(lambda sql: sql.replace("INSERT OR REPLACE", "INSERT OR IGNORE"), id="INSERT OR IGNORE"),
    pytest.param(lambda sql: sql.replace("INSERT OR REPLACE", "INSERT"), id="plain INSERT"),
]


@pytest.mark.parametrize("form", REPLACE_FORMS)
def test_no_conflicting_insert_can_replace_or_alter_a_history_row_or_a_baseline(store, tmp_path, form):
    rich_database(store, tmp_path)
    before = all_rows(store)
    attempts = conflict_attempts(store)
    assert len(attempts) == 9
    for label, (sql, params) in attempts.items():
        # ended-run rows are ALSO refused by the closed-run triggers, whichever fires first
        with pytest.raises(sqlite3.DatabaseError, match="cannot be replaced|already ended"):
            raw(store).execute(form(sql), params)
        assert all_rows(store) == before, f"{label}: a row was replaced or altered"
    assert raw(store).execute("PRAGMA recursive_triggers").fetchone()[0] == 0  # the protection does not rely on it


def test_the_replace_triggers_alone_protect_every_key_even_without_the_closed_run_triggers(store, tmp_path):
    """Defence in depth: remove the closed-run triggers (disposable database) and every conflict is still refused."""
    rich_database(store, tmp_path)
    for name in ("verification_targets_closed_run", "verification_results_closed_run"):
        raw(store).execute(f"DROP TRIGGER {name}")
    before = all_rows(store)
    for label, (sql, params) in conflict_attempts(store).items():
        with pytest.raises(sqlite3.DatabaseError, match="cannot be replaced"):
            raw(store).execute(sql, params)
        assert all_rows(store) == before, label


def test_an_upsert_cannot_alter_history_either(store, tmp_path):
    rich_database(store, tmp_path)
    before = all_rows(store)
    c = raw(store)
    end = c.execute("SELECT run_id FROM verification_run_ends WHERE state = 'cancelled'").fetchone()
    with pytest.raises(sqlite3.DatabaseError):
        c.execute(
            "INSERT INTO verification_run_ends (run_id, state, ended_at, reason) VALUES (?, 'aborted', 'x', 'x') "
            "ON CONFLICT (run_id) DO UPDATE SET state = 'aborted', reason = 'tampered'", end,
        )
    with pytest.raises(sqlite3.DatabaseError):
        c.execute(
            "INSERT INTO verification_runs (id, scope, started_at) VALUES (1, 'multi_file', 'x') "
            "ON CONFLICT (id) DO UPDATE SET started_at = 'tampered'"
        )
    assert all_rows(store) == before


def test_these_tests_would_notice_if_the_replace_protection_were_missing(store, db_path, tmp_path):
    """Sensitivity check on a disposable database: without the *_no_replace triggers, REPLACE does alter history."""
    rich_database(store, tmp_path)
    conn = sqlite3.connect(db_path)  # foreign keys off, like any careless external tool
    try:
        names = [r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE name LIKE '%_no_replace'")]
        assert len(names) == 7  # the four history tables, baselines, registered_files and the activity log
        for name in names:
            conn.execute(f"DROP TRIGGER {name}")
        before = conn.execute("SELECT state, reason FROM verification_run_ends WHERE state = 'cancelled'").fetchall()
        conn.execute("INSERT OR REPLACE INTO verification_run_ends (run_id, state, ended_at, reason) "
                     "SELECT run_id, 'aborted', 'x', 'tampered' FROM verification_run_ends WHERE state = 'cancelled'")
        after = conn.execute("SELECT state, reason FROM verification_run_ends WHERE reason = 'tampered'").fetchall()
        assert before == [("cancelled", None)] and after == [("aborted", "tampered")]  # the hole is real
    finally:
        conn.close()


def test_normal_history_writes_are_unaffected_by_the_replace_protection(store, db_path, tmp_path):
    a = register(store, tmp_path)
    for _ in range(3):  # automatically assigned ids never trip the key checks
        attempt(store, a, "MATCH", ABC, 3)
    assert history_counts(db_path) == (3, 3, 3, 3)
    assert [r[0] for r in rows(db_path, "SELECT id FROM verification_runs ORDER BY id")] == [1, 2, 3]


def test_a_second_baseline_is_still_refused_exactly_as_before(store, tmp_path):
    f = register(store, tmp_path)
    for origin in ("initial_registration", "explicit_later_creation"):
        with pytest.raises(sqlite3.IntegrityError):
            raw(store).execute(
                "INSERT INTO baselines (file_id, algorithm, sha256, size_bytes, created_at, origin) "
                "VALUES (?, 'SHA-256', ?, 3, 't', ?)", (f.id, "9" * 64, origin),
            )
    assert store.get_by_path(tmp_path / "a.bin").baseline_sha256 == ABC


def test_migrating_a_v3_database_adds_the_baseline_protection_without_touching_data(v3_path):
    before = full_dump(v3_path, ["registered_files", "baselines"])
    Store.open(v3_path).close()
    assert full_dump(v3_path, ["registered_files", "baselines"])["rows"] == before["rows"]
    assert ("trigger", "baselines_no_replace") in {(t, n) for t, n, _ in full_dump(v3_path)["objects"]}
    conn = sqlite3.connect(v3_path)
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        with pytest.raises(sqlite3.DatabaseError, match="cannot be replaced"):
            conn.execute("INSERT OR REPLACE INTO baselines VALUES (1, 1, 'SHA-256', ?, 3, 't', 'initial_registration')", ("1" * 64,))
        with pytest.raises(sqlite3.DatabaseError, match="cannot be replaced"):  # a baseline for a file that has one
            conn.execute("INSERT OR REPLACE INTO baselines VALUES (50, 4, 'SHA-256', ?, 3, 't', 'explicit_later_creation')", ("1" * 64,))
        conn.execute("INSERT INTO baselines VALUES (60, 2, 'SHA-256', ?, 5, 't', 'explicit_later_creation')", (HELLO,))  # b.bin had none: still allowed
    finally:
        conn.close()
    assert full_dump(v3_path, ["baselines"])["rows"]["baselines"][:3] == before["rows"]["baselines"]


# -- SQLite foreign-key enforcement is verified, and the application fails safely without it -------------------------


class ForeignKeysIgnoredConnection:
    """A connection on which PRAGMA foreign_keys is silently ignored (as inside a transaction, or without FK support)."""

    def __init__(self, real):
        self._real = real
        self.closed = False

    def execute(self, sql, *args):
        if sql.strip().lower().startswith("pragma foreign_keys"):
            return self._real.execute("SELECT 0" if "=" not in sql else "SELECT 1 WHERE 0")
        return self._real.execute(sql, *args)

    def close(self):
        self.closed = True
        self._real.close()

    def __getattr__(self, name):
        return getattr(self._real, name)


def test_the_application_connection_reads_back_that_enforcement_is_on(store):
    assert raw(store).execute("PRAGMA foreign_keys").fetchone()[0] == 1


def test_open_fails_safely_when_foreign_keys_cannot_be_enabled(tmp_path, monkeypatch):
    path = tmp_path / "fk" / "nofk.db"
    wrapped = []
    real_connect = sqlite3.connect

    def connect(*a, **k):
        wrapped.append(ForeignKeysIgnoredConnection(real_connect(*a, **k)))
        return wrapped[-1]

    monkeypatch.setattr(storage.sqlite3, "connect", connect)
    with pytest.raises(StorageError, match="could not enable foreign-key enforcement"):
        Store.open(path)
    assert wrapped[0].closed  # the connection was released
    check = real_connect(path)
    assert check.execute("SELECT count(*) FROM sqlite_master").fetchone()[0] == 0  # no schema was written
    assert check.execute("PRAGMA user_version").fetchone()[0] == 0
    check.close()


def test_an_existing_database_is_left_untouched_when_foreign_keys_cannot_be_enabled(tmp_path, monkeypatch):
    path = tmp_path / "v3" / "hash_helper.db"
    path.parent.mkdir()
    build_v3_database(path)
    before = full_dump(path)
    real_connect = sqlite3.connect
    monkeypatch.setattr(storage.sqlite3, "connect", lambda *a, **k: ForeignKeysIgnoredConnection(real_connect(*a, **k)))
    with pytest.raises(StorageError, match="could not enable foreign-key enforcement"):
        Store.open(path)  # would otherwise have migrated
    assert full_dump(path) == before


def test_constructing_a_store_from_an_unenforced_connection_is_refused():
    inside_transaction = sqlite3.connect(":memory:", isolation_level=None)
    inside_transaction.execute("BEGIN")  # PRAGMA foreign_keys is a no-op inside a transaction
    try:
        with pytest.raises(StorageError, match="could not enable foreign-key enforcement"):
            Store(inside_transaction)
    finally:
        inside_transaction.close()


# -- older definitive results are never presented as the newest attempt ------------------------------------------------


DEFINITIVE_OLDER = [
    ("CHANGED", UNIQUE_OTHER, 9, None),
    ("MISSING", None, None, "missing"),
    ("INACCESSIBLE", None, None, "inaccessible"),
]


@pytest.mark.parametrize("older", DEFINITIVE_OLDER, ids=[d[0] for d in DEFINITIVE_OLDER])
@pytest.mark.parametrize("newer", ["cancelled", "aborted", "open"])
def test_an_older_definitive_result_never_stands_in_for_a_newer_attempt(store, tmp_path, older, newer):
    outcome, sha, size, reason = older
    f = register(store, tmp_path)
    attempt(store, f, outcome, sha, size, reason)
    run = store.begin_verification(f.id, ABC)
    if newer != "open":
        store.end_verification(run, END_CANCELLED if newer == "cancelled" else END_ABORTED)
    h = store.verification_overview()[f.id]
    expected = {"cancelled": ATTEMPT_CANCELLED, "aborted": ATTEMPT_ABORTED, "open": ATTEMPT_NO_COMPLETION}[newer]
    assert h.attempt_state == expected != outcome
    assert h.definitive.outcome == outcome and not h.definitive_is_latest_attempt
    assert h.latest_result.outcome == outcome and h.attempt_run_id > h.definitive.run_id


# -- an uncertain run start (Store level) ------------------------------------------------------------------------------


def test_a_start_that_committed_before_raising_says_a_record_may_exist(store, db_path, tmp_path):
    f = register(store, tmp_path)
    hook = StatementHook(store)

    def lose_connection():
        raise sqlite3.OperationalError("connection lost")

    hook.after["COMMIT"] = lose_connection  # after the REAL commit
    with pytest.raises(StorageError, match="could not be started and the file was not read") as info:
        store.begin_verification(f.id, ABC)
    hook.restore()
    assert "A record of this attempt may exist" in str(info.value)
    assert history_counts(db_path) == (1, 1, 0, 0)  # it did commit
    check_integrity(db_path)
    assert open_runs(db_path) == [1]


def test_a_start_that_committed_and_cannot_be_read_back_says_so(store, db_path, tmp_path):
    f = register(store, tmp_path)
    hook = StatementHook(store)

    def lose_connection():
        raise sqlite3.OperationalError("connection lost")

    hook.after["COMMIT"] = lose_connection
    hook.fail["SELECT 1 FROM verification_runs"] = sqlite3.OperationalError("cannot read")
    with pytest.raises(StorageError) as info:
        store.begin_verification(f.id, ABC)
    hook.restore()
    assert "could not be checked" in str(info.value)
    assert history_counts(db_path) == (1, 1, 0, 0)


# -- registrations cannot be replaced either (REPLACE on registered_files) ----------------------------------------------


def registration_rows(store):
    return raw(store).execute("SELECT rowid, * FROM registered_files ORDER BY rowid").fetchall()


def registration_conflicts(unreferenced, referenced):
    sql = (
        "INSERT OR REPLACE INTO registered_files (id, path, path_key, file_name, size_bytes, registered_at) "
        "VALUES (?, ?, ?, 'tampered.bin', 999, 'tampered')"
    )
    return {
        "unreferenced: same id and path": (sql, (unreferenced.id, "x", storage.path_key(unreferenced.path))),
        "unreferenced: same id, new path": (sql, (unreferenced.id, "other", "other")),
        "unreferenced: same path, new id": (sql, (10_000, unreferenced.path, storage.path_key(unreferenced.path))),
        "referenced: same id and path": (sql, (referenced.id, "x", storage.path_key(referenced.path))),
        "referenced: same id, new path": (sql, (referenced.id, "other2", "other2")),
        "referenced: same path, new id": (sql, (10_001, referenced.path, storage.path_key(referenced.path))),
    }


@pytest.mark.parametrize("form", REPLACE_FORMS)
def test_no_conflicting_insert_can_replace_a_registration(store, tmp_path, form):
    unreferenced = unbaselined(store, tmp_path, "plain.bin")  # nothing references it: the case that used to succeed
    referenced = register(store, tmp_path, "a.bin")
    attempt(store, referenced, "MATCH", ABC, 3)
    before = registration_rows(store)
    baselines_before = raw(store).execute("SELECT * FROM baselines ORDER BY id").fetchall()
    for label, (sql, params) in registration_conflicts(unreferenced, referenced).items():
        with pytest.raises(sqlite3.DatabaseError, match="cannot be replaced"):
            raw(store).execute(form(sql), params)
        assert registration_rows(store) == before, f"{label}: a registration was replaced or altered"
    assert raw(store).execute("SELECT * FROM baselines ORDER BY id").fetchall() == baselines_before
    kept = store.get_by_path(tmp_path / "plain.bin")  # id, size and timestamp are exactly as registered
    assert (kept.id, kept.size_bytes, kept.registered_at) == (unreferenced.id, 3, unreferenced.registered_at)


def test_an_upsert_cannot_alter_a_registration(store, tmp_path):
    f = unbaselined(store, tmp_path, "plain.bin")
    before = registration_rows(store)
    with pytest.raises(sqlite3.DatabaseError, match="cannot be replaced"):
        raw(store).execute(
            "INSERT INTO registered_files (id, path, path_key, file_name, size_bytes, registered_at) "
            "VALUES (?, 'x', ?, 'x', 999, 'tampered') ON CONFLICT (path_key) DO UPDATE SET size_bytes = 999",
            (10_000, storage.path_key(f.path)),
        )
    assert registration_rows(store) == before


def test_the_registration_protection_forbids_only_replacement_not_updates_or_normal_registration(store, tmp_path):
    """Whether registrations must be fully immutable is a separate decision: UPDATE is deliberately untouched."""
    f = unbaselined(store, tmp_path, "plain.bin")
    raw(store).execute("UPDATE registered_files SET file_name = 'renamed.bin' WHERE id = ?", (f.id,))  # still allowed
    assert raw(store).execute("SELECT file_name FROM registered_files WHERE id = ?", (f.id,)).fetchone() == ("renamed.bin",)
    names = [r[0] for r in raw(store).execute("SELECT name FROM sqlite_master WHERE type = 'trigger' AND tbl_name = 'registered_files'")]
    assert sorted(names) == ["registered_files_no_delete", "registered_files_no_replace"]  # no general no-update trigger
    second = register(store, tmp_path, "second.bin", b"hello")  # ordinary registrations are unaffected
    third = unbaselined(store, tmp_path, "third.bin")
    assert [second.id, third.id] == [f.id + 1, f.id + 2]
    assert storage.Store.get_by_path(store, tmp_path / "second.bin").baseline_sha256 == HELLO


def test_registering_the_same_path_twice_is_still_reported_as_already_registered(store, tmp_path):
    path = tmp_path / "dup.bin"
    path.write_bytes(b"abc")
    store.add_registration(hash_file(path))
    before = registration_rows(store)
    with pytest.raises(storage.AlreadyRegisteredError):
        store.add_registration(hash_file(path))
    with pytest.raises(storage.AlreadyRegisteredError):
        store.add_registration_without_baseline(path, 3)
    assert registration_rows(store) == before


def test_migrating_a_v3_database_adds_the_registration_protection_without_touching_data(v3_path):
    before = full_dump(v3_path, ["registered_files", "baselines"])
    Store.open(v3_path).close()
    assert full_dump(v3_path, ["registered_files", "baselines"])["rows"] == before["rows"]
    assert ("trigger", "registered_files_no_replace") in {(t, n) for t, n, _ in full_dump(v3_path)["objects"]}
    assert rows(v3_path, "PRAGMA user_version") == [(7,)]  # 3 -> 4 -> 5 -> 6 -> 7, no other schema version
    conn = sqlite3.connect(v3_path)
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        for sql in (
            "INSERT OR REPLACE INTO registered_files VALUES (2, 'x', 'x', 'x', 999, 'tampered')",  # b.bin: unreferenced
            "INSERT OR REPLACE INTO registered_files VALUES (50, 'y', 'c:\\synthetic\\b.bin', 'y', 999, 'tampered')",
        ):
            with pytest.raises(sqlite3.DatabaseError, match="cannot be replaced"):
                conn.execute(sql)
    finally:
        conn.close()
    assert full_dump(v3_path, ["registered_files"])["rows"]["registered_files"] == before["rows"]["registered_files"]


def test_fresh_and_migrated_databases_both_have_the_registration_protection(v3_path, tmp_path):
    Store.open(v3_path).close()
    Store.open(tmp_path / "fresh.db").close()
    sql = lambda path: {n: " ".join((q or "").split()) for t, n, q in full_dump(path)["objects"] if n == "registered_files_no_replace"}
    assert sql(v3_path) and sql(v3_path) == sql(tmp_path / "fresh.db")
