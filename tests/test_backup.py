"""Backups (U10a), module level: the schema 5 -> 6 migration, the mandatory pre-migration safety copy, creating a backup,
cancelling it at every stage, strict manifests, schema-aware validation, and read-only discovery.

Synthetic databases and temporary directories only; nothing here reads a real library or the real data folder."""

import hashlib
import json
import os
import sqlite3
import threading
from types import SimpleNamespace

import pytest

from history_support import HISTORY_TABLES, build_v3_database, full_dump, rows
from test_history_view import build_every_kind
from v2_database import build_v2_database
from hash_helper import activity as A
from hash_helper import backup, storage
from hash_helper.storage import SCHEMA_VERSION, StorageError, Store

CORE = ["registered_files", "baselines", *HISTORY_TABLES]


@pytest.fixture
def db_path(tmp_path):
    return tmp_path / "data" / "hash_helper.db"


@pytest.fixture
def store(db_path):
    s = Store.open(db_path)
    yield s
    s.close()


@pytest.fixture
def dest(tmp_path):
    folder = tmp_path / "backups"
    folder.mkdir()
    return folder


def listing(folder):
    return sorted(p.name for p in folder.iterdir())


def snapshot(folder):
    """Every file's bytes and modification time: proof that nothing was written, replaced or removed."""
    return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in folder.iterdir() if p.is_file()}


def make_v4(path):
    conn = sqlite3.connect(path)
    conn.execute("DROP TABLE activity_log")
    conn.execute("PRAGMA user_version = 4")
    conn.commit()
    conn.close()


def make_v5(path):
    """A genuine schema-5 database: the activity log as schema 5 defined it (four categories), marked as version 5."""
    conn = sqlite3.connect(path)
    kept = conn.execute(f"SELECT {storage._ACTIVITY_COLUMNS} FROM activity_log ORDER BY id").fetchall()
    conn.execute("DROP TABLE activity_log")
    for statement in storage._ACTIVITY_SCHEMA_V5:
        conn.execute(statement)
    conn.executemany(f"INSERT INTO activity_log ({storage._ACTIVITY_COLUMNS}) VALUES (?,?,?,?,?,?,?,?,?,?)", kept)
    conn.execute("PRAGMA user_version = 5")
    conn.commit()
    conn.close()


def populated(db_path, tmp_path):
    s = Store.open(db_path)
    build_every_kind(s, tmp_path)
    s.close()


def safety_folder(db_path):
    return db_path.parent / backup.SAFETY_FOLDER_NAME


def make_backup(store, dest, kind=backup.KIND_MANUAL, **kwargs):
    return backup.create_backup(store._conn, dest, kind, **kwargs)


# -- schema checks, per version ----------------------------------------------------------------------------------------------------


def test_every_supported_schema_is_checked_against_its_own_structure(db_path):
    Store.open(db_path).close()
    conn = sqlite3.connect(db_path)
    assert storage.schema_problems(conn, 7) == [] and storage.schema_problems(conn, 6) == []
    conn.close()
    make_v5(db_path)
    conn = sqlite3.connect(db_path)
    assert storage.schema_problems(conn, 5) == []  # sound for its own schema
    assert storage.schema_problems(conn, 6) == ["activity_log (the permitted categories)"]  # but not the current one
    conn.close()
    make_v4(db_path)
    conn = sqlite3.connect(db_path)
    assert storage.schema_problems(conn, 4) == []
    assert "activity_log" in storage.schema_problems(conn, 5)
    conn.close()
    assert storage.SUPPORTED_SCHEMA_VERSIONS == frozenset({2, 3, 4, 5, 6, 7})


def test_a_missing_protection_is_named_for_the_backups_own_version(db_path):
    Store.open(db_path).close()
    conn = sqlite3.connect(db_path)
    conn.execute("DROP TRIGGER baselines_no_update")
    assert storage.schema_problems(conn, 6) == ["baselines_no_update"]
    conn.close()


# -- schema 5 -> 6 ----------------------------------------------------------------------------------------------------------------------


def test_the_5_to_6_migration_keeps_every_entry_and_the_insert_only_protections(db_path, tmp_path):
    populated(db_path, tmp_path)
    s = Store.open(db_path)
    s.record_activity(A.NewActivity(A.CATEGORY_ERROR, A.EV_FILE_UNREADABLE, A.OUTCOME_FAILED, "kept", path="C:/x", detail="d"))
    s.close()
    make_v5(db_path)
    before = full_dump(db_path, ["activity_log", *CORE])["rows"]
    assert before["activity_log"]
    probe = sqlite3.connect(db_path, isolation_level=None)
    with pytest.raises(sqlite3.IntegrityError):  # a real schema 5: the new categories are not allowed yet
        probe.execute(
            "INSERT INTO activity_log (occurred_at, category, event, outcome, message) VALUES ('t', 'backup', 'e', 'failed', 'm')")
    probe.close()
    migrated = Store.open(db_path)
    try:
        assert migrated.migrated_from == 5
        for category in (A.CATEGORY_BACKUP, A.CATEGORY_RECOVERY, A.CATEGORY_RETENTION):
            migrated.record_activity(A.NewActivity(category, "x.y", A.OUTCOME_COMPLETED, "now allowed"))
        with pytest.raises(StorageError):
            migrated.record_activity(A.NewActivity("nonsense", "x.y", A.OUTCOME_COMPLETED, "still refused"))
        for statement in (
            "UPDATE activity_log SET message = 'tampered'", "DELETE FROM activity_log",
            "INSERT OR REPLACE INTO activity_log (id, occurred_at, category, event, outcome, message) VALUES (1, 't', 'error', 'x.y', 'failed', 'r')",
        ):
            with pytest.raises(sqlite3.DatabaseError):
                migrated._conn.execute(statement)
    finally:
        migrated.close()
    after = full_dump(db_path, ["activity_log", *CORE])["rows"]
    assert after["activity_log"][: len(before["activity_log"])] == before["activity_log"]  # every old entry, same id and text
    assert {k: v for k, v in after.items() if k != "activity_log"} == {k: v for k, v in before.items() if k != "activity_log"}
    assert rows(db_path, "PRAGMA foreign_key_check") == [] and rows(db_path, "PRAGMA user_version") == [(7,)]


def test_a_failed_5_to_6_migration_changes_nothing_and_keeps_the_safety_copy(db_path, tmp_path, monkeypatch):
    populated(db_path, tmp_path)
    make_v5(db_path)
    before = full_dump(db_path)
    monkeypatch.setattr(storage, "_ACTIVITY_PROTECTIONS", ("CREATE TRIGGER nonsense",))
    with pytest.raises(StorageError):
        Store.open(db_path)
    assert full_dump(db_path) == before  # still schema 5, every row and object as it was
    (copy,) = [n for n in listing(safety_folder(db_path)) if n.endswith(".sqlite")]
    monkeypatch.undo()
    result = backup.validate_backup(safety_folder(db_path) / copy, backup.KIND_PRE_MIGRATION)
    assert result.valid and result.schema_version == 5 and result.compatibility == backup.COMPAT_OLDER
    assert rows(db_path, "SELECT count(*) FROM activity_log") == [(before["rows"]["activity_log"].__len__(),)] if "activity_log" in before["rows"] else True


# -- the mandatory pre-migration safety copy -------------------------------------------------------------------------------------------


def test_an_upgrade_first_makes_a_validated_safety_copy_of_the_old_schema(db_path, tmp_path):
    populated(db_path, tmp_path)
    make_v4(db_path)
    original = full_dump(db_path, CORE)
    s = Store.open(db_path)
    try:
        copy = s.safety_copy
        assert copy.state == backup.STATE_CREATED and copy.schema_version == 4 and s.migrated_from == 4
        (entry,) = s.list_activity()  # recorded AFTER the upgrade, and says only that the copy was made
        assert (entry.category, entry.event, entry.outcome) == (A.CATEGORY_BACKUP, A.EV_SAFETY_COPY_CREATED, A.OUTCOME_COMPLETED)
        assert "before a schema upgrade" in entry.message and "upgraded" not in entry.message.replace("before a schema upgrade", "")
    finally:
        s.close()
    folder = safety_folder(db_path)
    assert listing(folder) == sorted([os.path.basename(copy.path), os.path.basename(copy.manifest_path)])
    assert full_dump(copy.path, CORE)["rows"] == original["rows"]  # the copy is the OLD database, record for record
    assert full_dump(copy.path)["version"] == 4
    result = backup.validate_backup(copy.path and __import__("pathlib").Path(copy.path), backup.KIND_PRE_MIGRATION)
    assert result.valid and result.compatibility == backup.COMPAT_OLDER and result.schema_version == 4


@pytest.mark.parametrize("builder", [build_v2_database, build_v3_database])
def test_older_schemas_get_a_valid_safety_copy_validated_against_that_schema(db_path, builder):
    db_path.parent.mkdir()
    builder(db_path)
    version = rows(db_path, "PRAGMA user_version")[0][0]
    s = Store.open(db_path)
    try:
        assert s.safety_copy.state == backup.STATE_CREATED and s.safety_copy.schema_version == version
    finally:
        s.close()
    result = backup.validate_backup(__import__("pathlib").Path(s.safety_copy.path), backup.KIND_PRE_MIGRATION)
    assert result.valid and result.schema_version == version and result.compatibility == backup.COMPAT_OLDER


def test_a_database_that_needs_no_upgrade_and_a_new_one_make_no_copy(db_path):
    Store.open(db_path).close()  # new
    Store.open(db_path).close()  # current
    assert not safety_folder(db_path).exists()


def test_a_failed_safety_copy_blocks_the_upgrade_and_leaves_the_database_untouched(db_path, tmp_path):
    populated(db_path, tmp_path)
    make_v4(db_path)
    safety_folder(db_path).write_text("a file where the folder should be")  # the folder cannot be created
    before = db_path.read_bytes()
    with pytest.raises(StorageError, match="mandatory safety copy"):
        Store.open(db_path)
    assert db_path.read_bytes() == before and rows(db_path, "PRAGMA user_version") == [(4,)]


def test_a_copy_that_does_not_validate_blocks_the_upgrade(db_path, tmp_path, monkeypatch):
    populated(db_path, tmp_path)
    make_v4(db_path)
    before = db_path.read_bytes()

    def broken(source, folder, kind, **kwargs):
        return backup.BackupResult(backup.STATE_FAILED, reason="the copy did not validate")

    monkeypatch.setattr(backup, "create_backup", broken)
    with pytest.raises(StorageError, match="did not validate"):
        Store.open(db_path)
    assert db_path.read_bytes() == before


def test_a_database_that_is_not_the_expected_old_schema_is_refused_as_before_and_not_copied(db_path, tmp_path):
    populated(db_path, tmp_path)
    make_v4(db_path)
    conn = sqlite3.connect(db_path)
    conn.execute("DROP TRIGGER baselines_no_update")
    conn.commit()
    conn.close()
    with pytest.raises(StorageError, match="baselines_no_update"):
        Store.open(db_path)
    assert not safety_folder(db_path).exists()


def test_a_failure_to_log_the_copy_changes_neither_the_copy_nor_the_upgrade(db_path, tmp_path, monkeypatch):
    populated(db_path, tmp_path)
    make_v4(db_path)

    def refuse(self, entry):
        raise StorageError("log is unavailable")

    monkeypatch.setattr(Store, "record_activity", refuse)
    s = Store.open(db_path)
    try:
        assert s.migrated_from == 4 and s.safety_copy.state == backup.STATE_CREATED and s.list_activity() == []
    finally:
        s.close()
    assert rows(db_path, "PRAGMA user_version") == [(7,)]
    assert backup.validate_backup(__import__("pathlib").Path(s.safety_copy.path), backup.KIND_PRE_MIGRATION).valid


def test_if_the_upgrade_fails_the_copy_stays_and_nothing_is_logged(db_path, tmp_path, monkeypatch):
    populated(db_path, tmp_path)
    make_v4(db_path)
    monkeypatch.setattr(storage, "_ACTIVITY_SCHEMA_V5", (storage._ACTIVITY_TABLE_V5, "CREATE TRIGGER nonsense"))
    with pytest.raises(StorageError):
        Store.open(db_path)
    assert rows(db_path, "PRAGMA user_version") == [(4,)]
    names = listing(safety_folder(db_path))
    assert len(names) == 2 and any(n.endswith(".manifest.json") for n in names)
    assert rows(db_path, "SELECT name FROM sqlite_master WHERE name = 'activity_log'") == []  # nothing could be logged


# -- creating a backup -------------------------------------------------------------------------------------------------------------------


def test_a_backup_is_a_validated_plain_sqlite_copy_with_a_strict_manifest(store, db_path, dest, tmp_path):
    build_every_kind(store, tmp_path)
    progress = []
    result = make_backup(store, dest, progress=lambda done, total: progress.append((done, total)))
    assert result.state == backup.STATE_CREATED and result.schema_version == SCHEMA_VERSION
    name = os.path.basename(result.path)
    assert listing(dest) == sorted([name, name + ".manifest.json"]) and backup.BACKUP_NAME.match(name)
    manifest = backup.read_manifest(dest / (name + ".manifest.json"))
    assert (manifest.file, manifest.kind, manifest.schema_version, manifest.size) == (
        name, backup.KIND_MANUAL, SCHEMA_VERSION, os.path.getsize(result.path))
    assert manifest.sha256 == hashlib.sha256((dest / name).read_bytes()).hexdigest() == result.sha256
    assert manifest.counts == backup.table_counts(store._conn) and manifest.counts["registered_files"] == 3
    text = (dest / (name + ".manifest.json")).read_text(encoding="utf-8")
    assert str(db_path.parent) not in text and str(tmp_path) not in text  # no source or file paths in it
    assert full_dump(result.path, CORE)["rows"] == full_dump(db_path, CORE)["rows"]  # a plain SQLite copy of the records
    assert progress and progress[-1][0] == progress[-1][1] and [p[0] for p in progress] == sorted(p[0] for p in progress)
    assert backup.validate_backup(dest / name, backup.KIND_MANUAL) == backup.ValidationResult(
        True, None, SCHEMA_VERSION, backup.COMPAT_CURRENT)


def test_making_a_backup_only_reads_the_database(store, db_path, dest, tmp_path):
    build_every_kind(store, tmp_path)
    before = full_dump(db_path)
    seen = []

    def authorizer(action, arg1, *rest):
        if action in (sqlite3.SQLITE_INSERT, sqlite3.SQLITE_UPDATE, sqlite3.SQLITE_DELETE, sqlite3.SQLITE_CREATE_TABLE):
            seen.append((action, arg1))
        return sqlite3.SQLITE_OK

    store._conn.set_authorizer(authorizer)
    try:
        assert make_backup(store, dest).state == backup.STATE_CREATED
    finally:
        store._conn.set_authorizer(None)
    assert seen == [] and not store._conn.in_transaction  # nothing written to, and no transaction left open
    assert full_dump(db_path) == before


def test_a_second_backup_never_replaces_the_first(store, dest):
    first, second = make_backup(store, dest), make_backup(store, dest)
    assert first.path != second.path and len(listing(dest)) == 4
    assert backup.validate_backup(__import__("pathlib").Path(first.path), backup.KIND_MANUAL).valid


def test_an_existing_file_is_never_overwritten(store, dest, monkeypatch):
    name = "HashHelper-backup-manual-20260101T000000Z-aaaaaaaa.sqlite"
    (dest / name).write_bytes(b"precious")
    (dest / (name + ".manifest.json")).write_bytes(b"{}")
    before = snapshot(dest)
    monkeypatch.setattr(backup, "backup_name", lambda created_at, kind: name)  # every attempt collides
    result = make_backup(store, dest)
    assert result.state == backup.STATE_FAILED and "free file name" in result.reason
    assert snapshot(dest) == before


def test_an_unavailable_destination_fails_cleanly(store, tmp_path):
    result = make_backup(store, tmp_path / "missing")
    assert result.state == backup.STATE_FAILED and "not available" in result.reason
    (tmp_path / "a-file").write_text("x")
    assert make_backup(store, tmp_path / "a-file").state == backup.STATE_FAILED


def test_not_enough_free_space_is_reported_before_anything_is_written(store, dest, monkeypatch):
    class Usage:
        free = 0

    monkeypatch.setattr(backup.shutil, "disk_usage", lambda folder: Usage)
    result = make_backup(store, dest)
    assert result.state == backup.STATE_FAILED and "free space" in result.reason and listing(dest) == []


def test_a_change_by_another_connection_during_the_backup_is_noted_not_mistaken_for_corruption(store, db_path, dest, tmp_path, monkeypatch):
    build_every_kind(store, tmp_path)
    monkeypatch.setattr(backup, "STEP_PAGES", 1)
    other = sqlite3.connect(db_path, isolation_level=None)
    done = []

    def late_write(done_pages, total):
        if not done:
            done.append(1)
            other.execute("INSERT INTO activity_log (occurred_at, category, event, outcome, message) VALUES ('t', 'error', 'x.y', 'failed', 'late')")

    result = make_backup(store, dest, progress=late_write)
    other.close()
    assert result.state == backup.STATE_CREATED
    name = os.path.basename(result.path)
    assert backup.read_manifest(dest / (name + ".manifest.json")).source_changed is True
    assert backup.validate_backup(dest / name, backup.KIND_MANUAL).valid


# -- cancellation -----------------------------------------------------------------------------------------------------------------------


def test_cancelling_before_the_backup_starts_creates_nothing(store, dest):
    cancel = threading.Event()
    cancel.set()
    result = make_backup(store, dest, cancel=cancel)
    assert result.state == backup.STATE_CANCELLED and listing(dest) == []


def test_cancelling_between_copy_steps_removes_the_partial_file(store, dest, tmp_path, monkeypatch):
    build_every_kind(store, tmp_path)
    monkeypatch.setattr(backup, "STEP_PAGES", 1)
    cancel = threading.Event()
    steps = []

    def progress(done, total):
        steps.append(done)
        if len(steps) == 2:
            cancel.set()  # the signal is set from "another thread": nothing is queued

    result = make_backup(store, dest, cancel=cancel, progress=progress)
    assert result.state == backup.STATE_CANCELLED and len(steps) <= 3
    assert listing(dest) == []  # no partial file, no backup, no manifest


def test_cancelling_after_validation_but_before_publication_publishes_nothing(store, dest, monkeypatch):
    cancel = threading.Event()
    real = backup.file_sha256

    def hashing_then_cancel(path, event=None):
        outcome = real(path, event)
        cancel.set()
        return outcome

    monkeypatch.setattr(backup, "file_sha256", hashing_then_cancel)
    result = make_backup(store, dest, cancel=cancel)
    assert result.state == backup.STATE_CANCELLED and listing(dest) == []


def test_cancelling_after_publication_begins_leaves_a_complete_valid_backup(store, dest, monkeypatch):
    cancel = threading.Event()
    real = os.rename
    calls = []

    def rename(src, dst):
        real(src, dst)
        calls.append(os.path.basename(dst))
        if len(calls) == 1:
            cancel.set()  # the backup file is in place; the cancellation arrives before the manifest is published

    monkeypatch.setattr(backup.os, "rename", rename)
    result = make_backup(store, dest, cancel=cancel)
    assert result.state == backup.STATE_CREATED  # publication completes: the completed backup stands
    name = os.path.basename(result.path)
    assert listing(dest) == sorted([name, name + ".manifest.json"])
    assert backup.validate_backup(dest / name, backup.KIND_MANUAL).valid


def test_a_backup_cancelled_by_a_failed_validation_step_leaves_other_files_alone(store, dest, monkeypatch):
    (dest / "notes.txt").write_text("mine")
    (dest / "HashHelper-backup-manual-20250101T000000Z-bbbbbbbb.sqlite").write_bytes(b"someone else's partial work")
    before = snapshot(dest)

    def fail(path, cancel=None):
        raise backup.BackupFailed("pretend validation failed")

    monkeypatch.setattr(backup, "inspect_database", fail)
    result = make_backup(store, dest)
    assert result.state == backup.STATE_FAILED and "pretend" in result.reason
    assert snapshot(dest) == before  # only this operation's own partial file was removed


def test_a_manifest_that_cannot_be_published_removes_only_this_operations_files(store, dest, monkeypatch):
    real = os.rename

    def rename(src, dst):
        if str(dst).endswith(".manifest.json"):
            raise OSError(5, "Access is denied")
        real(src, dst)

    monkeypatch.setattr(backup.os, "rename", rename)
    result = make_backup(store, dest)
    assert result.state == backup.STATE_FAILED and "manifest" in result.reason
    assert [n for n in listing(dest) if n.endswith(".sqlite")] == []  # an unpublished backup is not left lying around


def test_a_hard_stop_between_the_two_renames_leaves_an_incomplete_backup_never_a_valid_one(store, dest, monkeypatch):
    """The backup file is renamed into place first and the manifest last. If the process dies between the two (nothing gets to
    clean up: a BaseException is not caught), what is left must never be mistaken for a valid backup."""

    class HardStop(BaseException):
        pass

    real = os.rename

    def rename(src, dst):
        real(src, dst)
        if not str(dst).endswith(".manifest.json"):
            raise HardStop()  # the backup file is in its final place; the manifest has not been published

    monkeypatch.setattr(backup.os, "rename", rename)
    with pytest.raises(HardStop):
        make_backup(store, dest)
    monkeypatch.undo()
    names = listing(dest)
    (sqlite_name,) = [n for n in names if n.endswith(".sqlite")]
    assert [n for n in names if n.endswith(".manifest.json")] == []  # no published manifest
    assert any(n.endswith(".manifest.json.partial") for n in names)  # only the unpublished one
    before = snapshot(dest)
    scan = backup.scan_folder(dest, backup.KIND_MANUAL)
    assert scan.backups == []  # not recognised as a backup
    assert {e.name: e.state for e in scan.entries}[sqlite_name] == backup.STATE_INCOMPLETE
    result = backup.validate_backup(dest / sqlite_name, backup.KIND_MANUAL)
    assert not result.valid and "manifest" in result.reason
    assert snapshot(dest) == before  # looking at it changed nothing


# -- the header is checked BEFORE SQLite opens a candidate (WAL-mode files) -------------------------------------------------------------


def header_of(path):
    with open(path, "rb") as handle:
        return handle.read(100)


def refresh_manifest(path):
    """Rewrite the manifest beside ``path`` so that it agrees with the file as it now is (size and digest)."""
    manifest = path.with_name(path.name + ".manifest.json")
    document = json.loads(manifest.read_text(encoding="utf-8"))
    digest, size = backup.file_sha256(path)
    document.update(sha256=digest, size=size)
    manifest.write_text(json.dumps(document), encoding="utf-8")


def set_journal_bytes(path, write_version, read_version):
    data = bytearray(path.read_bytes())
    data[18], data[19] = write_version, read_version
    path.write_bytes(bytes(data))
    refresh_manifest(path)


def wal_candidate(store, dest):
    """A real backup turned into a WAL-mode database (the mode is persistent in the file header), with a manifest that matches."""
    path = __import__("pathlib").Path(make_backup(store, dest).path)
    conn = sqlite3.connect(path, isolation_level=None)
    assert conn.execute("PRAGMA journal_mode = WAL").fetchone() == ("wal",)
    conn.close()  # a clean close removes -wal and -shm, leaving the WAL flag in the header
    assert header_of(path)[18:20] == bytes([2, 2])
    assert not any(n.endswith(("-wal", "-shm")) for n in listing(dest))
    refresh_manifest(path)
    return path


class OpenedByMistake(AssertionError):
    pass


def forbid_sqlite_connections(monkeypatch):
    def refuse(*args, **kwargs):
        raise OpenedByMistake("SQLite must not be allowed to open this candidate")

    monkeypatch.setattr(backup, "_connect", refuse)


def test_the_control_opening_a_wal_candidate_read_only_really_does_create_sidecars(store, dest, tmp_path):
    """Why the fix matters: this is what SQLite does to a WAL-mode candidate's folder if it is allowed to open it."""
    path = wal_candidate(store, dest)
    scratch = tmp_path / "scratch-copy"
    scratch.mkdir()
    copy = scratch / path.name
    copy.write_bytes(path.read_bytes())
    conn = sqlite3.connect(copy.resolve().as_uri() + "?mode=ro", uri=True)
    conn.execute("SELECT count(*) FROM sqlite_master").fetchall()
    assert sorted(n for n in listing(scratch) if n.endswith(("-wal", "-shm"))) == [copy.name + "-shm", copy.name + "-wal"]
    conn.close()


def test_a_wal_mode_candidate_with_a_matching_manifest_is_rejected_before_sqlite_opens_it(store, dest, monkeypatch):
    path = wal_candidate(store, dest)
    forbid_sqlite_connections(monkeypatch)  # any connection attempt would raise OpenedByMistake and fail this test
    before = snapshot(dest)
    result = backup.validate_backup(path, backup.KIND_MANUAL)
    assert not result.valid and "WAL" in result.reason
    assert snapshot(dest) == before  # same names, same bytes, same modification times: nothing was created or changed
    assert [n for n in listing(dest) if n.endswith(("-wal", "-shm", "-journal"))] == []
    scan = backup.scan_folder(dest, backup.KIND_MANUAL)  # discovery never opens a database at all
    assert [e.name for e in scan.backups] == [path.name] and snapshot(dest) == before


def test_inspecting_a_wal_mode_candidate_directly_is_refused_without_a_connection(store, dest, monkeypatch):
    path = wal_candidate(store, dest)
    forbid_sqlite_connections(monkeypatch)
    before = snapshot(dest)
    with pytest.raises(backup.BackupFailed, match="WAL-mode"):
        backup.inspect_database(path)
    assert snapshot(dest) == before


def test_a_backup_being_made_is_checked_the_same_way(store, dest, monkeypatch):
    """Creation validates its own copy through the same path, so a copy would be refused the same way (and removed)."""
    seen = []
    real = backup.check_header
    monkeypatch.setattr(backup, "check_header", lambda path: (seen.append(path.name), real(path))[1])
    assert make_backup(store, dest).state == backup.STATE_CREATED
    assert seen and seen[0].endswith(".partial")  # the header is read before the copy is opened


@pytest.mark.parametrize("content, reason", [
    (b"", "too short"),
    (b"SQLite format 3\x00" + b"\x00" * 20, "too short"),  # truncated inside the header
    (b"SQLite format 3\x00" + b"\x01" * 83, "too short"),  # one byte short of a full header
    (b"this is not a database " * 20, "not a SQLite database"),
    (b"SQLite format 4\x00" + b"\x01" * 100, "not a SQLite database"),
])
def test_truncated_and_malformed_headers_are_rejected_safely(dest, monkeypatch, content, reason):
    name = backup.backup_name("2026-01-01T00:00:00+00:00", backup.KIND_MANUAL)
    path = dest / name
    path.write_bytes(content)
    digest, size = backup.file_sha256(path)
    manifest = backup.Manifest(name, size, digest, "2026-01-01T00:00:00+00:00", "t", 6, backup.KIND_MANUAL, {}, False)
    (dest / (name + ".manifest.json")).write_bytes(manifest.to_json_bytes())
    forbid_sqlite_connections(monkeypatch)
    before = snapshot(dest)
    result = backup.validate_backup(path, backup.KIND_MANUAL)
    assert not result.valid and reason in result.reason
    assert snapshot(dest) == before


@pytest.mark.parametrize("write_version, read_version", [(1, 2), (2, 1), (3, 3), (0, 0), (255, 255)])
def test_any_header_that_is_not_the_rollback_journal_format_is_rejected(store, dest, monkeypatch, write_version, read_version):
    path = __import__("pathlib").Path(make_backup(store, dest).path)
    set_journal_bytes(path, write_version, read_version)
    forbid_sqlite_connections(monkeypatch)
    before = snapshot(dest)
    result = backup.validate_backup(path, backup.KIND_MANUAL)
    assert not result.valid and "journal format" in result.reason
    assert snapshot(dest) == before


def test_a_file_that_cannot_be_read_is_rejected_safely(tmp_path):
    with pytest.raises(backup.BackupFailed, match="could not be read"):
        backup.check_header(tmp_path)  # a folder: opening it for reading fails
    with pytest.raises(backup.BackupFailed, match="could not be read"):
        backup.check_header(tmp_path / "missing.sqlite")


def test_a_valid_rollback_journal_candidate_still_goes_through_normal_validation(store, db_path, dest, tmp_path, monkeypatch):
    build_every_kind(store, tmp_path)
    path = __import__("pathlib").Path(make_backup(store, dest).path)
    assert header_of(path)[18:20] == bytes([1, 1])
    opened = []
    real = backup._connect
    monkeypatch.setattr(backup, "_connect", lambda *a, **k: (opened.append(1), real(*a, **k))[1])
    before = snapshot(dest)
    result = backup.validate_backup(path, backup.KIND_MANUAL)
    assert result == backup.ValidationResult(True, None, SCHEMA_VERSION, backup.COMPAT_CURRENT)
    assert opened  # it was opened (read-only) and fully checked, as before
    assert snapshot(dest) == before and not any(n.endswith(("-wal", "-shm", "-journal")) for n in listing(dest))


def test_an_older_supported_schema_safety_copy_still_validates(db_path, tmp_path):
    populated(db_path, tmp_path)
    make_v4(db_path)
    s = Store.open(db_path)
    copy = __import__("pathlib").Path(s.safety_copy.path)
    s.close()
    assert header_of(copy)[18:20] == bytes([1, 1])
    result = backup.validate_backup(copy, backup.KIND_PRE_MIGRATION)
    assert result.valid and result.schema_version == 4 and result.compatibility == backup.COMPAT_OLDER


def test_a_sqlite_error_from_the_copy_is_contained_not_raised(store, dest, monkeypatch):
    def refuse(path, cancel=None):
        raise sqlite3.DatabaseError("database disk image is malformed")

    monkeypatch.setattr(backup, "inspect_database", refuse)
    result = make_backup(store, dest)  # would have looked like a fatal connection error if it had escaped
    assert result.state == backup.STATE_FAILED and listing(dest) == []


# -- manifests are untrusted data ------------------------------------------------------------------------------------------------------


def good_manifest():
    return {
        "format": backup.FORMAT_ID, "manifest_version": 1, "file": "HashHelper-backup-manual-20260101T000000Z-0123abcd.sqlite",
        "size": 10, "sha256": "a" * 64, "created_at": "2026-01-01T00:00:00+00:00", "app_version": "0.1", "schema_version": 6,
        "kind": "manual", "counts": {"registered_files": 1}, "source_changed": False,
    }


def encode(document):
    return json.dumps(document).encode("utf-8")


def test_a_well_formed_manifest_is_accepted():
    manifest = backup.parse_manifest(encode(good_manifest()))
    assert manifest.schema_version == 6 and manifest.kind == "manual" and manifest.counts == {"registered_files": 1}


def with_field(name, value):
    document = good_manifest()
    document[name] = value
    return encode(document)


BAD_MANIFESTS = {
    "not json": b"{nope",
    "an array": b"[1]",
    "a string": b'"x"',
    "empty": b"",
    "not utf-8": b"\xff\xfe{}",
    "nan": b'{"format": NaN}',
    "duplicate keys": b'{"format": "hash-helper-backup", "format": "hash-helper-backup"}',
    "deeply nested": b"[" * 100000,
    "oversize": b'{"x": "' + b"a" * (backup.MAX_MANIFEST_BYTES + 10) + b'"}',
    "other format": with_field("format", "something-else"),
    "future version": with_field("manifest_version", 2),
    "version as text": with_field("manifest_version", "1"),
    "version as bool": with_field("manifest_version", True),
    "size as bool": with_field("size", True),
    "size as text": with_field("size", "10"),
    "negative size": with_field("size", -1),
    "short digest": with_field("sha256", "a" * 63),
    "upper digest": with_field("sha256", "A" * 64),
    "digest not text": with_field("sha256", 5),
    "naive time": with_field("created_at", "2026-01-01T00:00:00"),
    "garbage time": with_field("created_at", "yesterday+00:00"),
    "other kind": with_field("kind", "automatic"),
    "schema zero": with_field("schema_version", 0),
    "schema as text": with_field("schema_version", "6"),
    "counts not object": with_field("counts", [1]),
    "unknown table": with_field("counts", {"passwords": 1}),
    "negative count": with_field("counts", {"registered_files": -1}),
    "bool flag": with_field("source_changed", 1),
    "empty app version": with_field("app_version", ""),
    "a path": with_field("file", "C:\\Users\\x\\HashHelper-backup-manual-20260101T000000Z-0123abcd.sqlite"),
    "parent path": with_field("file", "..\\HashHelper-backup-manual-20260101T000000Z-0123abcd.sqlite"),
    "a subfolder": with_field("file", "sub/HashHelper-backup-manual-20260101T000000Z-0123abcd.sqlite"),
    "a drive": with_field("file", "C:HashHelper-backup-manual-20260101T000000Z-0123abcd.sqlite"),
    "unrelated name": with_field("file", "important.docx"),
    "name with a trailing dot": with_field("file", "HashHelper-backup-manual-20260101T000000Z-0123abcd.sqlite."),
    "name with a space": with_field("file", "HashHelper-backup-manual-20260101T000000Z-0123abcd.sqlite "),
    "a device name": with_field("file", "NUL"),
}


@pytest.mark.parametrize("data", list(BAD_MANIFESTS.values()), ids=list(BAD_MANIFESTS))
def test_a_malformed_or_hostile_manifest_is_refused_with_a_fixed_reason(data):
    with pytest.raises(backup.ManifestError) as caught:
        backup.parse_manifest(data)
    assert caught.value.reason and "\n" not in caught.value.reason


def test_missing_and_unexpected_fields_are_refused():
    for field in good_manifest():
        document = good_manifest()
        del document[field]
        with pytest.raises(backup.ManifestError):
            backup.parse_manifest(encode(document))
    document = good_manifest()
    document["extra"] = 1
    with pytest.raises(backup.ManifestError):
        backup.parse_manifest(encode(document))


# -- schema-aware validation, read-only -------------------------------------------------------------------------------------------------


def test_validation_changes_nothing_in_the_folder(store, dest, tmp_path):
    build_every_kind(store, tmp_path)
    result = make_backup(store, dest)
    before = snapshot(dest)
    outcome = backup.validate_backup(__import__("pathlib").Path(result.path), backup.KIND_MANUAL)
    assert outcome.valid and snapshot(dest) == before and not any(n.endswith("-journal") for n in listing(dest))


def damaged(store, dest, change):
    result = make_backup(store, dest)
    path = __import__("pathlib").Path(result.path)
    change(path, path.with_name(path.name + ".manifest.json"))
    return path


def test_a_flipped_byte_a_truncation_and_a_wrong_digest_are_each_invalid(store, dest, tmp_path):
    build_every_kind(store, tmp_path)

    def flip(path, manifest):
        data = bytearray(path.read_bytes())
        data[len(data) // 2] ^= 0xFF
        path.write_bytes(bytes(data))

    def truncate(path, manifest):
        path.write_bytes(path.read_bytes()[:-100])

    def wrong_digest(path, manifest):
        document = json.loads(manifest.read_text(encoding="utf-8"))
        document["sha256"] = "0" * 64
        manifest.write_text(json.dumps(document), encoding="utf-8")

    reasons = []
    for change in (flip, truncate, wrong_digest):
        path = damaged(store, dest, change)
        result = backup.validate_backup(path, backup.KIND_MANUAL)
        assert not result.valid
        reasons.append(result.reason)
    assert "SHA-256" in reasons[0] and "size" in reasons[1] and "SHA-256" in reasons[2]


def forge(dest, version, build, kind=backup.KIND_MANUAL, counts=None, manifest_version=None):
    """A database made by ``build(conn)`` with a manifest that describes it exactly (so only its CONTENT can be wrong)."""
    name = backup.backup_name("2026-01-01T00:00:00+00:00", kind)
    path = dest / name
    conn = sqlite3.connect(path)
    build(conn)
    conn.execute(f"PRAGMA user_version = {version}")
    conn.commit()
    conn.close()
    digest, size = backup.file_sha256(path)
    manifest = backup.Manifest(
        name, size, digest, "2026-01-01T00:00:00+00:00", "test", manifest_version or version, kind, counts or {}, False)
    (dest / (name + ".manifest.json")).write_bytes(manifest.to_json_bytes())
    return path


def test_newer_unsupported_and_foreign_databases_are_rejected(dest):
    newer = forge(dest, SCHEMA_VERSION + 1, lambda c: c.execute("CREATE TABLE t (x)"))
    result = backup.validate_backup(newer, backup.KIND_MANUAL)
    assert not result.valid and result.compatibility == backup.COMPAT_NEWER and "newer version" in result.reason
    unsupported = forge(dest, 1, lambda c: c.execute("CREATE TABLE t (x)"))
    result = backup.validate_backup(unsupported, backup.KIND_MANUAL)
    assert not result.valid and result.compatibility == backup.COMPAT_UNSUPPORTED and "not supported" in result.reason
    foreign = forge(dest, 0, lambda c: c.execute("CREATE TABLE t (x)"), manifest_version=6)
    assert "no schema version" in backup.validate_backup(foreign, backup.KIND_MANUAL).reason
    wrong = forge(dest, SCHEMA_VERSION, lambda c: c.execute("CREATE TABLE t (x)"))
    result = backup.validate_backup(wrong, backup.KIND_MANUAL)
    assert not result.valid and "expected structure" in result.reason


def test_a_copy_missing_a_protection_of_its_own_schema_is_invalid(store, db_path, dest):
    def drop(path, manifest):
        conn = sqlite3.connect(path)
        conn.execute("DROP TRIGGER baselines_no_update")
        conn.commit()
        conn.close()
        digest, size = backup.file_sha256(path)
        document = json.loads(manifest.read_text(encoding="utf-8"))
        document.update(sha256=digest, size=size)
        manifest.write_text(json.dumps(document), encoding="utf-8")  # the manifest agrees: only the structure is wrong

    path = damaged(store, dest, drop)
    result = backup.validate_backup(path, backup.KIND_MANUAL)
    assert not result.valid and "baselines_no_update" in result.reason


def test_a_corrupt_database_with_a_matching_digest_is_invalid(dest):
    name = backup.backup_name("2026-01-01T00:00:00+00:00", backup.KIND_MANUAL)
    (dest / name).write_bytes(b"this is not a database " * 100)
    digest, size = backup.file_sha256(dest / name)
    manifest = backup.Manifest(name, size, digest, "2026-01-01T00:00:00+00:00", "t", 6, backup.KIND_MANUAL, {}, False)
    (dest / (name + ".manifest.json")).write_bytes(manifest.to_json_bytes())
    result = backup.validate_backup(dest / name, backup.KIND_MANUAL)
    assert not result.valid and result.reason


def test_a_manifest_that_disagrees_with_its_backup_is_invalid(store, dest):
    def change_version(path, manifest):
        document = json.loads(manifest.read_text(encoding="utf-8"))
        document["schema_version"] = 4
        manifest.write_text(json.dumps(document), encoding="utf-8")

    path = damaged(store, dest, change_version)
    assert "schema version differs" in backup.validate_backup(path, backup.KIND_MANUAL).reason

    def change_count(path, manifest):
        document = json.loads(manifest.read_text(encoding="utf-8"))
        document["counts"]["registered_files"] = 99
        manifest.write_text(json.dumps(document), encoding="utf-8")

    path = damaged(store, dest, change_count)
    assert "record counts differ" in backup.validate_backup(path, backup.KIND_MANUAL).reason
    path = damaged(store, dest, lambda p, m: None)
    assert "kind does not match" in backup.validate_backup(path, backup.KIND_PRE_MIGRATION).reason  # wrong folder


def test_a_missing_manifest_or_file_is_invalid_not_a_crash(store, dest):
    result = make_backup(store, dest)
    path = __import__("pathlib").Path(result.path)
    os.remove(result.manifest_path)
    assert "manifest" in backup.validate_backup(path, backup.KIND_MANUAL).reason
    assert not backup.validate_backup(dest / "notes.txt", backup.KIND_MANUAL).valid


def test_a_cancelled_validation_stops_and_changes_nothing(store, dest):
    result = make_backup(store, dest)
    before = snapshot(dest)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(backup.BackupCancelled):
        backup.validate_backup(__import__("pathlib").Path(result.path), backup.KIND_MANUAL, cancel)
    assert snapshot(dest) == before


# -- discovery ------------------------------------------------------------------------------------------------------------------------------


def test_discovery_tells_backups_from_incomplete_orphaned_and_unrecognised_files(store, dest, tmp_path):
    good = make_backup(store, dest)
    good_name = os.path.basename(good.path)
    incomplete = "HashHelper-backup-manual-20250101T000000Z-11111111.sqlite"
    (dest / incomplete).write_bytes(b"x")  # a backup file with no manifest
    (dest / (incomplete.replace("11111111", "22222222") + ".partial")).write_bytes(b"x")  # an unfinished file
    (dest / (incomplete.replace("11111111", "33333333") + ".manifest.json.partial")).write_bytes(b"{}")  # an unfinished manifest
    orphan = incomplete.replace("11111111", "44444444")
    (dest / (orphan + ".manifest.json")).write_bytes(encode({**good_manifest(), "file": orphan}))  # manifest, no file
    bad = incomplete.replace("11111111", "55555555")
    (dest / bad).write_bytes(b"x")
    (dest / (bad + ".manifest.json")).write_bytes(b"<b>not json</b>")  # malformed manifest
    other = incomplete.replace("11111111", "66666666")
    (dest / other).write_bytes(b"x")
    (dest / (other + ".manifest.json")).write_bytes(encode(good_manifest()))  # names a different file
    wrong_kind = "HashHelper-backup-premigration-20250101T000000Z-77777777.sqlite"
    (dest / wrong_kind).write_bytes(b"x")
    (dest / (wrong_kind + ".manifest.json")).write_bytes(encode({**good_manifest(), "file": wrong_kind, "kind": "pre-migration"}))
    (dest / "notes.txt").write_text("unrelated")
    (dest / "photo.sqlite").write_bytes(b"unrelated")
    (dest / "HashHelper-backup-manual-20250101T000000Z-88888888.sqlite.manifest.json.bak").write_bytes(b"x")
    (dest / "HashHelper-backup-manual-20250101T000000Z-99999999.sqlite").mkdir()  # a folder named like a backup
    before = snapshot(dest)
    scan = backup.scan_folder(dest, backup.KIND_MANUAL)
    assert snapshot(dest) == before  # discovery wrote, replaced and removed nothing
    assert scan.status == backup.FOLDER_OK
    assert [e.name for e in scan.backups] == [good_name]
    states = {e.name: e.state for e in scan.others}
    assert states[incomplete] == backup.STATE_INCOMPLETE
    assert states[incomplete.replace("11111111", "22222222") + ".partial"] == backup.STATE_INCOMPLETE
    assert states[incomplete.replace("11111111", "33333333") + ".manifest.json.partial"] == backup.STATE_INCOMPLETE
    assert states[orphan + ".manifest.json"] == backup.STATE_ORPHAN_MANIFEST
    assert states[bad] == backup.STATE_UNRECOGNISED and states[other] == backup.STATE_UNRECOGNISED
    assert states[wrong_kind] == backup.STATE_UNRECOGNISED
    reasons = {e.name: e.reason for e in scan.others}
    assert "<b>" not in reasons[bad] and "different file" in reasons[other] and "does not match this folder" in reasons[wrong_kind]
    shown = {e.name for e in scan.entries}
    assert not shown & {"notes.txt", "photo.sqlite"} and not any(n.endswith(".bak") for n in shown)  # unrelated: never listed


def test_discovery_orders_backups_newest_first_and_never_raises(store, dest, tmp_path):
    first, second = make_backup(store, dest), make_backup(store, dest)
    scan = backup.scan_folder(dest, backup.KIND_MANUAL)
    assert [e.created_at for e in scan.backups] == sorted((e.created_at for e in scan.backups), reverse=True)
    assert backup.scan_folder(tmp_path / "gone", backup.KIND_MANUAL).status == backup.FOLDER_MISSING
    (tmp_path / "plain").write_text("x")
    assert backup.scan_folder(tmp_path / "plain", backup.KIND_MANUAL).status in (backup.FOLDER_UNAVAILABLE, backup.FOLDER_MISSING)


def test_a_link_to_somewhere_else_is_not_followed(store, dest, tmp_path):
    result = make_backup(store, dest)
    name = os.path.basename(result.path)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    secret = elsewhere / "secret.sqlite"
    secret.write_bytes(b"outside")
    link = dest / "HashHelper-backup-manual-20250101T000000Z-aaaaaaaa.sqlite"
    try:
        os.symlink(secret, link)
    except (OSError, NotImplementedError):
        pytest.skip(
            "NOT VERIFIED HERE: creating a symbolic link needs Developer Mode or an elevated session on Windows. Run this "
            "test where links are allowed before treating real-link coverage as verified; "
            "test_a_reparse_point_is_never_treated_as_a_plain_file covers the same check by simulation only."
        )
    (dest / (link.name + ".manifest.json")).write_bytes(encode({**good_manifest(), "file": link.name}))
    scan = backup.scan_folder(dest, backup.KIND_MANUAL)
    entry = next(e for e in scan.entries if e.name == link.name)
    assert entry.state == backup.STATE_UNRECOGNISED and "not a plain file" in entry.reason
    assert not backup.validate_backup(link, backup.KIND_MANUAL).valid
    assert secret.read_bytes() == b"outside" and name in [e.name for e in scan.backups]


def test_the_destination_and_the_safety_folder_are_scanned_independently(store, db_path, dest):
    make_backup(store, dest)
    copy = backup.make_safety_copy(store._conn, safety_folder(db_path))
    assert copy.state == backup.STATE_CREATED
    destination = backup.scan_folder(dest, backup.KIND_MANUAL)
    safety = backup.scan_folder(safety_folder(db_path), backup.KIND_PRE_MIGRATION)
    assert len(destination.backups) == 1 and len(safety.backups) == 1
    cross = backup.scan_folder(safety_folder(db_path), backup.KIND_MANUAL)  # a folder never accepts the other kind
    assert cross.backups == [] and cross.others[0].state == backup.STATE_UNRECOGNISED
    assert backup.scan_folder(dest.parent / "gone", backup.KIND_MANUAL).status == backup.FOLDER_MISSING
    assert len(backup.scan_folder(safety_folder(db_path), backup.KIND_PRE_MIGRATION).backups) == 1  # unaffected


def test_the_volume_comparison_and_a_missing_folder(tmp_path):
    assert backup.same_volume(tmp_path, tmp_path) is True
    assert backup.same_volume(tmp_path, tmp_path / "gone") is None


def test_a_reparse_point_is_never_treated_as_a_plain_file(store, dest, monkeypatch):
    result = make_backup(store, dest)
    name = os.path.basename(result.path)
    real = os.lstat

    def lstat(path, *args, **kwargs):
        info = real(path, *args, **kwargs)
        if os.path.basename(str(path)) == name:  # as a junction or symlink would report itself on Windows
            return SimpleNamespace(st_mode=info.st_mode, st_file_attributes=backup._REPARSE_POINT)
        return info

    monkeypatch.setattr(backup.os, "lstat", lstat)
    assert not backup.is_plain_file(dest / name)
    entry = next(e for e in backup.scan_folder(dest, backup.KIND_MANUAL).entries if e.name == name)
    assert entry.state == backup.STATE_UNRECOGNISED and "not a plain file" in entry.reason
    assert "not a plain file" in backup.validate_backup(dest / name, backup.KIND_MANUAL).reason
