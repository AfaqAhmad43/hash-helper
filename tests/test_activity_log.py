"""The activity log (U9), storage level: schema 5 and its migration, the event catalogue, atomic recording, best-effort
recording, the insert-only protections, persistence across a restart, interrupted runs, and that logging touches nothing else.

Synthetic files and disposable databases in tmp_path only."""

import os
import sqlite3

import pytest

from history_support import HISTORY_TABLES, full_dump, rows
from hash_helper import activity as A
from hash_helper import storage
from hash_helper.activity import NewActivity
from hash_helper.hashing import hash_file
from hash_helper.storage import END_ABORTED, END_CANCELLED, END_COMPLETED, SCHEMA_VERSION, StorageError, Store

CORE = ["registered_files", "baselines", *HISTORY_TABLES]


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "data" / "activity.db"


@pytest.fixture
def store(db_path):
    s = Store.open(db_path)
    yield s
    s.close()


def make_file(tmp_path, name="a.bin", data=b"abc"):
    path = tmp_path / "files" / name
    path.parent.mkdir(exist_ok=True)
    path.write_bytes(data)
    return path


def register(store, tmp_path, name="a.bin", data=b"abc"):
    return store.add_registration(hash_file(make_file(tmp_path, name, data)))


def entries(store, **kwargs):
    return list(reversed(store.list_activity(1000, **kwargs)))  # oldest first, for reading in order


def kinds(store):
    return [(e.event, e.outcome) for e in entries(store)]


def downgrade_to_v4(path):
    """A genuine version-4 database: the current one without the activity log, marked as schema 4."""
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE activity_log")  # takes its triggers with it
    conn.execute("PRAGMA user_version = 4")
    conn.commit()
    conn.close()


# -- schema 5 and the migration ---------------------------------------------------------------------------------------------


def test_a_new_database_is_created_directly_at_the_current_schema_with_an_empty_protected_log(db_path, store):
    assert SCHEMA_VERSION == 7 and rows(db_path, "PRAGMA user_version") == [(7,)]
    assert rows(db_path, "SELECT count(*) FROM activity_log") == [(0,)]
    names = {r[0] for r in rows(db_path, "SELECT name FROM sqlite_master WHERE tbl_name = 'activity_log'")}
    assert {"activity_log", "activity_log_no_update", "activity_log_no_delete", "activity_log_no_replace", "activity_recovery_once"} <= names


def test_a_version_4_database_migrates_atomically_and_every_record_survives(tmp_path, db_path):
    s = Store.open(db_path)
    a = register(s, tmp_path, "a.bin", b"abc")
    b = s.add_registration_without_baseline(make_file(tmp_path, "b.bin", b"hello"), 5)
    s.add_initial_baseline(b.id, hash_file(tmp_path / "files" / "b.bin"))
    run = s.begin_verification(a.id, a.baseline_sha256)
    s.record_verification_result(run, "MATCH", current_sha256=a.baseline_sha256, current_size=3)
    s.close()
    downgrade_to_v4(db_path)
    before = full_dump(db_path, CORE)
    assert before["version"] == 4

    migrated = Store.open(db_path)
    try:
        assert migrated.migrated_from == 4
        (entry,) = migrated.list_activity()  # the migration itself writes nothing; only the safety copy's own entry exists
        assert entry.event == A.EV_SAFETY_COPY_CREATED and entry.category == A.CATEGORY_BACKUP
    finally:
        migrated.close()
    after = full_dump(db_path, CORE)
    assert after["version"] == 7
    assert after["rows"] == before["rows"]  # registrations, baselines (hash, time, origin) and history, byte for byte
    assert rows(db_path, "PRAGMA foreign_key_check") == []


def test_a_failed_migration_leaves_the_version_4_database_exactly_as_it_was(tmp_path, db_path, monkeypatch):
    s = Store.open(db_path)
    register(s, tmp_path)
    s.close()
    downgrade_to_v4(db_path)
    before = full_dump(db_path)
    monkeypatch.setattr(storage, "_ACTIVITY_SCHEMA_V5", (storage._ACTIVITY_TABLE_V5, "CREATE TRIGGER nonsense"))  # fails after the table
    with pytest.raises(StorageError):
        Store.open(db_path)
    assert full_dump(db_path) == before  # still version 4, no activity table, nothing else touched
    assert rows(db_path, "SELECT name FROM sqlite_master WHERE name LIKE 'activity%'") == []


def test_a_database_from_a_newer_version_is_refused_and_left_untouched(db_path, store):
    store.close()
    conn = sqlite3.connect(db_path)
    conn.execute("PRAGMA user_version = 8")
    conn.commit()
    conn.close()
    before = db_path.read_bytes()
    with pytest.raises(StorageError, match="newer version"):
        Store.open(db_path)
    assert db_path.read_bytes() == before


def test_a_schema_5_database_missing_a_protection_is_refused(db_path, store):
    store.close()
    conn = sqlite3.connect(db_path)
    conn.execute("DROP TRIGGER activity_log_no_delete")
    conn.commit()
    conn.close()
    with pytest.raises(StorageError, match="activity_log_no_delete"):
        Store.open(db_path)


# -- the event catalogue: entries written WITH their fact ------------------------------------------------------------------------


def test_registration_with_a_baseline_is_logged_with_its_file_and_path(store, tmp_path):
    record = register(store, tmp_path)
    (entry,) = entries(store)
    assert (entry.category, entry.event, entry.outcome) == (A.CATEGORY_REGISTRATION, A.EV_REGISTRATION_ADDED, A.OUTCOME_RECORDED)
    assert entry.file_id == record.id and entry.path == record.path and entry.run_id is None
    assert "Registered a.bin and created its initial baseline" in entry.message and entry.occurred_at


def test_registration_without_a_baseline_is_logged(store, tmp_path):
    record = store.add_registration_without_baseline(make_file(tmp_path), 3)
    (entry,) = entries(store)
    assert (entry.category, entry.event, entry.outcome) == (
        A.CATEGORY_REGISTRATION, A.EV_REGISTRATION_ADDED_NO_BASELINE, A.OUTCOME_RECORDED)
    assert entry.file_id == record.id and "without a baseline" in entry.message


def test_a_later_baseline_is_logged(store, tmp_path):
    record = store.add_registration_without_baseline(make_file(tmp_path), 3)
    store.add_initial_baseline(record.id, hash_file(tmp_path / "files" / "a.bin"))
    assert kinds(store) == [
        (A.EV_REGISTRATION_ADDED_NO_BASELINE, A.OUTCOME_RECORDED), (A.EV_BASELINE_CREATED, A.OUTCOME_RECORDED)]
    entry = entries(store)[-1]
    assert entry.category == A.CATEGORY_BASELINE and entry.file_id == record.id and "Created the baseline for a.bin" in entry.message


def test_a_single_file_run_logs_its_start_and_its_completion_with_counts(store, tmp_path):
    record = register(store, tmp_path)
    run = store.begin_verification(record.id, record.baseline_sha256)
    store.record_verification_result(run, "MATCH", current_sha256=record.baseline_sha256, current_size=3)
    started, completed = entries(store)[1:]
    assert (started.event, started.outcome, started.run_id, started.file_id) == (A.EV_RUN_STARTED, A.OUTCOME_STARTED, run.run_id, record.id)
    assert "Verification of a.bin started" in started.message
    assert (completed.event, completed.outcome, completed.run_id) == (A.EV_RUN_COMPLETED, A.OUTCOME_COMPLETED, run.run_id)
    assert completed.message == f"Verification run #{run.run_id} completed: 1 result recorded (1 matched)."


def test_completed_never_claims_that_files_matched(store, tmp_path):
    record = register(store, tmp_path)
    run = store.begin_verification(record.id, record.baseline_sha256)
    store.record_verification_result(run, "MISSING", reason="missing")
    completed = entries(store)[-1]
    assert completed.outcome == A.OUTCOME_COMPLETED and "1 missing" in completed.message and "matched" not in completed.message


def test_a_multi_file_run_logs_one_start_and_one_completion_not_one_entry_per_file(store, tmp_path):
    a = register(store, tmp_path, "a.bin", b"abc")
    b = register(store, tmp_path, "b.bin", b"hello")
    c = store.add_registration_without_baseline(make_file(tmp_path, "c.bin", b"zzz"), 3)  # no baseline: left out
    start = store.begin_multi_verification([a.id, b.id, c.id])
    store.record_verification_result(start.targets[0].run, "MATCH", current_sha256=a.baseline_sha256, current_size=3, complete_run=False)
    assert [e.event for e in entries(store)][-1] == A.EV_RUN_STARTED  # a per-file result adds no entry
    store.record_verification_result(start.targets[1].run, "CHANGED", current_sha256="0" * 64, current_size=5)
    started, completed = entries(store)[3:]
    assert started.run_id == start.run_id and started.file_id is None
    assert "2 files" in started.message and "1 file left out" in started.message
    assert completed.message == f"Verification run #{start.run_id} completed: 2 results recorded (1 matched, 1 changed)."
    assert len([e for e in entries(store) if e.category == A.CATEGORY_VERIFICATION]) == 2


def test_a_cancelled_run_is_logged_in_the_same_transaction_as_its_end(store, tmp_path):
    a = register(store, tmp_path, "a.bin", b"abc")
    b = register(store, tmp_path, "b.bin", b"hello")
    start = store.begin_multi_verification([a.id, b.id])
    store.record_verification_result(start.targets[0].run, "MATCH", current_sha256=a.baseline_sha256, current_size=3, complete_run=False)
    store.end_verification(start.targets[0].run, END_CANCELLED)
    entry = entries(store)[-1]
    assert (entry.event, entry.outcome, entry.run_id) == (A.EV_RUN_CANCELLED, A.OUTCOME_CANCELLED, start.run_id)
    assert entry.message == f"Verification run #{start.run_id} was cancelled after 1 of 2 results had been saved (1 matched)."
    assert rows(store._conn.execute("PRAGMA database_list").fetchall()[0][2], "SELECT state FROM verification_run_ends") == [("cancelled",)]


def test_an_aborted_run_is_logged_with_its_reason(store, tmp_path):
    record = register(store, tmp_path)
    run = store.begin_verification(record.id, record.baseline_sha256)
    store.end_verification(run, END_ABORTED, "result_not_saved")
    entry = entries(store)[-1]
    assert (entry.event, entry.outcome, entry.detail) == (A.EV_RUN_ABORTED, A.OUTCOME_ABORTED, "result_not_saved")
    assert "after 0 of 1 result had been saved" in entry.message


def test_per_file_results_are_not_copied_into_the_log(store, tmp_path):
    record = register(store, tmp_path)
    run = store.begin_verification(record.id, record.baseline_sha256)
    stored = store.record_verification_result(run, "MATCH", current_sha256=record.baseline_sha256, current_size=3)
    text = " ".join(e.message + (e.detail or "") for e in entries(store))
    assert stored.current_sha256 not in text  # no hash, no per-file result row: only the run's own entries
    assert {e.event for e in entries(store)} == {A.EV_REGISTRATION_ADDED, A.EV_RUN_STARTED, A.EV_RUN_COMPLETED}


def test_a_refused_operation_logs_nothing(store, tmp_path):
    record = register(store, tmp_path)
    with pytest.raises(storage.AlreadyRegisteredError):
        store.add_registration(hash_file(tmp_path / "files" / "a.bin"))
    with pytest.raises(storage.BaselineExistsError):
        store.add_initial_baseline(record.id, hash_file(tmp_path / "files" / "a.bin"))
    with pytest.raises(StorageError):
        store.begin_verification(record.id, "f" * 64)  # not the baseline that was loaded
    assert kinds(store) == [(A.EV_REGISTRATION_ADDED, A.OUTCOME_RECORDED)]


# -- atomicity: an entry exists exactly when its fact does ---------------------------------------------------------------------------


def break_logging(monkeypatch):
    def refuse(self, *args, **kwargs):
        raise sqlite3.OperationalError("database or disk is full")

    monkeypatch.setattr(Store, "_log", refuse)


def counts(db_path):
    return {t: rows(db_path, f"SELECT count(*) FROM {t}")[0][0] for t in (*CORE, "activity_log")}


def test_a_registration_whose_entry_cannot_be_written_is_not_recorded_either(store, db_path, tmp_path, monkeypatch):
    break_logging(monkeypatch)
    with pytest.raises(StorageError):
        store.add_registration(hash_file(make_file(tmp_path)))
    with pytest.raises(StorageError):
        store.add_registration_without_baseline(make_file(tmp_path, "b.bin"), 3)
    assert all(n == 0 for n in counts(db_path).values())  # neither the file, nor the baseline, nor an entry


def test_a_baseline_whose_entry_cannot_be_written_is_not_created(store, db_path, tmp_path, monkeypatch):
    record = store.add_registration_without_baseline(make_file(tmp_path), 3)
    base = counts(db_path)
    break_logging(monkeypatch)
    with pytest.raises(StorageError):
        store.add_initial_baseline(record.id, hash_file(tmp_path / "files" / "a.bin"))
    assert counts(db_path) == base


def test_a_run_start_and_a_run_end_are_all_or_nothing_with_their_entries(store, db_path, tmp_path, monkeypatch):
    a = register(store, tmp_path, "a.bin", b"abc")
    b = register(store, tmp_path, "b.bin", b"hello")
    base = counts(db_path)
    break_logging(monkeypatch)
    with pytest.raises(StorageError):
        store.begin_verification(a.id, a.baseline_sha256)
    with pytest.raises(StorageError):
        store.begin_multi_verification([a.id, b.id])
    assert counts(db_path) == base  # no run, no targets
    monkeypatch.undo()
    run = store.begin_verification(a.id, a.baseline_sha256)
    base = counts(db_path)
    break_logging(monkeypatch)
    with pytest.raises(StorageError):
        store.record_verification_result(run, "MATCH", current_sha256=a.baseline_sha256, current_size=3)  # result + end + entry
    with pytest.raises(StorageError):
        store.end_verification(run, END_CANCELLED)
    assert counts(db_path) == base  # no result and no end record: the run is still open, exactly as it was


def test_a_non_final_result_needs_no_entry_and_still_saves_when_logging_is_unavailable(store, db_path, tmp_path, monkeypatch):
    a = register(store, tmp_path, "a.bin", b"abc")
    b = register(store, tmp_path, "b.bin", b"hello")
    start = store.begin_multi_verification([a.id, b.id])
    break_logging(monkeypatch)
    store.record_verification_result(start.targets[0].run, "MATCH", current_sha256=a.baseline_sha256, current_size=3, complete_run=False)
    assert rows(db_path, "SELECT count(*) FROM verification_results") == [(1,)]  # only run starts and ends are logged


def test_a_failed_commit_leaves_neither_the_fact_nor_its_entry(store, db_path, tmp_path, monkeypatch):
    real = store._conn

    class FailingCommit:
        """Delegates to the real connection but fails COMMIT (SQLite then rolls back; the store rolls back too)."""

        def __init__(self):
            self.in_commit = False

        def execute(self, sql, *args):
            if sql == "COMMIT":
                raise sqlite3.OperationalError("disk I/O error")
            return real.execute(sql, *args)

        def __getattr__(self, name):
            return getattr(real, name)

    store._conn = FailingCommit()
    with pytest.raises(StorageError):
        store.add_registration(hash_file(make_file(tmp_path)))
    store._conn = real
    assert all(n == 0 for n in counts(db_path).values())


# -- best-effort entries ------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("category, event, outcome", [
    (A.CATEGORY_REGISTRATION, A.EV_REGISTRATION_FAILED, A.OUTCOME_FAILED),
    (A.CATEGORY_REGISTRATION, A.EV_REGISTRATION_FAILED, A.OUTCOME_NOT_CONFIRMED),
    (A.CATEGORY_BASELINE, A.EV_BASELINE_FAILED, A.OUTCOME_FAILED),
    (A.CATEGORY_BASELINE, A.EV_BASELINE_FAILED, A.OUTCOME_NOT_CONFIRMED),
    (A.CATEGORY_REGISTRATION, A.EV_BATCH_FINISHED, A.OUTCOME_COMPLETED),
    (A.CATEGORY_REGISTRATION, A.EV_BATCH_FINISHED, A.OUTCOME_CANCELLED),
    (A.CATEGORY_ERROR, A.EV_FILE_UNREADABLE, A.OUTCOME_FAILED),
])
def test_every_best_effort_event_and_outcome_can_be_recorded(store, category, event, outcome):
    new_id = store.record_activity(NewActivity(category, event, outcome, "A sentence.", path="C:/x/a.bin", detail="d"))
    (entry,) = store.list_activity()
    assert (entry.id, entry.category, entry.event, entry.outcome, entry.message, entry.path, entry.detail) == (
        new_id, category, event, outcome, "A sentence.", "C:/x/a.bin", "d")


def test_the_catalogue_is_complete_and_the_atomic_events_are_a_subset(store):
    assert set(A.ATOMIC_EVENTS) < set(A.EVENTS) and len(A.EVENTS) == len(set(A.EVENTS)) == 25
    assert {A.OUTCOME_RECORDED, A.OUTCOME_STARTED, A.OUTCOME_COMPLETED, A.OUTCOME_CANCELLED, A.OUTCOME_ABORTED,
            A.OUTCOME_FAILED, A.OUTCOME_NOT_CONFIRMED} == set(A.OUTCOMES)
    assert not any("discovery" in e for e in A.EVENTS)  # discovery is never recorded


@pytest.mark.parametrize("entry", [
    NewActivity("discovery", "x.y", "recorded", "m"),  # not a category
    NewActivity("error", "x.y", "succeeded", "m"),  # not an outcome
    NewActivity("error", "", "failed", "m"),  # no event
    NewActivity("error", "x.y", "failed", ""),  # no message
    NewActivity("error", "x.y", "failed", "m", file_id=999),  # no such file
    NewActivity("error", "x.y", "failed", "m", run_id=999),  # no such run
])
def test_an_invalid_best_effort_entry_is_refused_and_writes_nothing(store, db_path, entry):
    with pytest.raises(StorageError):
        store.record_activity(entry)
    assert rows(db_path, "SELECT count(*) FROM activity_log") == [(0,)]


def test_a_best_effort_entry_writes_only_the_activity_log(store, db_path, tmp_path):
    register(store, tmp_path)
    before = full_dump(db_path, CORE)
    seen = []

    def authorizer(action, arg1, *rest):
        if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
            seen.append((action, arg1))
        return sqlite3.SQLITE_OK

    store._conn.set_authorizer(authorizer)
    try:
        store.record_activity(NewActivity(A.CATEGORY_ERROR, A.EV_FILE_UNREADABLE, A.OUTCOME_FAILED, "m"))
    finally:
        store._conn.set_authorizer(None)
    assert seen == [(sqlite3.SQLITE_INSERT, "activity_log")]
    assert full_dump(db_path, CORE) == before


# -- insert-only --------------------------------------------------------------------------------------------------------------------


def seeded(store, tmp_path):
    register(store, tmp_path)
    store.record_activity(NewActivity(A.CATEGORY_ERROR, A.EV_FILE_UNREADABLE, A.OUTCOME_FAILED, "m"))


@pytest.mark.parametrize("statement", [
    "UPDATE activity_log SET message = 'tampered'",
    "UPDATE activity_log SET occurred_at = 'x' WHERE id = 1",
    "DELETE FROM activity_log",
    "DELETE FROM activity_log WHERE id = 2",
    "INSERT OR REPLACE INTO activity_log (id, occurred_at, category, event, outcome, message) VALUES (1, 't', 'error', 'x.y', 'failed', 'replaced')",
    "REPLACE INTO activity_log (id, occurred_at, category, event, outcome, message) VALUES (2, 't', 'error', 'x.y', 'failed', 'replaced')",
    "INSERT INTO activity_log (id, occurred_at, category, event, outcome, message) VALUES (1, 't', 'error', 'x.y', 'failed', 'duplicate')",
    "INSERT INTO activity_log (id, occurred_at, category, event, outcome, message) VALUES (1, 't', 'error', 'x.y', 'failed', 'upsert') "
    "ON CONFLICT (id) DO UPDATE SET message = 'upserted'",
])
def test_the_log_cannot_be_updated_deleted_or_replaced(store, db_path, tmp_path, statement):
    seeded(store, tmp_path)
    before = full_dump(db_path)
    with pytest.raises(sqlite3.DatabaseError):
        store._conn.execute(statement)
    assert full_dump(db_path) == before


def test_this_test_would_notice_if_the_replace_protection_were_missing(store, db_path, tmp_path):
    """Sensitivity check on a disposable database: without the trigger, REPLACE does alter the log."""
    seeded(store, tmp_path)
    conn = sqlite3.connect(db_path)
    try:
        conn.execute("DROP TRIGGER activity_log_no_replace")
        conn.execute(
            "INSERT OR REPLACE INTO activity_log (id, occurred_at, category, event, outcome, message) "
            "VALUES (1, 't', 'error', 'x.y', 'failed', 'replaced')"
        )
        assert conn.execute("SELECT message FROM activity_log WHERE id = 1").fetchone() == ("replaced",)
    finally:
        conn.close()


# -- persistence, ordering, interruption ----------------------------------------------------------------------------------------------


def test_entries_survive_a_restart_newest_first_and_page_by_id(db_path, tmp_path):
    first = Store.open(db_path)
    for i in range(5):
        first.record_activity(NewActivity(A.CATEGORY_ERROR, A.EV_FILE_UNREADABLE, A.OUTCOME_FAILED, f"entry {i}"))
    first.close()
    second = Store.open(db_path)
    try:
        newest_first = second.list_activity()
        assert [e.message for e in newest_first] == [f"entry {i}" for i in (4, 3, 2, 1, 0)]
        page = second.list_activity(2)
        older = second.list_activity(2, before_id=page[-1].id)
        assert [e.message for e in page + older] == ["entry 4", "entry 3", "entry 2", "entry 1"]
        assert second.list_activity(10, before_id=newest_first[-1].id) == []
        assert [e.id for e in newest_first] == sorted((e.id for e in newest_first), reverse=True)  # ordered by id, not by clock
    finally:
        second.close()


def test_an_interrupted_run_has_a_start_entry_and_no_invented_end(db_path, tmp_path):
    first = Store.open(db_path)
    record = register(first, tmp_path)
    run = first.begin_verification(record.id, record.baseline_sha256)
    first.close()  # the application stops here: no result, no end record
    before = counts(db_path)
    second = Store.open(db_path)  # the next start
    try:
        assert kinds(second) == [(A.EV_REGISTRATION_ADDED, A.OUTCOME_RECORDED), (A.EV_RUN_STARTED, A.OUTCOME_STARTED)]
        assert not any(e.event in (A.EV_RUN_COMPLETED, A.EV_RUN_CANCELLED, A.EV_RUN_ABORTED) for e in entries(second))
        assert rows(db_path, "SELECT count(*) FROM verification_run_ends") == [(0,)]
    finally:
        second.close()
    assert counts(db_path) == before  # starting up writes nothing: no recovery entry, no classification
    assert run.run_id == 1


# -- logging touches nothing else -------------------------------------------------------------------------------------------------------


def test_logging_never_changes_registered_files_or_trusted_baselines(store, db_path, tmp_path):
    record = register(store, tmp_path)
    path = tmp_path / "files" / "a.bin"
    snapshot = (path.read_bytes(), path.stat().st_mtime_ns)
    rows_before = full_dump(db_path, ["registered_files", "baselines"])["rows"]
    for i in range(20):
        store.record_activity(NewActivity(A.CATEGORY_ERROR, A.EV_FILE_UNREADABLE, A.OUTCOME_FAILED, f"e{i}", file_id=record.id, path=str(path)))
    run = store.begin_verification(record.id, record.baseline_sha256)
    store.end_verification(run, END_CANCELLED)
    assert full_dump(db_path, ["registered_files", "baselines"])["rows"] == rows_before
    assert (path.read_bytes(), path.stat().st_mtime_ns) == snapshot
    assert rows(db_path, "PRAGMA foreign_key_check") == []


# -- schema 7: the unique index that makes recovery entries idempotent ---------------------------------------------------------------------


def make_v6(path):
    """A genuine schema-6 database: the current one without the idempotency index, marked as version 6."""
    conn = sqlite3.connect(path)
    conn.execute("DROP INDEX activity_recovery_once")
    conn.execute("PRAGMA user_version = 6")
    conn.commit()
    conn.close()


def test_the_6_to_7_migration_adds_only_the_index_and_keeps_every_entry(db_path, tmp_path):
    s = Store.open(db_path)
    register(s, tmp_path)
    s.record_activity(NewActivity(A.CATEGORY_RECOVERY, "recovery.x", A.OUTCOME_COMPLETED, "kept", detail="d1"))
    s.close()
    make_v6(db_path)
    before = full_dump(db_path)
    assert rows(db_path, "SELECT name FROM sqlite_master WHERE name = 'activity_recovery_once'") == []
    migrated = Store.open(db_path)
    try:
        assert migrated.migrated_from == 6
        assert migrated.record_activity_once(NewActivity(A.CATEGORY_RECOVERY, "recovery.y", A.OUTCOME_COMPLETED, "m", detail="r1"))
    finally:
        migrated.close()
    after = full_dump(db_path)
    assert after["version"] == 7
    assert all(row in after["rows"]["activity_log"] for row in before["rows"]["activity_log"])  # every old entry, unchanged
    assert {k: v for k, v in after["rows"].items() if k != "activity_log"} == {
        k: v for k, v in before["rows"].items() if k != "activity_log"}
    assert rows(db_path, "SELECT name FROM sqlite_master WHERE name = 'activity_recovery_once'") == [("activity_recovery_once",)]


def test_a_failed_6_to_7_migration_changes_nothing_and_keeps_the_safety_copy(db_path, tmp_path, monkeypatch):
    Store.open(db_path).close()
    make_v6(db_path)
    before = full_dump(db_path)
    monkeypatch.setattr(storage, "_ACTIVITY_ONCE_INDEX", "CREATE UNIQUE INDEX activity_recovery_once ON nowhere (x)")
    with pytest.raises(StorageError):
        Store.open(db_path)
    assert full_dump(db_path) == before
    assert any(n.endswith(".manifest.json") for n in os.listdir(db_path.parent / "pre-migration-backups"))


def test_the_database_makes_a_recovery_entry_at_most_once_per_event_and_request(store):
    entry = NewActivity(A.CATEGORY_RECOVERY, A.EV_RESTORE_APPLIED, A.OUTCOME_COMPLETED, "applied", detail="a" * 16)
    assert store.record_activity_once(entry) is True and store.record_activity_once(entry) is False
    with pytest.raises(sqlite3.IntegrityError):
        store._conn.execute(  # a plain insert of the same (event, request id) is refused by the index itself
            "INSERT INTO activity_log (occurred_at, category, event, outcome, message, detail) "
            "VALUES ('t', 'recovery', ?, 'completed', 'again', ?)", (A.EV_RESTORE_APPLIED, "a" * 16))
    store.record_activity_once(NewActivity(A.CATEGORY_RECOVERY, A.EV_RESTORE_NOT_APPLIED, A.OUTCOME_FAILED, "m", detail="a" * 16))
    store.record_activity_once(NewActivity(A.CATEGORY_RECOVERY, A.EV_RESTORE_APPLIED, A.OUTCOME_COMPLETED, "m", detail="b" * 16))
    assert len(store.list_activity()) == 3  # a different event, and a different request, are different entries
    for bad in (NewActivity(A.CATEGORY_RECOVERY, "recovery.x", A.OUTCOME_FAILED, "m"),  # no request id
                NewActivity(A.CATEGORY_ERROR, "error.x", A.OUTCOME_FAILED, "m", detail="a" * 16)):  # not a recovery entry
        with pytest.raises(StorageError):
            store.record_activity_once(bad)
    other_kind = NewActivity(A.CATEGORY_ERROR, A.EV_RESTORE_APPLIED, A.OUTCOME_FAILED, "m", detail="a" * 16)
    store.record_activity(other_kind)  # the index only governs recovery entries


def test_two_connections_racing_to_record_the_same_entry_insert_it_once(db_path):
    Store.open(db_path).close()
    entry = NewActivity(A.CATEGORY_RECOVERY, A.EV_RESTORE_APPLIED, A.OUTCOME_COMPLETED, "applied", detail="c" * 16)
    results = []
    import threading

    gate = threading.Barrier(2)

    def record():
        mine = Store.open(db_path)  # each thread has its own connection, as each instance would
        try:
            gate.wait()
            results.append(mine.record_activity_once(entry))
        finally:
            mine.close()

    threads = [threading.Thread(target=record) for _ in range(2)]
    for t in threads:
        t.start()
    for t in threads:
        t.join(30)
    assert sorted(results) == [False, True]
    reader = Store.open(db_path)
    try:
        assert len(reader.list_activity()) == 1
    finally:
        reader.close()
