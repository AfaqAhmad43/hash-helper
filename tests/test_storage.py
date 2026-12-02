"""Tests for hash_helper.storage. Disposable databases in temp directories only."""

import os
import sqlite3

import pytest

from hash_helper.hashing import HashResult, hash_file
from hash_helper.storage import (
    DATA_DIR_ENV_VAR,
    SCHEMA_VERSION,
    STATUS_UNVERIFIED,
    AlreadyRegisteredError,
    StorageError,
    Store,
    default_data_dir,
    default_database_path,
    path_key,
)

ABC = "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "data" / "test.db"


@pytest.fixture
def store(db_path):
    s = Store.open(db_path)
    yield s
    s.close()


def synthetic(tmp_path, name="song.bin", data=b"abc"):
    path = tmp_path / name
    path.write_bytes(data)
    return path


def rows(db_path, table):
    conn = sqlite3.connect(db_path)
    try:
        return conn.execute(f"SELECT * FROM {table}").fetchall()
    finally:
        conn.close()


def fake_result(path, sha=ABC, size=3):
    return HashResult(path=path, size=size, sha256=sha)


# -- opening / schema -------------------------------------------------------------


def test_open_creates_directory_and_schema(db_path):
    assert not db_path.parent.exists()
    Store.open(db_path).close()
    conn = sqlite3.connect(db_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    tables = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    conn.close()
    assert {"registered_files", "baselines"} <= tables


def test_reopen_existing_database(tmp_path, db_path):
    path = synthetic(tmp_path)
    with_store = Store.open(db_path)
    with_store.add_registration(hash_file(path))
    with_store.close()
    reopened = Store.open(db_path)
    try:
        record = reopened.get_by_path(path)
        assert record is not None and record.baseline_sha256 == ABC
    finally:
        reopened.close()


def test_non_database_file_is_reported_and_untouched(tmp_path):
    bogus = tmp_path / "not_a_db.db"
    bogus.write_bytes(b"this is definitely not sqlite" * 50)
    before = bogus.read_bytes()
    with pytest.raises(StorageError):
        Store.open(bogus)
    assert bogus.read_bytes() == before


def test_foreign_database_is_reported_and_untouched(tmp_path):
    foreign = tmp_path / "foreign.db"
    conn = sqlite3.connect(foreign)
    conn.execute("CREATE TABLE other (x)")
    conn.commit()
    conn.close()
    before = foreign.read_bytes()
    with pytest.raises(StorageError, match="not a recognised"):
        Store.open(foreign)
    assert foreign.read_bytes() == before


def test_newer_schema_is_reported_and_untouched(tmp_path):
    newer = tmp_path / "newer.db"
    conn = sqlite3.connect(newer)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION + 1}")
    conn.execute("CREATE TABLE t (x)")
    conn.commit()
    conn.close()
    before = newer.read_bytes()
    with pytest.raises(StorageError, match="newer version"):
        Store.open(newer)
    assert newer.read_bytes() == before


def test_unwritable_location_is_reported(tmp_path):
    blocker = tmp_path / "blocker"
    blocker.write_bytes(b"a file where a directory is needed")
    with pytest.raises(StorageError):
        Store.open(blocker / "sub" / "db.sqlite")


# -- registration -----------------------------------------------------------------


def test_add_registration_records_file_and_baseline(tmp_path, store):
    path = synthetic(tmp_path)
    record = store.add_registration(hash_file(path))
    assert record.file_name == "song.bin"
    assert record.path == os.path.abspath(path)
    assert record.size_bytes == 3
    assert record.baseline_sha256 == ABC
    assert record.baseline_created_at and record.registered_at
    assert record.status == STATUS_UNVERIFIED == "UNVERIFIED"
    assert store.get_by_path(path) == record


def test_baseline_rows_are_traceable(tmp_path, store, db_path):
    store.add_registration(hash_file(synthetic(tmp_path)))
    (row,) = rows(db_path, "baselines")
    _id, file_id, algorithm, sha, size, created_at, origin = row
    assert (algorithm, sha, size, origin) == ("SHA-256", ABC, 3, "initial_registration")
    assert created_at


def test_unregistered_file_is_not_found(tmp_path, store):
    assert store.get_by_path(synthetic(tmp_path)) is None


def test_registration_does_not_modify_the_file(tmp_path, store):
    path = synthetic(tmp_path, data=os.urandom(5000))
    before = (path.read_bytes(), os.stat(path).st_mtime_ns, sorted(os.listdir(tmp_path)))
    store.add_registration(hash_file(path))
    after = (path.read_bytes(), os.stat(path).st_mtime_ns, sorted(os.listdir(tmp_path)))
    assert before == after


def test_duplicate_registration_keeps_original_baseline(tmp_path, store, db_path):
    path = synthetic(tmp_path)
    first = store.add_registration(hash_file(path))
    different = fake_result(path, sha="0" * 64)
    with pytest.raises(AlreadyRegisteredError):
        store.add_registration(different)
    assert store.get_by_path(path) == first
    assert len(rows(db_path, "registered_files")) == 1
    assert len(rows(db_path, "baselines")) == 1
    assert rows(db_path, "baselines")[0][3] == ABC


def test_path_variants_refer_to_the_same_file(tmp_path, store):
    path = synthetic(tmp_path)
    store.add_registration(hash_file(path))
    variant = tmp_path / "." / "sub" / ".." / "song.bin"
    assert store.get_by_path(variant) is not None
    with pytest.raises(AlreadyRegisteredError):
        store.add_registration(fake_result(variant))


@pytest.mark.skipif(os.name != "nt", reason="Windows paths are case-insensitive")
def test_windows_paths_are_case_insensitive(tmp_path, store):
    path = synthetic(tmp_path, "Mixed.bin")
    store.add_registration(hash_file(path))
    assert store.get_by_path(str(path).upper()) is not None


def test_two_different_files_with_same_content_stay_independent(tmp_path, store, db_path):
    store.add_registration(hash_file(synthetic(tmp_path, "a.bin")))
    store.add_registration(hash_file(synthetic(tmp_path, "b.bin")))
    assert len(rows(db_path, "registered_files")) == 2
    assert len(rows(db_path, "baselines")) == 2


# -- failure / atomicity -------------------------------------------------------------


@pytest.mark.parametrize("bad_digest", ["xyz", "A" * 64, "a" * 63, ""])
def test_invalid_baseline_leaves_no_record(tmp_path, store, db_path, bad_digest):
    path = synthetic(tmp_path)
    with pytest.raises(StorageError):
        store.add_registration(fake_result(path, sha=bad_digest))
    assert rows(db_path, "registered_files") == []
    assert rows(db_path, "baselines") == []
    assert store.get_by_path(path) is None


def test_interrupted_transaction_rolls_back(tmp_path, store, db_path):
    with pytest.raises(KeyboardInterrupt):
        with store._transaction():
            store._conn.execute(
                "INSERT INTO registered_files (path, path_key, file_name, size_bytes, registered_at) "
                "VALUES ('p', 'k', 'n', 1, 't')"
            )
            raise KeyboardInterrupt
    assert rows(db_path, "registered_files") == []


def test_store_usable_after_failed_registration(tmp_path, store):
    path = synthetic(tmp_path)
    with pytest.raises(StorageError):
        store.add_registration(fake_result(path, sha="bad"))
    record = store.add_registration(hash_file(path))
    assert record.baseline_sha256 == ABC


# -- baseline / record protection ------------------------------------------------------


def test_baselines_cannot_be_updated_or_deleted(tmp_path, store):
    store.add_registration(hash_file(synthetic(tmp_path)))
    with pytest.raises(sqlite3.DatabaseError, match="cannot be changed"):
        store._conn.execute("UPDATE baselines SET sha256 = ?", ("f" * 64,))
    with pytest.raises(sqlite3.DatabaseError, match="cannot be deleted"):
        store._conn.execute("DELETE FROM baselines")
    with pytest.raises(sqlite3.DatabaseError, match="cannot be deleted"):
        store._conn.execute("DELETE FROM registered_files")
    assert store.get_by_path(tmp_path / "song.bin").baseline_sha256 == ABC


def test_registered_file_has_at_most_one_baseline(tmp_path, store):
    store.add_registration(hash_file(synthetic(tmp_path)))
    with pytest.raises(sqlite3.IntegrityError):
        store._conn.execute(
            "INSERT INTO baselines (file_id, algorithm, sha256, size_bytes, created_at, origin) "
            "VALUES (1, 'SHA-256', ?, 3, 't', 'initial_registration')",
            ("1" * 64,),
        )


# -- locations ---------------------------------------------------------------------------


def test_data_dir_override(monkeypatch, tmp_path):
    monkeypatch.setenv(DATA_DIR_ENV_VAR, str(tmp_path / "custom"))
    assert default_data_dir() == tmp_path / "custom"
    assert default_database_path() == tmp_path / "custom" / "hash_helper.db"


def test_default_data_dir_uses_localappdata(monkeypatch, tmp_path):
    monkeypatch.delenv(DATA_DIR_ENV_VAR, raising=False)
    monkeypatch.setenv("LOCALAPPDATA", str(tmp_path / "local"))
    assert default_data_dir() == tmp_path / "local" / "Hash-Helper"


def test_path_key_is_absolute_and_normalised(tmp_path):
    assert path_key(tmp_path / "a" / ".." / "f") == path_key(tmp_path / "f")
    assert os.path.isabs(path_key("relative.bin"))


# -- approved identity rules, init safety, append-only design ----------------------------


def test_path_key_uses_the_approved_formula(tmp_path):
    messy = str(tmp_path / "a" / ".." / "File.BIN").replace("\\", "/")
    assert path_key(messy) == os.path.normcase(os.path.normpath(os.path.abspath(messy)))


def test_path_spelling_variants_are_one_identity(tmp_path, store):
    path = synthetic(tmp_path)
    store.add_registration(hash_file(path))
    forward_slashes = str(path).replace("\\", "/")
    assert store.get_by_path(forward_slashes) is not None
    with pytest.raises(AlreadyRegisteredError):
        store.add_registration(fake_result(forward_slashes))


def test_symlinks_are_not_resolved(tmp_path, store):
    target = synthetic(tmp_path, "target.bin")
    link = tmp_path / "link.bin"
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        pytest.skip("symlink creation not permitted here")
    store.add_registration(hash_file(target))
    assert store.get_by_path(link) is None  # identity is the selected path
    store.add_registration(hash_file(link))  # registering the link path is a separate record
    assert store.get_by_path(link) is not None


def test_schema_initialisation_is_idempotent(db_path, store):
    store._initialize_schema(db_path)  # e.g. a second process lost the init race
    conn = sqlite3.connect(db_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION
    conn.close()


def test_corrupt_database_is_reported_and_untouched(tmp_path, db_path):
    Store.open(db_path).close()
    data = bytearray(db_path.read_bytes())
    data[100:200] = b"\xff" * 100  # damage the first page's header area
    db_path.write_bytes(bytes(data))
    before = db_path.read_bytes()
    with pytest.raises(StorageError):
        Store.open(db_path)
    assert db_path.read_bytes() == before


def test_database_missing_tables_is_reported(tmp_path):
    odd = tmp_path / "odd.db"
    conn = sqlite3.connect(odd)
    conn.execute(f"PRAGMA user_version = {SCHEMA_VERSION}")
    conn.execute("CREATE TABLE registered_files (id)")  # right version, wrong shape
    conn.commit()
    conn.close()
    before = odd.read_bytes()
    with pytest.raises(StorageError):
        Store.open(odd)
    assert odd.read_bytes() == before


def test_baseline_history_is_append_only_so_replacement_stays_possible(tmp_path, store, db_path):
    """Only one INITIAL baseline per file, yet nothing in the design needs updates or deletes:
    a future authorized replacement can add a new row and keep the old one as history."""
    store.add_registration(hash_file(synthetic(tmp_path)))
    conn = store._conn
    indexes = {r[1] for r in conn.execute("PRAGMA index_list(baselines)")}
    assert "baselines_one_initial_per_file" in indexes
    with pytest.raises(sqlite3.IntegrityError):  # second initial baseline refused
        conn.execute(
            "INSERT INTO baselines (file_id, algorithm, sha256, size_bytes, created_at, origin) "
            "VALUES (1, 'SHA-256', ?, 3, 't', 'initial_registration')",
            ("1" * 64,),
        )


def test_rollback_after_sqlite_already_rolled_back(tmp_path, store, db_path):
    with pytest.raises(RuntimeError):
        with store._transaction():
            store._conn.execute("ROLLBACK")  # simulate SQLite having aborted the transaction itself
            raise RuntimeError("original error must not be masked")
    assert rows(db_path, "registered_files") == []


def test_test_environment_never_points_at_real_user_data(isolated_user_data):
    assert str(default_data_dir()).startswith(str(isolated_user_data))
    assert str(default_database_path()).startswith(str(isolated_user_data))


# -- schema versioning ---------------------------------------------------------------------

OLD_V1_SCHEMA = """
CREATE TABLE registered_files (
    id INTEGER PRIMARY KEY, path TEXT NOT NULL, path_key TEXT NOT NULL UNIQUE,
    file_name TEXT NOT NULL, size_bytes INTEGER NOT NULL, registered_at TEXT NOT NULL);
CREATE TABLE baselines (
    id INTEGER PRIMARY KEY, file_id INTEGER NOT NULL UNIQUE REFERENCES registered_files(id),
    algorithm TEXT NOT NULL, sha256 TEXT NOT NULL, size_bytes INTEGER NOT NULL,
    created_at TEXT NOT NULL, origin TEXT NOT NULL);
"""


def test_current_schema_version_is_7(db_path, store):
    conn = sqlite3.connect(db_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 7
    conn.close()


def test_earlier_development_schema_is_rejected_not_migrated(tmp_path):
    old = tmp_path / "old_v1.db"
    conn = sqlite3.connect(old)
    conn.executescript(OLD_V1_SCHEMA)
    conn.execute("INSERT INTO registered_files VALUES (1, 'p', 'k', 'n', 3, 't')")
    conn.execute("INSERT INTO baselines VALUES (1, 1, 'SHA-256', ?, 3, 't', 'initial_registration')", (ABC,))
    conn.execute("PRAGMA user_version = 1")
    conn.commit()
    conn.close()
    before = old.read_bytes()
    with pytest.raises(StorageError, match="older, unsupported schema"):
        Store.open(old)
    assert old.read_bytes() == before  # not modified, migrated, or reset


def test_current_version_with_missing_protections_is_rejected(tmp_path, db_path):
    Store.open(db_path).close()
    conn = sqlite3.connect(db_path)
    conn.execute("DROP TRIGGER baselines_no_update")
    conn.commit()
    conn.close()
    before = db_path.read_bytes()
    with pytest.raises(StorageError, match="baselines_no_update"):
        Store.open(db_path)
    assert db_path.read_bytes() == before


def test_failed_commit_does_not_leave_transaction_open(store, monkeypatch):
    real = store._conn

    class FailingCommit:
        def __init__(self, conn):
            self._c = conn

        def execute(self, sql, *a):
            if sql == "COMMIT":
                raise sqlite3.OperationalError("disk I/O error")
            return self._c.execute(sql, *a)

        def __getattr__(self, name):
            return getattr(self._c, name)

    store._conn = FailingCommit(real)
    with pytest.raises(sqlite3.OperationalError):
        with store._transaction():
            real.execute(
                "INSERT INTO registered_files (path, path_key, file_name, size_bytes, registered_at) "
                "VALUES ('p', 'k', 'n', 1, 't')"
            )
    store._conn = real
    assert not real.in_transaction
    assert real.execute("SELECT count(*) FROM registered_files").fetchone()[0] == 0


def test_registration_result_does_not_depend_on_a_read_back(tmp_path, store, monkeypatch):
    path = synthetic(tmp_path)

    def broken_read(*a, **k):
        raise StorageError("read failed")

    monkeypatch.setattr(store, "get_by_path", broken_read)
    record = store.add_registration(hash_file(path))  # must still report the committed registration
    monkeypatch.undo()
    assert store.get_by_path(path) == record


# -- listing registered files (read-only) ---------------------------------------------------


def test_list_registered_empty(store):
    assert store.list_registered() == []


def test_list_registered_returns_all_in_registration_order(tmp_path, store):
    a = store.add_registration(hash_file(synthetic(tmp_path, "a.bin", b"abc")))
    b = store.add_registration(hash_file(synthetic(tmp_path, "b.bin", b"hello")))
    records = store.list_registered()
    assert records == [a, b]
    assert [r.file_name for r in records] == ["a.bin", "b.bin"]
    assert all(r.baseline_sha256 and r.status == "UNVERIFIED" for r in records)


def test_listing_does_not_write(tmp_path, store, db_path):
    store.add_registration(hash_file(synthetic(tmp_path)))
    before, changes = rows(db_path, "baselines"), store._conn.total_changes
    store.list_registered()
    assert rows(db_path, "baselines") == before
    assert store._conn.total_changes == changes


def test_listing_failure_is_reported(store, monkeypatch):
    real = store._conn

    class Broken:
        def execute(self, *a, **k):
            raise sqlite3.OperationalError("disk I/O error")

    store._conn = Broken()
    try:
        with pytest.raises(StorageError, match="Could not read"):
            store.list_registered()
    finally:
        store._conn = real  # so the fixture can close the real connection


# -- registration WITHOUT a baseline ----------------------------------------------------------


def test_register_without_baseline_records_file_only(tmp_path, store, db_path):
    path = synthetic(tmp_path, "plain.bin", b"hello")
    record = store.add_registration_without_baseline(path, 5)
    assert record.file_name == "plain.bin" and record.path == os.path.abspath(path)
    assert record.size_bytes == 5 and record.registered_at
    assert record.baseline_sha256 is None and record.baseline_created_at is None
    assert record.status == "UNVERIFIED"
    assert store.get_by_path(path) == record
    assert len(rows(db_path, "registered_files")) == 1
    assert rows(db_path, "baselines") == []  # never an implicit baseline


def test_register_without_baseline_never_reads_the_file(tmp_path, store):
    missing = tmp_path / "does_not_exist.bin"  # a read would fail: only the path and a size are used
    record = store.add_registration_without_baseline(missing, 123)
    assert record.size_bytes == 123 and record.baseline_sha256 is None


def test_register_without_baseline_only_inserts_a_file_row(tmp_path, store):
    inserted = []

    def authorizer(action, table, *rest):
        if action == sqlite3.SQLITE_INSERT:
            inserted.append(table)
        return sqlite3.SQLITE_OK

    store._conn.set_authorizer(authorizer)
    try:
        store.add_registration_without_baseline(synthetic(tmp_path), 3)
    finally:
        store._conn.set_authorizer(None)
    assert inserted == ["registered_files", "activity_log"]  # and its activity entry


def test_registration_without_baseline_persists_across_reopen(tmp_path, db_path):
    path = synthetic(tmp_path)
    first = Store.open(db_path)
    first.add_registration_without_baseline(path, 3)
    first.close()
    second = Store.open(db_path)
    try:
        record = second.get_by_path(path)
        assert record is not None and record.baseline_sha256 is None
        assert [r.file_name for r in second.list_registered()] == ["song.bin"]
    finally:
        second.close()


def test_duplicate_without_baseline_is_refused_and_leaves_record_alone(tmp_path, store, db_path):
    path = synthetic(tmp_path)
    first = store.add_registration_without_baseline(path, 3)
    with pytest.raises(AlreadyRegisteredError):
        store.add_registration_without_baseline(path, 99)
    assert store.get_by_path(path) == first
    assert len(rows(db_path, "registered_files")) == 1


def test_existing_baseline_registration_is_never_touched(tmp_path, store, db_path):
    path = synthetic(tmp_path)
    with_baseline = store.add_registration(hash_file(path))
    before = (rows(db_path, "registered_files"), rows(db_path, "baselines"))
    with pytest.raises(AlreadyRegisteredError):
        store.add_registration_without_baseline(path, 3)
    assert (rows(db_path, "registered_files"), rows(db_path, "baselines")) == before
    assert store.get_by_path(path) == with_baseline


def test_baseline_registration_cannot_add_a_baseline_to_an_unbaselined_file(tmp_path, store, db_path):
    """Registering with a baseline later must not silently create one for an existing record."""
    path = synthetic(tmp_path)
    store.add_registration_without_baseline(path, 3)
    with pytest.raises(AlreadyRegisteredError):
        store.add_registration(hash_file(path))
    assert rows(db_path, "baselines") == []
    assert store.get_by_path(path).baseline_sha256 is None


def test_failed_registration_without_baseline_leaves_no_record(tmp_path, store, db_path):
    with pytest.raises(StorageError):
        store.add_registration_without_baseline(synthetic(tmp_path), -1)  # violates the size check
    assert rows(db_path, "registered_files") == [] and rows(db_path, "baselines") == []
    assert store.add_registration_without_baseline(synthetic(tmp_path), 3).baseline_sha256 is None


def test_both_kinds_are_listed_together(tmp_path, store):
    store.add_registration(hash_file(synthetic(tmp_path, "with.bin")))
    store.add_registration_without_baseline(synthetic(tmp_path, "without.bin"), 3)
    records = store.list_registered()
    assert [(r.file_name, r.baseline_sha256 is not None) for r in records] == [
        ("with.bin", True),
        ("without.bin", False),
    ]
    assert all(r.status == "UNVERIFIED" for r in records)


# -- creating the initial baseline for an existing registration ---------------------------------

from hash_helper.storage import BaselineExistsError, NotRegisteredError  # noqa: E402


def unbaselined(tmp_path, store, name="late.bin", data=b"abc"):
    path = synthetic(tmp_path, name, data)
    return path, store.add_registration_without_baseline(path, len(data))


def test_add_initial_baseline_keeps_the_registration_and_adds_the_baseline(tmp_path, store, db_path):
    path, registered = unbaselined(tmp_path, store)
    files_before = rows(db_path, "registered_files")
    record = store.add_initial_baseline(registered.id, hash_file(path))
    # identity and registration data are untouched
    assert (record.id, record.path, record.file_name, record.size_bytes, record.registered_at) == (
        registered.id, registered.path, registered.file_name, registered.size_bytes, registered.registered_at)
    assert rows(db_path, "registered_files") == files_before
    # the baseline is new, traceable, and the record is now verifiable
    assert record.baseline_sha256 == ABC and record.baseline_size_bytes == 3
    assert record.baseline_created_at and record.status == "UNVERIFIED"
    (row,) = rows(db_path, "baselines")
    assert row[1:5] == (registered.id, "SHA-256", ABC, 3) and row[6] == "explicit_later_creation"
    assert store.get_by_path(path) == record


def test_baseline_may_be_created_for_a_file_that_changed_size_since_registration(tmp_path, store):
    path, registered = unbaselined(tmp_path, store, data=b"abc")
    path.write_bytes(b"hello world")  # the test's own file grows before the baseline is authorized
    record = store.add_initial_baseline(registered.id, hash_file(path))
    assert record.size_bytes == 3  # the registration record is untouched
    assert record.baseline_size_bytes == 11  # the baseline records the size it was made from


def test_initial_baseline_persists_across_reopen(tmp_path, db_path):
    path = synthetic(tmp_path)
    first = Store.open(db_path)
    registered = first.add_registration_without_baseline(path, 3)
    first.add_initial_baseline(registered.id, hash_file(path))
    first.close()
    second = Store.open(db_path)
    try:
        record = second.get_by_path(path)
        assert record.id == registered.id and record.baseline_sha256 == ABC
        assert second.list_registered() == [record]
    finally:
        second.close()


def test_unknown_registration_is_rejected(tmp_path, store, db_path):
    with pytest.raises(NotRegisteredError):
        store.add_initial_baseline(999, hash_file(synthetic(tmp_path)))
    assert rows(db_path, "baselines") == [] and rows(db_path, "registered_files") == []


def test_existing_baseline_is_never_replaced(tmp_path, store, db_path):
    path = synthetic(tmp_path)
    registered = store.add_registration(hash_file(path))
    before = rows(db_path, "baselines")
    other = HashResult(path=path, size=3, sha256="f" * 64)
    with pytest.raises(BaselineExistsError):
        store.add_initial_baseline(registered.id, other)
    assert rows(db_path, "baselines") == before
    assert store.get_by_path(path).baseline_sha256 == ABC


def test_second_attempt_after_success_is_a_safe_duplicate_rejection(tmp_path, store, db_path):
    path, registered = unbaselined(tmp_path, store)
    store.add_initial_baseline(registered.id, hash_file(path))
    before = rows(db_path, "baselines")
    with pytest.raises(BaselineExistsError):
        store.add_initial_baseline(registered.id, hash_file(path))
    assert rows(db_path, "baselines") == before and len(before) == 1


def test_a_different_file_cannot_supply_the_baseline(tmp_path, store, db_path):
    path, registered = unbaselined(tmp_path, store, "registered.bin")
    impostor = synthetic(tmp_path, "other.bin", b"abc")  # same content, different path
    with pytest.raises(StorageError, match="not the registered file"):
        store.add_initial_baseline(registered.id, hash_file(impostor))
    assert rows(db_path, "baselines") == []
    assert store.get_by_path(path).baseline_sha256 is None


def test_other_spellings_of_the_registered_path_are_accepted(tmp_path, store):
    path, registered = unbaselined(tmp_path, store)
    variant = str(path).replace("\\", "/")
    record = store.add_initial_baseline(registered.id, hash_file(variant))
    assert record.baseline_sha256 == ABC


@pytest.mark.parametrize("bad_digest", ["xyz", "A" * 64, "a" * 63, ""])
def test_invalid_baseline_leaves_the_registration_intact_and_baseline_free(tmp_path, store, db_path, bad_digest):
    path, registered = unbaselined(tmp_path, store)
    with pytest.raises(StorageError):
        store.add_initial_baseline(registered.id, HashResult(path=path, size=3, sha256=bad_digest))
    assert rows(db_path, "baselines") == []
    assert store.get_by_path(path) is not None and store.get_by_path(path).baseline_sha256 is None


class _FailOn:
    """Connection wrapper that makes one kind of statement fail."""

    def __init__(self, conn, prefix, error):
        self._c, self._prefix, self._error = conn, prefix, error

    def execute(self, sql, *args):
        if sql.startswith(self._prefix):
            raise self._error
        return self._c.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._c, name)


@pytest.mark.parametrize("error", [sqlite3.OperationalError("database or disk is full"), KeyboardInterrupt()])
def test_failure_or_interruption_while_inserting_rolls_back(tmp_path, store, db_path, error):
    path, registered = unbaselined(tmp_path, store)
    real = store._conn
    store._conn = _FailOn(real, "INSERT INTO baselines", error)
    try:
        with pytest.raises((StorageError, KeyboardInterrupt)):
            store.add_initial_baseline(registered.id, hash_file(path))
    finally:
        store._conn = real
    assert not real.in_transaction
    assert rows(db_path, "baselines") == []
    assert store.add_initial_baseline(registered.id, hash_file(path)).baseline_sha256 == ABC  # usable after


def test_a_conflicting_baseline_appearing_mid_operation_is_rejected_and_rolled_back(tmp_path, store, db_path):
    path, registered = unbaselined(tmp_path, store)
    real = store._conn

    class Racer(_FailOn):
        def execute(self, sql, *args):
            if sql.startswith("INSERT INTO baselines"):  # "another instance" wins just before us
                self._c.execute(
                    "INSERT INTO baselines (file_id, algorithm, sha256, size_bytes, created_at, origin) "
                    "VALUES (?, 'SHA-256', ?, 3, 't', 'initial_registration')", (registered.id, "1" * 64))
            return self._c.execute(sql, *args)

    store._conn = Racer(real, "", None)
    try:
        with pytest.raises(BaselineExistsError):
            store.add_initial_baseline(registered.id, hash_file(path))
    finally:
        store._conn = real
    assert not real.in_transaction and rows(db_path, "baselines") == []


def test_only_a_baseline_row_is_inserted_and_nothing_is_updated_or_deleted(tmp_path, store):
    path, registered = unbaselined(tmp_path, store)
    seen = []

    def authorizer(action, table, *rest):
        if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE):
            seen.append((action, table))
        return sqlite3.SQLITE_OK

    store._conn.set_authorizer(authorizer)
    try:
        store.add_initial_baseline(registered.id, hash_file(path))
    finally:
        store._conn.set_authorizer(None)
    assert seen == [(sqlite3.SQLITE_INSERT, "baselines"), (sqlite3.SQLITE_INSERT, "activity_log")]


def test_created_baselines_stay_protected(tmp_path, store):
    path, registered = unbaselined(tmp_path, store)
    store.add_initial_baseline(registered.id, hash_file(path))
    with pytest.raises(sqlite3.DatabaseError, match="cannot be changed"):
        store._conn.execute("UPDATE baselines SET sha256 = ?", ("f" * 64,))
    with pytest.raises(sqlite3.DatabaseError, match="cannot be deleted"):
        store._conn.execute("DELETE FROM baselines")
    assert store.get_by_path(path).baseline_sha256 == ABC


def test_list_includes_baseline_size(tmp_path, store):
    path, registered = unbaselined(tmp_path, store)
    assert store.list_registered()[0].baseline_size_bytes is None
    store.add_initial_baseline(registered.id, hash_file(path))
    assert store.list_registered()[0].baseline_size_bytes == 3


# -- baseline origins and the schema 2 -> 3 migration --------------------------------------------

import subprocess  # noqa: E402
import sys  # noqa: E402
from pathlib import Path  # noqa: E402

from hash_helper import storage  # noqa: E402
from v2_database import HELLO, V2_BASELINES, V2_FILES, build_v2_database, logical_dump  # noqa: E402

INSERT_BASELINE = (
    "INSERT INTO baselines (file_id, algorithm, sha256, size_bytes, created_at, origin) "
    "VALUES (?, 'SHA-256', ?, 3, 't', ?)"
)


def origins(db_path):
    return [r[0] for r in sqlite3.connect(db_path).execute("SELECT origin FROM baselines ORDER BY id")]


# fresh databases

def test_fresh_database_is_created_directly_at_the_new_version(db_path, store):
    assert logical_dump(db_path)["version"] == SCHEMA_VERSION == 7
    assert store.migrated_from is None


def test_fresh_database_accepts_exactly_the_two_origins(tmp_path, store):
    a = store.add_registration_without_baseline(synthetic(tmp_path, "a.bin"), 3)
    b = store.add_registration_without_baseline(synthetic(tmp_path, "b.bin"), 3)
    store._conn.execute(INSERT_BASELINE, (a.id, "1" * 64, "initial_registration"))
    store._conn.execute(INSERT_BASELINE, (b.id, "2" * 64, "explicit_later_creation"))
    c = store.add_registration_without_baseline(synthetic(tmp_path, "c.bin"), 3)
    for bad in ("replacement", "", "INITIAL_REGISTRATION", "explicit_later"):
        with pytest.raises(sqlite3.IntegrityError):
            store._conn.execute(INSERT_BASELINE, (c.id, "3" * 64, bad))


def test_the_two_origins_can_never_both_exist_for_one_file(tmp_path, store):
    """Both origins mean "the initial baseline": a later creation must never sit next to an original."""
    registered = store.add_registration(hash_file(synthetic(tmp_path)))
    for origin in ("initial_registration", "explicit_later_creation"):
        with pytest.raises(sqlite3.IntegrityError):
            store._conn.execute(INSERT_BASELINE, (registered.id, "9" * 64, origin))
    assert store.get_by_path(tmp_path / "song.bin").baseline_sha256 == ABC


# each workflow records its own provenance

def test_registration_with_baseline_records_initial_registration(tmp_path, store, db_path):
    store.add_registration(hash_file(synthetic(tmp_path)))
    assert origins(db_path) == ["initial_registration"]


def test_later_explicit_creation_records_explicit_later_creation(tmp_path, store, db_path):
    path = synthetic(tmp_path)
    registered = store.add_registration_without_baseline(path, 3)
    store.add_initial_baseline(registered.id, hash_file(path))
    assert origins(db_path) == ["explicit_later_creation"]


def test_both_workflows_side_by_side_record_their_own_origin(tmp_path, store, db_path):
    store.add_registration(hash_file(synthetic(tmp_path, "now.bin")))
    later_path = synthetic(tmp_path, "later.bin")
    later = store.add_registration_without_baseline(later_path, 3)
    store.add_initial_baseline(later.id, hash_file(later_path))
    assert origins(db_path) == ["initial_registration", "explicit_later_creation"]


def test_registration_without_baseline_creates_no_origin_at_all(tmp_path, store, db_path):
    store.add_registration_without_baseline(synthetic(tmp_path), 3)
    assert origins(db_path) == []


# protections survive on the new schema

def test_append_only_protections_hold_for_both_origins(tmp_path, store):
    a = synthetic(tmp_path, "a.bin")
    store.add_registration(hash_file(a))
    b = synthetic(tmp_path, "b.bin")
    later = store.add_registration_without_baseline(b, 3)
    store.add_initial_baseline(later.id, hash_file(b))
    with pytest.raises(sqlite3.DatabaseError, match="cannot be changed"):
        store._conn.execute("UPDATE baselines SET origin = 'initial_registration'")
    with pytest.raises(sqlite3.DatabaseError, match="cannot be deleted"):
        store._conn.execute("DELETE FROM baselines")
    with pytest.raises(sqlite3.DatabaseError, match="cannot be deleted"):
        store._conn.execute("DELETE FROM registered_files")


# migrating a populated version-2 database

@pytest.fixture
def v2_path(tmp_path):
    path = tmp_path / "v2" / "hash_helper.db"
    path.parent.mkdir()
    build_v2_database(path)
    return path


def test_v2_database_migrates_and_keeps_every_record_unchanged(v2_path):
    before = logical_dump(v2_path)
    assert before["version"] == 2
    store = Store.open(v2_path)
    try:
        assert store.migrated_from == 2
    finally:
        store.close()
    after = logical_dump(v2_path)
    assert after["version"] == 7  # migrated 2 -> 3 -> 4 -> 5 -> 6 -> 7
    assert after["files"] == before["files"] == [tuple(f) for f in V2_FILES]  # registrations untouched
    assert after["baselines"] == before["baselines"] == [tuple(b) for b in V2_BASELINES]  # hashes, timestamps, ids
    assert [b[6] for b in after["baselines"]] == ["initial_registration", "initial_registration"]
    assert after["objects"] == logical_dump_fresh_objects(v2_path.parent)  # same structure as a fresh database


def logical_dump_fresh_objects(directory):
    fresh = Store.open(directory / "fresh_reference.db")
    fresh.close()
    return logical_dump(directory / "fresh_reference.db")["objects"]


def test_migrated_database_has_the_new_constraint_and_all_protections(v2_path, tmp_path):
    Store.open(v2_path).close()
    conn = sqlite3.connect(v2_path)
    conn.execute("PRAGMA foreign_keys = ON")
    try:
        # b.bin (id 2) has no baseline: both new-origin and existing-origin rows are now accepted
        conn.execute(INSERT_BASELINE, (2, "7" * 64, "explicit_later_creation"))
        # one initial baseline per file, across both origins
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(INSERT_BASELINE, (1, "7" * 64, "explicit_later_creation"))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(INSERT_BASELINE, (3, "7" * 64, "initial_registration"))
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(INSERT_BASELINE, (2, "8" * 64, "bogus"))
        with pytest.raises(sqlite3.IntegrityError):  # the foreign key still holds
            conn.execute(INSERT_BASELINE, (99, "8" * 64, "initial_registration"))
        with pytest.raises(sqlite3.DatabaseError, match="cannot be changed"):
            conn.execute("UPDATE baselines SET sha256 = ?", ("f" * 64,))
        with pytest.raises(sqlite3.DatabaseError, match="cannot be deleted"):
            conn.execute("DELETE FROM baselines")
        with pytest.raises(sqlite3.DatabaseError, match="cannot be deleted"):
            conn.execute("DELETE FROM registered_files")
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    finally:
        conn.close()


def test_both_workflows_work_on_a_migrated_database(v2_path, tmp_path):
    store = Store.open(v2_path)
    try:
        # the file registered without a baseline can now be given one (new origin)
        b = tmp_path / "b.bin"
        b.write_bytes(b"hello")
        store._conn.execute("UPDATE registered_files SET path_key = ?, path = ? WHERE id = 2",
                            (storage.path_key(b), str(b)))
        record = store.add_initial_baseline(2, hash_file(b))
        assert record.baseline_sha256 == HELLO
        # and a brand-new registration with a baseline records the original origin
        d = tmp_path / "d.bin"
        d.write_bytes(b"abc")
        store.add_registration(hash_file(d))
        # existing baselines are listed and unchanged
        by_name = {r.file_name: r for r in store.list_registered()}
        assert by_name["a.bin"].baseline_sha256 == ABC and by_name["c.bin"].baseline_sha256 == HELLO
    finally:
        store.close()
    assert origins(v2_path) == ["initial_registration", "initial_registration", "explicit_later_creation", "initial_registration"]


def test_migration_happens_once(v2_path):
    Store.open(v2_path).close()
    again = Store.open(v2_path)
    try:
        assert again.migrated_from is None
    finally:
        again.close()
    assert logical_dump(v2_path)["version"] == 7


def test_empty_v2_database_migrates(tmp_path):
    path = tmp_path / "empty_v2.db"
    conn = sqlite3.connect(path)
    from v2_database import V2_SCHEMA

    conn.executescript(V2_SCHEMA)
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    conn.close()
    store = Store.open(path)
    store.close()
    assert logical_dump(path)["version"] == 7 and logical_dump(path)["baselines"] == []


# a failed or interrupted migration leaves the database exactly as it was

class _Injector:
    def __init__(self, conn, prefix, error=None, replacement=None):
        self._c, self._prefix, self._error, self._replacement = conn, prefix, error, replacement

    def execute(self, sql, *args):
        if sql.lstrip().startswith(self._prefix):
            if self._error is not None:
                raise self._error
            return self._c.execute(self._replacement)  # silently do something else instead
        return self._c.execute(sql, *args)

    def __getattr__(self, name):
        return getattr(self._c, name)


STEPS = [
    "CREATE TABLE baselines_v3",
    "INSERT INTO baselines_v3",
    "DROP TABLE baselines",
    "ALTER TABLE baselines_v3",
    "CREATE UNIQUE INDEX",
    "CREATE TRIGGER baselines_no_update",
    "CREATE TRIGGER baselines_no_delete",
    "PRAGMA foreign_key_check",
    "PRAGMA user_version = 3",
]


@pytest.mark.parametrize("step", STEPS)
@pytest.mark.parametrize("error", [sqlite3.OperationalError("disk I/O error"), KeyboardInterrupt()],
                         ids=["failure", "interrupt"])
def test_a_failure_at_any_step_rolls_back_completely(v2_path, monkeypatch, step, error):
    before = logical_dump(v2_path)
    real_connect = sqlite3.connect
    with monkeypatch.context() as m:
        m.setattr(storage.sqlite3, "connect", lambda *a, **k: _Injector(real_connect(*a, **k), step, error))
        with pytest.raises((StorageError, KeyboardInterrupt)):
            Store.open(v2_path)
    assert logical_dump(v2_path) == before  # still a complete, untouched version-2 database
    assert logical_dump(v2_path)["version"] == 2
    reopened = Store.open(v2_path)  # and the migration still works afterwards
    try:
        assert reopened.migrated_from == 2
    finally:
        reopened.close()
    assert logical_dump(v2_path)["baselines"] == before["baselines"]


def test_a_copy_that_does_not_match_is_detected_and_rolled_back(v2_path, monkeypatch):
    before = logical_dump(v2_path)
    real_connect = sqlite3.connect
    with monkeypatch.context() as m:
        # make the copy step quietly copy nothing, as a corrupted copy would
        m.setattr(storage.sqlite3, "connect",
                  lambda *a, **k: _Injector(real_connect(*a, **k), "INSERT INTO baselines_v3", None, "SELECT 1"))
        with pytest.raises(StorageError, match="did not match"):
            Store.open(v2_path)
    assert logical_dump(v2_path) == before


def test_a_hard_crash_in_the_middle_of_the_migration_leaves_a_recoverable_database(v2_path):
    before = logical_dump(v2_path)
    src = Path(storage.__file__).resolve().parent.parent
    child = (
        "import os, sqlite3, sys\n"
        f"sys.path.insert(0, {str(src)!r})\n"
        "from hash_helper import storage\n"
        "real = sqlite3.connect\n"
        "class Crash:\n"
        "    def __init__(self, c): self._c = c\n"
        "    def execute(self, sql, *a):\n"
        "        if sql.lstrip().startswith('ALTER TABLE baselines_v3'): os._exit(7)  # power loss after the DROP\n"
        "        return self._c.execute(sql, *a)\n"
        "    def __getattr__(self, n): return getattr(self._c, n)\n"
        "storage.sqlite3.connect = lambda *a, **k: Crash(real(*a, **k))\n"
        "storage.Store.open(sys.argv[1])\n"
    )
    result = subprocess.run([sys.executable, "-I", "-c", child, str(v2_path)], capture_output=True, timeout=60)
    assert result.returncode == 7, result.stderr.decode()
    assert logical_dump(v2_path) == before  # SQLite rolled the half-finished upgrade back
    store = Store.open(v2_path)
    try:
        assert store.migrated_from == 2
    finally:
        store.close()
    assert logical_dump(v2_path)["baselines"] == before["baselines"]


# unsupported, corrupt, foreign and tampered databases are still rejected untouched

def test_version_2_database_missing_protections_is_rejected_not_migrated(v2_path):
    conn = sqlite3.connect(v2_path)
    conn.execute("DROP TRIGGER baselines_no_delete")
    conn.commit()
    conn.close()
    before = v2_path.read_bytes()
    with pytest.raises(StorageError, match="baselines_no_delete"):
        Store.open(v2_path)
    assert v2_path.read_bytes() == before and logical_dump(v2_path)["version"] == 2


def test_version_2_database_with_the_wrong_shape_is_rejected_not_migrated(tmp_path):
    odd = tmp_path / "odd_v2.db"
    conn = sqlite3.connect(odd)
    conn.execute("CREATE TABLE registered_files (id)")
    conn.execute("CREATE TABLE other (x)")
    conn.execute("PRAGMA user_version = 2")
    conn.commit()
    conn.close()
    before = odd.read_bytes()
    with pytest.raises(StorageError):
        Store.open(odd)
    assert odd.read_bytes() == before


def test_unsupported_older_foreign_newer_and_corrupt_databases_are_still_rejected(tmp_path):
    cases = {}
    older = tmp_path / "v1.db"
    c = sqlite3.connect(older)
    c.execute("CREATE TABLE registered_files (id)")
    c.execute("PRAGMA user_version = 1")
    c.commit(); c.close()
    cases[older] = "older, unsupported"
    newer = tmp_path / "v99.db"
    c = sqlite3.connect(newer)
    c.execute("CREATE TABLE t (x)")
    c.execute("PRAGMA user_version = 99")
    c.commit(); c.close()
    cases[newer] = "newer version"
    foreign = tmp_path / "foreign.db"
    c = sqlite3.connect(foreign)
    c.execute("CREATE TABLE something (x)")
    c.commit(); c.close()
    cases[foreign] = "not a recognised"
    corrupt = tmp_path / "corrupt.db"
    corrupt.write_bytes(b"definitely not a sqlite database" * 100)
    cases[corrupt] = "could not be"
    for path, message in cases.items():
        before = path.read_bytes()
        with pytest.raises(StorageError, match=message):
            Store.open(path)
        assert path.read_bytes() == before, path.name  # never modified, migrated, reset or replaced
