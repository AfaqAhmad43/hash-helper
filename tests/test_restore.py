"""Restore (U10b), single process: the marker, requesting, the apply steps, the four outcomes, cancellation, journal and WAL
handling, and the full crash matrix (a hard stop at every step boundary, then the next start).

Synthetic files and disposable databases in tmp_path only; nothing here reads a real library or the real data folder."""

import json
import os
import shutil
import sqlite3
import threading
from pathlib import Path

import pytest

from restore_support import (
    crash_at, hot_journal_database, make_env, pre_restore_copies, represents_old_database, request, sha, snapshot,
)
from hash_helper import backup, restore
from hash_helper.restore import HardStop
from hash_helper.storage import Store

POINTS = [
    "S2:locked", "S3:before_backup", "S3:after_backup", "S3:after_checks", "S3:before_marker", "S3:after_marker",
    "S4:before_copy", "S4:mid_copy", "S4:after_stage_rename", "S4:after_validate", "S4:after_marker", "S5:before_checks",
    "S5:handle_held", "S5:after_checks", "S6:before_replace", "S6:after_replace", "S7:before_verify", "S7:after_verify", "S7:after_marker",
]


@pytest.fixture
def env(tmp_path):
    return make_env(tmp_path)


def marker_of(env):
    read = restore.read_marker(env.data)
    assert read.status == "ok", read.reason
    return read.marker


def apply(env, **kwargs):
    return restore.apply_pending(env.data, env.db, **kwargs)


def next_start(env, **kwargs):
    """A fresh start after whatever happened: the real lock protocol, then the locks are released as a process exit would."""
    result = restore.startup(env.db, **kwargs)
    result.close()
    return result.outcome


def live_is_old(env):
    return sha(env.db) == env.old_sha


def live_is_backup(env):
    return sha(env.db) == env.backup_sha


def only_own_files_remain(env):
    names = {p.name for p in env.data.iterdir()}
    return not any(".restore-" in n for n in names)


# -- the marker ---------------------------------------------------------------------------------------------------------------------------


def test_a_request_validates_the_backup_and_writes_a_requested_marker(env):
    marker = request(env)
    assert marker.state == restore.REQUESTED and len(marker.request_id) == 16 and marker.kind == backup.KIND_MANUAL
    assert (marker.sha256, marker.backup_file) == (env.backup_sha, env.backup.name)
    assert restore.read_marker(env.data).marker == marker
    assert not os.path.exists(restore.marker_path(env.data).with_name(restore.MARKER_NAME + ".partial"))
    assert live_is_old(env)  # requesting changes nothing


def test_every_request_gets_a_fresh_id_and_only_a_not_applied_marker_can_be_superseded(env):
    first = request(env)
    with pytest.raises(restore.RestoreError, match="already pending"):
        request(env)  # a pending request is never replaced
    marker = restore.read_marker(env.data).marker
    restore.write_marker(env.data, restore.replace(marker, state=restore.NOT_APPLIED, outcome_code="cancelled"))
    second = request(env)
    assert second.request_id != first.request_id and second.state == restore.REQUESTED  # a retry never reuses the id
    for state, code in ((restore.UNCERTAIN, "live_matches_neither"), (restore.APPLIED, None)):
        restore.write_marker(env.data, restore.replace(
            second, state=state, outcome_code=code, safety_file=None, safety_sha256=None, old_live_sha256=None, old_live_size=None)
            if state == restore.UNCERTAIN else restore.replace(second, state=restore.APPLIED, **applied_fields(env)))
        with pytest.raises(restore.RestoreError):
            request(env)  # not while uncertain or while an applied marker has not been acknowledged


def applied_fields(env):
    return dict(safety_file="HashHelper-backup-prerestore-20260101T000000Z-0123abcd.sqlite", safety_sha256="a" * 64,
                old_live_sha256="b" * 64, old_live_size=1)


def test_a_damaged_marker_is_never_applied_never_deleted_and_blocks_a_new_request(env):
    path = restore.marker_path(env.data)
    for content in (b"{nope", b"[1]", b"", b'{"format": "hash-helper-pending-restore"}', b"\xff\xfe"):
        path.write_bytes(content)
        read = restore.read_marker(env.data)
        assert read.status == "invalid" and read.reason
        assert restore.classify_without_applying(read).code == "marker_invalid"
        assert apply(env).kind == restore.OUT_NONE
        with pytest.raises(restore.RestoreError, match="damaged"):
            request(env)
        assert path.read_bytes() == content and live_is_old(env)


def good_marker_document(env):
    marker = request(env)
    return json.loads(restore.marker_path(env.data).read_text(encoding="utf-8")), marker


BAD_FIELDS = {
    "request id too short": ("request_id", "abc"),
    "request id not hex": ("request_id", "z" * 16),
    "unknown state": ("state", "finished"),
    "naive time": ("state_at", "2026-01-01T00:00:00"),
    "path with NUL": ("backup_dir", "C:\\x\x00y"),
    "empty path": ("backup_dir", ""),
    "file with a path": ("backup_file", "..\\HashHelper-backup-manual-20260101T000000Z-0123abcd.sqlite"),
    "kind mismatch": ("kind", "pre-migration"),
    "bad digest": ("sha256", "G" * 64),
    "size as bool": ("size", True),
    "schema zero": ("schema_version", 0),
    "unknown outcome code": ("outcome_code", "because"),
    "safety of the wrong kind": ("safety_file", "HashHelper-backup-manual-20260101T000000Z-0123abcd.sqlite"),
    "old size negative": ("old_live_size", -1),
}


@pytest.mark.parametrize("field, value", list(BAD_FIELDS.values()), ids=list(BAD_FIELDS))
def test_a_marker_with_a_bad_field_is_refused(env, field, value):
    document, _ = good_marker_document(env)
    document[field] = value
    restore.marker_path(env.data).write_text(json.dumps(document), encoding="utf-8")
    assert restore.read_marker(env.data).status == "invalid"


def test_a_marker_with_missing_extra_repeated_or_inconsistent_fields_is_refused(env):
    document, _ = good_marker_document(env)
    path = restore.marker_path(env.data)
    for key in list(document):
        broken = {k: v for k, v in document.items() if k != key}
        path.write_text(json.dumps(broken), encoding="utf-8")
        assert restore.read_marker(env.data).status == "invalid", key
    path.write_text(json.dumps({**document, "extra": 1}), encoding="utf-8")
    assert restore.read_marker(env.data).status == "invalid"
    path.write_text(json.dumps({**document, "marker_version": 2}), encoding="utf-8")
    assert restore.read_marker(env.data).status == "invalid"
    path.write_text(json.dumps({**document, "state": "staged"}), encoding="utf-8")  # staged without safety-backup fields
    assert restore.read_marker(env.data).status == "invalid"
    path.write_text(json.dumps({**document, "state": "uncertain"}), encoding="utf-8")  # uncertain without an outcome
    assert restore.read_marker(env.data).status == "invalid"
    path.write_text(path.read_text(encoding="utf-8").replace('"state": "uncertain"', '"state": "requested", "state": "requested"'), encoding="utf-8")
    assert restore.read_marker(env.data).status == "invalid"  # a repeated key


def test_the_marker_is_written_atomically_and_a_stale_partial_is_replaced(env):
    marker = request(env)
    partial = restore.marker_path(env.data).with_name(restore.MARKER_NAME + ".partial")
    partial.write_bytes(b"left by a crash")
    restore.write_marker(env.data, restore.replace(marker, state_at=marker.state_at))
    assert not partial.exists() and restore.read_marker(env.data).status == "ok"


@pytest.mark.parametrize("make", ["missing", "wrong_kind_folder", "sidecar", "invalid", "no_space", "wal"])
def test_a_request_is_refused_for_an_unusable_backup_and_writes_no_marker(env, make, monkeypatch):
    path, kind = env.backup, backup.KIND_MANUAL
    if make == "missing":
        os.remove(env.backup)
    elif make == "wrong_kind_folder":
        kind = backup.KIND_PRE_MIGRATION
    elif make == "sidecar":
        Path(str(env.backup) + "-journal").write_bytes(b"x")
    elif make == "invalid":
        data = bytearray(env.backup.read_bytes())
        data[len(data) // 2] ^= 0xFF
        env.backup.write_bytes(bytes(data))
    elif make == "no_space":
        class Usage:
            free = 0

        monkeypatch.setattr(restore.shutil, "disk_usage", lambda p: Usage)
    elif make == "wal":
        conn = sqlite3.connect(env.backup, isolation_level=None)
        conn.execute("PRAGMA journal_mode = WAL")
        conn.close()
        manifest = env.backup.with_name(env.backup.name + ".manifest.json")
        document = json.loads(manifest.read_text(encoding="utf-8"))
        digest, size = backup.file_sha256(env.backup)
        document.update(sha256=digest, size=size)
        manifest.write_text(json.dumps(document), encoding="utf-8")
    before = snapshot(env.dest)
    with pytest.raises(restore.RestoreError):
        request(env, path, kind)
    assert restore.read_marker(env.data).status == "none" and snapshot(env.dest) == before


def test_a_request_can_be_withdrawn_only_before_it_starts_and_an_uncertain_one_needs_a_confirmation(env):
    marker = request(env)
    assert restore.cancel_request(env.data) == marker and restore.read_marker(env.data).status == "none"
    with pytest.raises(restore.RestoreError):
        restore.cancel_request(env.data)
    marker = request(env)
    apply(env)
    with pytest.raises(restore.RestoreError):
        restore.cancel_request(env.data)  # it has been applied: nothing to withdraw
    assert restore.acknowledge(env.data).state == restore.APPLIED and restore.read_marker(env.data).status == "none"
    assert restore.acknowledge(env.data) is None
    document = restore.replace(marker, state=restore.UNCERTAIN, outcome_code="live_matches_neither")
    restore.write_marker(env.data, document)
    with pytest.raises(restore.RestoreError, match="confirmation"):
        restore.acknowledge(env.data)
    assert restore.acknowledge(env.data, confirmed_uncertain=True).state == restore.UNCERTAIN


# -- the apply steps ----------------------------------------------------------------------------------------------------------------------


def test_applying_replaces_the_database_with_the_backup_after_a_matching_validated_safety_backup(env):
    request(env)
    outcome = apply(env)
    assert outcome.kind == restore.OUT_APPLIED_NOW and outcome.code is None
    assert live_is_backup(env) and marker_of(env).state == restore.APPLIED
    assert represents_old_database(env)  # the pre-restore backup is the database that was replaced, page for page
    assert only_own_files_remain(env)
    assert [n for n in os.listdir(env.data) if "-journal" in n or "-wal" in n or "-shm" in n] == []
    conn = sqlite3.connect(env.db)
    assert conn.execute("SELECT count(*) FROM registered_files").fetchone() == (3,)  # the later registration is gone
    conn.close()


def test_applying_touches_no_registered_file_and_no_backup_or_manifest(env):
    request(env)
    files = {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in env.files}
    backups = snapshot(env.dest)
    apply(env)
    assert {p: (p.read_bytes(), p.stat().st_mtime_ns) for p in env.files} == files
    assert snapshot(env.dest) == backups


def test_a_restored_older_schema_backup_is_upgraded_by_the_normal_open_with_its_usual_safety_copy(env, tmp_path):
    from test_backup import make_v4

    old = tmp_path / "old" / "hash_helper.db"
    old.parent.mkdir()
    Store.open(old).close()
    make_v4(old)
    migrated = Store.open(old)  # makes the pre-migration safety copy (schema 4) and upgrades
    copy = Path(migrated.safety_copy.path)
    migrated.close()
    shutil.copytree(copy.parent, env.data / backup.SAFETY_FOLDER_NAME)  # that safety copy is now beside the live database
    request(env, env.data / backup.SAFETY_FOLDER_NAME / copy.name, backup.KIND_PRE_MIGRATION)
    assert apply(env).kind == restore.OUT_APPLIED_NOW
    assert rows_version(env.db) == 4  # replaced by the older schema, byte for byte
    reopened = Store.open(env.db)
    try:
        assert reopened.migrated_from == 4 and rows_version(env.db) == 7  # the normal startup upgrades it, safety copy first
        assert reopened.safety_copy.state == backup.STATE_CREATED
    finally:
        reopened.close()


def rows_version(path):
    conn = sqlite3.connect(path)
    try:
        return conn.execute("PRAGMA user_version").fetchone()[0]
    finally:
        conn.close()


@pytest.mark.parametrize("kind_folder", [backup.KIND_PRE_MIGRATION, backup.KIND_PRE_RESTORE])
def test_a_safety_copy_of_either_kind_can_be_restored(env, tmp_path, kind_folder):
    folder = env.data / (backup.SAFETY_FOLDER_NAME if kind_folder == backup.KIND_PRE_MIGRATION else backup.PRE_RESTORE_FOLDER_NAME)
    store = Store.open(env.db)
    made = backup.create_backup(store._conn, folder if folder.mkdir() is None else folder, kind_folder)
    store.close()
    assert made.state == backup.STATE_CREATED
    env.backup_sha = made.sha256
    request(env, Path(made.path), kind_folder)
    assert apply(env).kind == restore.OUT_APPLIED_NOW and live_is_backup(env)


# -- stop conditions: each is NOT APPLIED, and the live database is exactly as it was -----------------------------------------------------------


def assert_not_applied(env, outcome, code):
    assert outcome.kind == restore.OUT_NOT_APPLIED and outcome.code == code
    assert live_is_old(env) and only_own_files_remain(env)
    marker = marker_of(env)
    assert marker.state == restore.NOT_APPLIED and marker.outcome_code == code


def test_a_second_user_of_the_database_stops_the_restore_before_anything_is_made(env):
    request(env)
    other = sqlite3.connect(env.db, isolation_level=None)
    other.execute("BEGIN IMMEDIATE")
    try:
        assert_not_applied(env, apply(env), "another_instance")
    finally:
        other.execute("ROLLBACK")
        other.close()
    assert pre_restore_copies(env) == []


@pytest.mark.parametrize("suffix", ["-journal", "-wal", "-shm"])
def test_a_stray_sidecar_beside_the_live_database_stops_the_restore_and_is_never_deleted(env, suffix):
    request(env)
    stray = Path(str(env.db) + suffix)
    stray.write_bytes(b"")  # even an empty file: the app deletes only what it created
    outcome = apply(env)
    assert outcome.kind == restore.OUT_NOT_APPLIED and outcome.code == "sidecar_present"
    assert stray.exists() and live_is_old(env) and pre_restore_copies(env) == []


def test_a_sidecar_beside_the_backup_at_apply_time_stops_the_restore(env):
    request(env)
    Path(str(env.backup) + "-wal").write_bytes(b"x")
    assert_not_applied(env, apply(env), "sidecar_present")


def test_a_sidecar_that_appears_beside_the_staged_copy_stops_the_restore(env):
    request(env)

    def faults(point):
        if point == "S4:after_stage_rename":
            Path(str(env.db) + f".restore-{marker_of(env).request_id}.staged-journal").write_bytes(b"x")

    stray = env.db.with_name(f"{env.db.name}.restore-{marker_of(env).request_id}.staged-journal")
    outcome = apply(env, faults=faults)
    assert outcome.kind == restore.OUT_NOT_APPLIED and outcome.code == "sidecar_present" and live_is_old(env)
    leftovers = sorted(p.name for p in env.data.iterdir() if ".restore-" in p.name)
    assert leftovers == [stray.name]  # the staged copy (this request's own) was removed; the stray side file is not ours


def test_a_hot_journal_beside_the_live_database_is_recovered_first_and_never_applied_to_the_restored_file(env, tmp_path):
    """The hazard found by the probe: a stale journal beside a replaced database is silently applied to the NEW file."""
    source = tmp_path / "source.db"
    shutil.copy(env.db, source)
    clean = hot_journal_database(env.db, source)
    request(env)
    assert Path(str(env.db) + "-journal").exists()
    outcome = apply(env)
    assert outcome.kind == restore.OUT_APPLIED_NOW and not Path(str(env.db) + "-journal").exists()
    assert live_is_backup(env)  # byte-identical to the backup: the old journal did not touch it
    conn = sqlite3.connect(env.db)
    assert conn.execute("SELECT count(*) FROM registered_files").fetchone() == (3,)
    assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
    conn.close()
    pre = pre_restore_copies(env)
    assert len(pre) == 1
    scratch = tmp_path / "recovered.db"
    scratch.write_bytes(clean)
    path = env.data / backup.PRE_RESTORE_FOLDER_NAME / pre[0].name
    assert backup.pages_equal(scratch, path)  # the safety backup is the RECOVERED database (the junk rows rolled back)


def test_a_wal_mode_live_database_is_not_restored_over(env):
    request(env)
    conn = sqlite3.connect(env.db, isolation_level=None)
    conn.execute("PRAGMA journal_mode = WAL")
    conn.close()
    before = sha(env.db)
    outcome = apply(env)
    assert outcome.kind == restore.OUT_NOT_APPLIED and outcome.code == "live_not_delete_mode" and sha(env.db) == before


def test_a_missing_live_database_is_not_applied(env):
    request(env)
    os.remove(env.db)
    outcome = apply(env)
    assert outcome.code == "live_missing" and not env.db.exists()


def test_a_failed_safety_backup_stops_the_restore_before_the_swap(env, monkeypatch):
    request(env)
    monkeypatch.setattr(restore.backup, "make_pre_restore_backup", lambda *a, **k: backup.BackupResult(backup.STATE_FAILED, reason="disk"))
    assert_not_applied(env, apply(env), "safety_backup_failed")


def test_a_database_changed_by_something_else_during_preparation_stops_the_restore(env):
    request(env)

    def write_after_backup(point):
        if point == "S3:after_backup":
            other = sqlite3.connect(env.db, isolation_level=None)
            other.execute("CREATE TABLE IF NOT EXISTS stray (x)")
            other.close()

    outcome = apply(env, faults=write_after_backup)
    assert outcome.kind == restore.OUT_NOT_APPLIED and outcome.code == "live_changed"
    assert sha(env.db) != env.old_sha  # it WAS changed, but not by the restore: the live file was not replaced
    assert marker_of(env).state == restore.NOT_APPLIED and only_own_files_remain(env)


def test_a_database_changed_just_before_the_swap_stops_the_restore(env):
    request(env)

    def write_before_swap(point):
        if point == "S5:before_checks":
            other = sqlite3.connect(env.db, isolation_level=None)
            other.execute("CREATE TABLE stray (x)")
            other.close()

    outcome = apply(env, faults=write_before_swap)
    assert outcome.code == "live_changed" and sha(env.db) != env.old_sha and not (env.db.parent / "x").exists()
    assert only_own_files_remain(env)  # the staged copy was removed; the safety backup is kept
    assert len(pre_restore_copies(env)) == 1


def test_a_pre_restore_backup_that_is_damaged_before_the_swap_stops_the_restore(env):
    request(env)

    def damage(point):
        if point == "S5:before_checks":
            path = env.data / backup.PRE_RESTORE_FOLDER_NAME / marker_of(env).safety_file
            data = bytearray(path.read_bytes())
            data[len(data) // 2] ^= 0xFF
            path.write_bytes(bytes(data))

    assert_not_applied(env, apply(env, faults=damage), "safety_backup_invalid")


def test_a_pre_restore_backup_that_is_deleted_before_the_swap_stops_the_restore(env):
    request(env)

    def delete(point):
        if point == "S5:before_checks":
            (env.data / backup.PRE_RESTORE_FOLDER_NAME / marker_of(env).safety_file).unlink()

    assert_not_applied(env, apply(env, faults=delete), "safety_backup_invalid")


def test_a_backup_that_changed_after_it_was_confirmed_stops_the_restore(env):
    request(env)
    data = bytearray(env.backup.read_bytes())
    data[len(data) // 2] ^= 0xFF
    env.backup.write_bytes(bytes(data))
    assert_not_applied(env, apply(env), "backup_invalid")
    assert pre_restore_copies(env) == []  # it never got as far as the safety backup


def test_a_manifest_that_changed_after_it_was_confirmed_stops_the_restore(env):
    request(env)
    manifest = env.backup.with_name(env.backup.name + ".manifest.json")
    document = json.loads(manifest.read_text(encoding="utf-8"))
    document["app_version"] = "9.9"
    manifest.write_text(json.dumps(document), encoding="utf-8")
    assert_not_applied(env, apply(env), "backup_invalid")


def test_a_backup_moved_to_the_wrong_kind_of_folder_is_refused_at_apply_time(env):
    request(env)
    safety = env.data / backup.SAFETY_FOLDER_NAME
    safety.mkdir()
    for p in (env.backup, env.backup.with_name(env.backup.name + ".manifest.json")):
        shutil.copy(p, safety / p.name)
    marker = marker_of(env)
    restore.write_marker(env.data, restore.replace(marker, backup_dir=str(safety)))
    assert_not_applied(env, apply(env), "backup_invalid")  # a manual backup is not acceptable from the safety-copy folder


def test_not_enough_space_stops_the_restore(env, monkeypatch):
    request(env)

    class Usage:
        free = 0

    monkeypatch.setattr(restore.shutil, "disk_usage", lambda p: Usage)
    assert_not_applied(env, apply(env), "disk_space")


def test_another_program_holding_the_database_open_for_writing_stops_the_restore_before_anything_is_replaced(env, monkeypatch):
    monkeypatch.setattr(restore, "HANDLE_WAIT_SECONDS", 0.2)
    request(env)
    held = sqlite3.connect(env.db)  # an open SQLite connection: its handle allows writing, so the file cannot be held still
    held.execute("SELECT count(*) FROM registered_files").fetchall()
    try:
        outcome = apply(env)
    finally:
        held.close()
    assert outcome.kind == restore.OUT_NOT_APPLIED and outcome.code == "external_writer"
    assert live_is_old(env) and only_own_files_remain(env) and len(pre_restore_copies(env)) == 1
    assert marker_of(env).state == restore.NOT_APPLIED


def test_a_reader_that_does_not_share_delete_makes_windows_refuse_the_replacement_and_nothing_is_replaced(env):
    request(env)
    reader = open(env.db, "rb")  # an ordinary read handle: it does not stop the deny-write handle, but it stops the replacement
    try:
        outcome = apply(env)
    finally:
        reader.close()
    assert outcome.kind == restore.OUT_NOT_APPLIED and outcome.code == "replace_denied"
    assert live_is_old(env) and only_own_files_remain(env) and len(pre_restore_copies(env)) == 1
    assert marker_of(env).state == restore.NOT_APPLIED and next_start(env).kind == restore.OUT_NOT_APPLIED


def test_no_sqlite_connection_is_open_when_the_database_is_replaced(env):
    """A connection open across the replacement would stop it (it would also stop the deny-write handle). Checked from inside
    the restore's own steps, before the handles are held: renaming the live file only works if no handle is open on it. After
    that, the replacement itself succeeding is the proof."""
    request(env)
    checked = []

    def probe(point):
        if point in ("S3:after_marker", "S4:after_marker"):
            moved = Path(str(env.db) + ".probe-rename")
            os.rename(env.db, moved)
            os.rename(moved, env.db)
            checked.append(point)

    assert apply(env, faults=probe).kind == restore.OUT_APPLIED_NOW and live_is_backup(env)
    assert checked == ["S3:after_marker", "S4:after_marker"]


# -- cancellation ---------------------------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("point, expect_pre_restore", [("S2:locked", 0), ("S3:after_backup", 1), ("S4:mid_copy", 1), ("S5:before_checks", 1)])
def test_cancelling_before_the_swap_leaves_the_database_unchanged(env, point, expect_pre_restore):
    request(env)
    cancel = threading.Event()

    def faults(name):
        if name == point:
            cancel.set()

    outcome = apply(env, cancel=cancel, faults=faults)
    assert outcome.kind == restore.OUT_NOT_APPLIED and outcome.code == "cancelled"
    assert live_is_old(env) and only_own_files_remain(env) and marker_of(env).state == restore.NOT_APPLIED
    assert len(pre_restore_copies(env)) == expect_pre_restore  # a safety backup that was made is kept


def test_a_cancellation_after_the_swap_begins_is_ignored(env):
    request(env)
    cancel = threading.Event()
    outcome = apply(env, cancel=cancel, faults=lambda name: cancel.set() if name == "S6:before_replace" else None)
    assert outcome.kind == restore.OUT_APPLIED_NOW and live_is_backup(env)


# -- the outcomes decided by evidence ---------------------------------------------------------------------------------------------------------------


def test_a_staged_marker_with_the_old_database_continues_and_with_the_backup_is_already_applied(env):
    request(env)
    with pytest.raises(HardStop):
        apply(env, faults=crash_at("S6:before_replace"))
    assert marker_of(env).state == restore.STAGED and live_is_old(env)
    assert next_start(env).kind == restore.OUT_APPLIED_NOW  # not swapped yet: it carries on and completes


def test_a_staged_marker_whose_live_file_is_the_backup_is_found_already_applied_not_applied_again(env):
    request(env)
    with pytest.raises(HardStop):
        apply(env, faults=crash_at("S6:after_replace"))
    assert marker_of(env).state == restore.STAGED and live_is_backup(env)
    copies = len(pre_restore_copies(env))
    outcome = next_start(env)
    assert outcome.kind == restore.OUT_ALREADY_APPLIED and marker_of(env).state == restore.APPLIED
    assert len(pre_restore_copies(env)) == copies  # nothing was done a second time


def test_a_staged_marker_whose_live_file_is_neither_is_uncertain_and_the_database_is_not_opened(env):
    request(env)
    with pytest.raises(HardStop):
        apply(env, faults=crash_at("S6:before_replace"))
    other = sqlite3.connect(env.db, isolation_level=None)
    other.execute("CREATE TABLE stray (x)")
    other.close()
    outcome = next_start(env)
    assert outcome.kind == restore.OUT_UNCERTAIN and outcome.code == "live_matches_neither" and outcome.blocks_database
    assert marker_of(env).state == restore.UNCERTAIN
    opened = []
    result, db = restore.run_startup(env.db, lambda: opened.append(1) or "db")
    result.close()
    assert result.outcome.kind == restore.OUT_UNCERTAIN and opened == [] and db is None  # never opened, on every start
    assert marker_of(env).state == restore.UNCERTAIN  # and nothing but an explicit acknowledgement changes that


def test_an_unreadable_live_file_after_a_crash_is_uncertain(env, monkeypatch):
    request(env)
    with pytest.raises(HardStop):
        apply(env, faults=crash_at("S6:before_replace"))
    real = restore._hash

    def unreadable(path, cancel=None):
        if Path(path) == env.db:
            raise PermissionError(13, "denied")
        return real(path, cancel)

    monkeypatch.setattr(restore, "_hash", unreadable)
    assert next_start(env).code == "live_unreadable_after"


def test_a_sidecar_that_appears_after_the_swap_is_uncertain(env):
    request(env)

    def stray(point):
        if point == "S6:after_replace":
            Path(str(env.db) + "-journal").write_bytes(b"x")

    outcome = apply(env, faults=stray)
    assert outcome.kind == restore.OUT_UNCERTAIN and outcome.code == "sidecar_after_swap" and live_is_backup(env)
    assert marker_of(env).state == restore.UNCERTAIN and Path(str(env.db) + "-journal").exists()


def test_an_applied_marker_is_found_already_applied_without_looking_at_the_database(env):
    request(env)
    apply(env)
    other = sqlite3.connect(env.db, isolation_level=None)  # the restored database is in normal use afterwards
    other.execute("CREATE TABLE used_afterwards (x)")
    other.close()
    outcome = next_start(env)
    assert outcome.kind == restore.OUT_ALREADY_APPLIED  # never mistaken for "not applied" because the file moved on


def test_a_not_applied_marker_is_reported_and_nothing_is_retried(env):
    request(env)
    stray = Path(str(env.db) + "-journal")
    stray.write_bytes(b"")
    apply(env)
    stray.unlink()  # the user removed it themselves
    copies = len(pre_restore_copies(env))
    outcome = next_start(env)
    assert outcome.kind == restore.OUT_NOT_APPLIED and live_is_old(env)  # no automatic retry
    assert len(pre_restore_copies(env)) == copies and marker_of(env).state == restore.NOT_APPLIED


# -- the crash matrix: a hard stop at every step boundary, then the next start ------------------------------------------------------------------------


@pytest.mark.parametrize("point", POINTS)
def test_a_crash_at_any_step_converges_and_the_database_is_never_a_mixture(env, point):
    request(env)
    files = {p: p.read_bytes() for p in env.files}
    backups = snapshot(env.dest)
    with pytest.raises(HardStop):
        apply(env, faults=crash_at(point))
    assert sha(env.db) in (env.old_sha, env.backup_sha)  # entirely the old database or entirely the restored one
    outcome = next_start(env)
    assert outcome.kind in (restore.OUT_APPLIED_NOW, restore.OUT_ALREADY_APPLIED), (point, outcome)
    assert live_is_backup(env) and marker_of(env).state == restore.APPLIED
    assert represents_old_database(env)  # a valid pre-restore backup of the replaced database exists
    assert only_own_files_remain(env) and [n for n in os.listdir(env.data) if n.endswith(("-journal", "-wal", "-shm"))] == []
    assert snapshot(env.dest) == backups and {p: p.read_bytes() for p in env.files} == files
    assert next_start(env).kind == restore.OUT_ALREADY_APPLIED  # and a further start applies nothing again


@pytest.mark.parametrize("second", ["S4:mid_copy", "S6:after_replace", "S7:after_verify"])
@pytest.mark.parametrize("first", ["S2:locked", "S3:after_marker", "S4:after_marker", "S6:before_replace"])
def test_two_crashes_in_a_row_still_converge(env, first, second):
    request(env)
    with pytest.raises(HardStop):
        apply(env, faults=crash_at(first))
    try:
        result = restore.startup(env.db, faults=crash_at(second))
        result.close()
    except HardStop:
        pass
    assert sha(env.db) in (env.old_sha, env.backup_sha)
    outcome = next_start(env)
    assert outcome.kind in (restore.OUT_APPLIED_NOW, restore.OUT_ALREADY_APPLIED)
    assert live_is_backup(env) and represents_old_database(env) and only_own_files_remain(env)


def test_a_stale_staged_copy_from_a_crash_is_this_requests_own_and_is_replaced(env):
    request(env)
    with pytest.raises(HardStop):
        apply(env, faults=crash_at("S4:mid_copy"))
    partial = env.db.with_name(f"{env.db.name}.restore-{marker_of(env).request_id}.partial")
    assert partial.exists()
    unrelated = env.db.with_name(f"{env.db.name}.restore-{'0' * 16}.staged")
    unrelated.write_bytes(b"another request's file")
    assert next_start(env).kind == restore.OUT_APPLIED_NOW
    assert not partial.exists() and unrelated.read_bytes() == b"another request's file"  # only this request's own files go


# -- the Activity Log entries -----------------------------------------------------------------------------------------------------------------------


def test_outcome_entries_carry_the_request_id_and_say_what_is_true(env):
    marker = request(env)
    requested = restore.request_entry(marker)
    assert requested.detail == marker.request_id and "will not appear after the restore" in requested.message
    outcome = apply(env)
    entry = restore.outcome_entry(outcome)
    assert (entry.event, entry.outcome, entry.detail) == ("recovery.restore_applied", "completed", marker.request_id)
    assert marker.backup_file in entry.message and outcome.safety_name in entry.message
    found = restore.outcome_entry(restore.RestoreOutcome(restore.OUT_ALREADY_APPLIED, None, marker.request_id, marker.backup_file))
    assert "found already applied after an interruption" in found.message
    for kind, event, result in ((restore.OUT_NOT_APPLIED, "recovery.restore_not_applied", "failed"),
                                (restore.OUT_UNCERTAIN, "recovery.restore_uncertain", "not_confirmed")):
        e = restore.outcome_entry(restore.RestoreOutcome(kind, "live_changed", marker.request_id, marker.backup_file))
        assert (e.event, e.outcome) == (event, result)
    assert restore.outcome_entry(restore.RestoreOutcome(restore.OUT_NONE)) is None
    assert restore.outcome_entry(restore.RestoreOutcome(restore.OUT_DEFERRED, None, marker.request_id)) is None


def test_recording_a_restore_event_is_idempotent_per_event_and_request(env, tmp_path):
    marker = request(env)
    entry = restore.outcome_entry(restore.RestoreOutcome(restore.OUT_APPLIED_NOW, None, marker.request_id, marker.backup_file, "x"))
    store = Store.open(tmp_path / "log" / "h.db")
    try:
        assert store.record_activity_once(entry) is True
        assert store.record_activity_once(entry) is False  # again (a restart, or a second instance): a no-op
        other = restore.outcome_entry(restore.RestoreOutcome(restore.OUT_NOT_APPLIED, "cancelled", marker.request_id, marker.backup_file))
        assert store.record_activity_once(other) is True  # a different event for the same request is a different entry
        fresh = restore.replace(marker, request_id="f" * 16)
        again = restore.outcome_entry(restore.RestoreOutcome(restore.OUT_APPLIED_NOW, None, fresh.request_id, marker.backup_file))
        assert store.record_activity_once(again) is True  # a retry has a fresh id, so it is its own entry
        assert [e.event for e in store.list_activity()].count("recovery.restore_applied") == 2
        with pytest.raises(Exception):
            store._conn.execute(  # and the database itself refuses a duplicate, whatever wrote it
                "INSERT INTO activity_log (occurred_at, category, event, outcome, message, detail) "
                "VALUES ('t', 'recovery', 'recovery.restore_applied', 'completed', 'dup', ?)", (marker.request_id,))
        with pytest.raises(Exception):
            store.record_activity_once(backup_entry())  # only recovery entries with a request id use this path
    finally:
        store.close()


def backup_entry():
    from hash_helper.activity import NewActivity

    return NewActivity("backup", "backup.created", "completed", "m", detail="x")
