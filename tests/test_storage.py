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


def test_current_schema_version_is_2(db_path, store):
    conn = sqlite3.connect(db_path)
    assert conn.execute("PRAGMA user_version").fetchone()[0] == SCHEMA_VERSION == 2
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
    assert inserted == ["registered_files"]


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
