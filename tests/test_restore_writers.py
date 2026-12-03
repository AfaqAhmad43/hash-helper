"""The restore against programs that write to the live database (U10b follow-up: the deny-write handle).

Between the pre-restore backup and the replacement, another program must not be able to commit something that the replacement
then silently discards. These tests drive real writers (in-process at exact points, and a child process continuously) and
check the invariant: every commit that SQLite acknowledged is either in the pre-restore backup (the restore was applied) or
still in the live database (the restore was not applied). Also: an unsupported or refused handle-based replacement never
falls back to ``os.replace``, never leaves the application believing the restore succeeded, and never loses the request.

Synthetic data in tmp_path only."""

import json
import os
import sqlite3
import subprocess
import sys
import threading
from pathlib import Path

import pytest

from restore_support import make_env, pre_restore_copies, request, sha
from test_restore import apply, live_is_backup, live_is_old, marker_of, next_start, only_own_files_remain
from hash_helper import backup, restore, winfile

SRC = str(Path(__file__).resolve().parent.parent / "src")
CHILD = str(Path(__file__).resolve().parent / "writer_child.py")


@pytest.fixture
def env(tmp_path):
    env = make_env(tmp_path)
    conn = sqlite3.connect(env.db)
    conn.execute("CREATE TABLE ext (id INTEGER PRIMARY KEY AUTOINCREMENT, v TEXT)")  # the external writers' table
    conn.commit()
    conn.close()
    env.old_bytes, env.old_sha = env.db.read_bytes(), sha(env.db)
    return env


def write_attempt(path, table="ext", acknowledged=None):
    """One write by 'another program' (its own connection, no waiting). True if SQLite acknowledged the commit."""
    conn = None
    try:
        conn = sqlite3.connect(path, timeout=0, isolation_level=None)
        if table == "ext":
            cursor = conn.execute("INSERT INTO ext (v) VALUES ('external')")
            if acknowledged is not None:
                acknowledged.append(cursor.lastrowid)
        else:
            conn.execute(f"CREATE TABLE {table} (x)")
        return True
    except sqlite3.Error:
        return False
    finally:
        if conn is not None:
            conn.close()


def ext_ids(path, immutable=False):
    uri = f"file:{Path(path).as_posix()}?mode=ro" + ("&immutable=1" if immutable else "")
    conn = sqlite3.connect(uri, uri=True)
    try:
        return {row[0] for row in conn.execute("SELECT id FROM ext")}
    finally:
        conn.close()


def safety_path(env):
    return env.data / backup.PRE_RESTORE_FOLDER_NAME / marker_of(env).safety_file


def tables(path):
    conn = sqlite3.connect(f"file:{Path(path).as_posix()}?mode=ro", uri=True)
    try:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    finally:
        conn.close()


# -- exact points (deterministic) -------------------------------------------------------------------------------------------------


BEFORE_BACKUP_COPY = ["S2:locked"]
AFTER_BACKUP_BEFORE_HANDLE = [
    "S3:before_backup", "S3:after_backup", "S3:after_checks", "S3:before_marker", "S3:after_marker", "S4:before_copy",
    "S4:after_stage_rename", "S4:after_validate", "S4:after_marker", "S5:before_checks"]
HANDLES_HELD = ["S5:handle_held", "S5:after_checks", "S6:before_replace", "S6:after_replace", "S7:before_verify", "S7:after_verify",
                "S7:after_marker"]


def test_a_commit_before_the_safety_backup_is_copied_is_preserved_in_the_pre_restore_backup(env):
    request(env)
    acknowledged = []
    outcome = apply(env, faults=lambda p: write_attempt(env.db, acknowledged=acknowledged) if p == "S2:locked" else None)
    assert outcome.kind == restore.OUT_APPLIED_NOW and len(acknowledged) == 1 and live_is_backup(env)
    assert ext_ids(safety_path(env), immutable=True) == set(acknowledged)  # the commit is kept in the pre-restore backup


@pytest.mark.parametrize("point", AFTER_BACKUP_BEFORE_HANDLE)
def test_a_commit_after_the_safety_backup_stops_the_restore_and_stays_in_the_live_database(env, point):
    request(env)
    acknowledged = []
    outcome = apply(env, faults=lambda p: write_attempt(env.db, acknowledged=acknowledged) if p == point else None)
    assert len(acknowledged) == 1  # SQLite acknowledged it
    assert outcome.kind == restore.OUT_NOT_APPLIED and outcome.code == "live_changed"
    assert ext_ids(env.db) == set(acknowledged)  # nothing was replaced, so the commit is still there
    assert marker_of(env).state == restore.NOT_APPLIED and only_own_files_remain(env)
    assert sha(env.db) != env.backup_sha


@pytest.mark.parametrize("point", HANDLES_HELD)
def test_no_other_program_can_write_from_the_first_final_check_until_the_replacement_is_verified(env, point):
    request(env)
    results = []
    outcome = apply(env, faults=lambda p: results.append(write_attempt(env.db, table="intruder")) if p == point else None)
    assert results == [False]  # refused while the handles are held, even after the file has been replaced
    assert outcome.kind == restore.OUT_APPLIED_NOW and live_is_backup(env)
    assert "intruder" not in tables(env.db)


def test_a_write_after_the_restore_is_complete_is_acknowledged_and_belongs_to_the_restored_database(env):
    request(env)
    assert apply(env).kind == restore.OUT_APPLIED_NOW
    assert write_attempt(env.db, table="after") and "after" in tables(env.db)  # the handles were closed


def test_a_writer_that_never_lets_go_stops_the_restore_with_the_live_database_unchanged(env, monkeypatch):
    monkeypatch.setattr(restore, "HANDLE_WAIT_SECONDS", 0.2)
    request(env)
    writer = sqlite3.connect(env.db, isolation_level=None)
    writer.execute("BEGIN IMMEDIATE")  # a transaction that never finishes
    try:
        outcome = apply(env, faults=lambda p: None)
    finally:
        writer.execute("ROLLBACK")
        writer.close()
    assert outcome.kind == restore.OUT_NOT_APPLIED and outcome.code in ("external_writer", "another_instance", "sidecar_present")
    assert live_is_old(env) and only_own_files_remain(env)


# -- a continuous writer (stress) ------------------------------------------------------------------------------------------------------


class Writer:
    def __init__(self, database):
        self.process = subprocess.Popen(
            [sys.executable, CHILD, SRC, str(database)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True, bufsize=1)
        self.acknowledged, self.lines = [], []
        assert json.loads(self.process.stdout.readline())["state"] == "ready"
        self.reader = threading.Thread(target=self._read, daemon=True)
        self.reader.start()

    def _read(self):
        for line in self.process.stdout:
            message = json.loads(line)
            if "id" in message:
                self.acknowledged.append(message["id"])

    def send(self, word):
        try:
            self.process.stdin.write(word + "\n")
            self.process.stdin.flush()
        except OSError:
            pass

    def stop(self):
        self.send("stop")
        self.process.wait(timeout=30)
        self.reader.join(timeout=10)
        self.process.stdin.close()
        return list(self.acknowledged)

    def kill(self):
        if self.process.poll() is None:
            self.process.kill()


def test_a_continuous_external_writer_never_loses_an_acknowledged_commit(env):
    """The writer starts writing at a chosen point, at full speed, while the restore runs. Whatever the timing, each attempt
    ends either applied (every acknowledged commit is in the pre-restore backup) or not applied (every one is still in the
    live database). Early start points make the writer win (not applied, nothing lost); at a late one the replacement is already
    under way (applied, every acknowledged commit is in the pre-restore backup)."""
    starts = ["S3:after_marker", "S5:before_checks", "S2:locked", "S4:after_validate", "S5:handle_held",
              "S6:before_replace", "S6:before_replace", "S6:before_replace", "S6:before_replace"]
    applied = not_applied = 0
    outcomes = []
    for attempt, start in enumerate(starts):
        request(env)
        writer = Writer(env.db)
        try:
            outcome = apply(env, faults=lambda p, w=writer, s=start: w.send("go") if p == s else None)
        finally:
            acknowledged = writer.stop()
            writer.kill()
        outcomes.append((start, outcome.kind, outcome.code, len(acknowledged)))
        if outcome.kind == restore.OUT_APPLIED_NOW:
            applied += 1
            assert set(acknowledged) <= ext_ids(safety_path(env), immutable=True), (attempt, start)
            assert live_is_backup(env) and "ext" not in tables(env.db)
            break  # the live database is now the restored one, which has no ext table
        not_applied += 1
        assert outcome.kind == restore.OUT_NOT_APPLIED and outcome.code in (
            "live_changed", "external_writer", "sidecar_present", "another_instance", "safety_backup_mismatch",
            "replace_denied"), (attempt, outcome)  # replace_denied: the writer's denied open fell back to a read-only handle
        assert set(acknowledged) <= ext_ids(env.db), (attempt, start)  # nothing acknowledged was lost
        env.old_bytes, env.old_sha = env.db.read_bytes(), sha(env.db)
    assert applied == 1 and not_applied >= 1, outcomes


# -- a failed handle-based replacement ------------------------------------------------------------------------------------------------


def no_fallback(monkeypatch, env):
    """Any plain replacement of (or rename over) the live database fails the test loudly. The restore's own marker and
    staging renames are other files and stay allowed."""
    real_replace, real_rename = os.replace, os.rename

    def guard(real):
        def checked(src, dst, *args, **kwargs):
            if Path(dst) == env.db or Path(src) == env.db:
                raise AssertionError("the restore fell back to a plain replacement")
            return real(src, dst, *args, **kwargs)
        return checked

    monkeypatch.setattr(os, "replace", guard(real_replace))
    monkeypatch.setattr(os, "rename", guard(real_rename))


def assert_failed_cleanly(env, outcome, code):
    assert outcome.kind == restore.OUT_NOT_APPLIED and outcome.code == code
    assert live_is_old(env) and only_own_files_remain(env)
    marker = marker_of(env)
    assert marker.state == restore.NOT_APPLIED and marker.outcome_code == code  # recorded, never "applied", never discarded
    restart = next_start(env)  # the restart can tell what happened
    assert restart.kind == restore.OUT_NOT_APPLIED and restart.code == code
    assert write_attempt(env.db, table="afterwards")  # both handles were closed


def test_an_unsupported_replacement_is_a_refusal_with_no_fallback(env, monkeypatch):
    request(env)

    def unsupported(handle, path):
        raise winfile.RenameUnsupported(50, "not supported")

    monkeypatch.setattr(winfile, "rename_over", unsupported)
    no_fallback(monkeypatch, env)
    outcome = apply(env)
    assert_failed_cleanly(env, outcome, "replace_unsupported")
    assert "Windows 10" in outcome.reason and "NTFS" in outcome.reason


def test_an_unexpected_error_in_the_replacement_is_classified_by_the_files_not_guessed(env, monkeypatch):
    request(env)

    def broken(handle, path):
        raise RuntimeError("something unexpected")

    monkeypatch.setattr(winfile, "rename_over", broken)
    no_fallback(monkeypatch, env)
    assert_failed_cleanly(env, apply(env), "unexpected_error")


def test_a_failed_replacement_that_cannot_show_the_live_database_is_unchanged_is_uncertain(env, monkeypatch):
    request(env)
    real_hash = restore._hash
    state = {"renamed": False}

    def rename_fails(handle, path):
        state["renamed"] = True
        raise OSError(31, "a device attached to the system is not functioning")

    def hash_fails_afterwards(path, cancel=None):
        if state["renamed"] and Path(path) == env.db:
            raise OSError(5, "cannot read")
        return real_hash(path, cancel)

    monkeypatch.setattr(winfile, "rename_over", rename_fails)
    monkeypatch.setattr(restore, "_hash", hash_fails_afterwards)
    no_fallback(monkeypatch, env)
    outcome = apply(env)
    assert outcome.kind == restore.OUT_UNCERTAIN and outcome.code == "live_matches_neither" and outcome.blocks_database
    assert marker_of(env).state == restore.UNCERTAIN
    monkeypatch.undo()
    assert next_start(env).kind == restore.OUT_UNCERTAIN  # the database stays closed until the user acknowledges it


def test_a_verification_that_does_not_match_after_the_replacement_is_uncertain_and_blocks_the_database(env, monkeypatch):
    request(env)
    monkeypatch.setattr(winfile, "hash_path", lambda path, cancel=None: ("0" * 64, 1))
    outcome = apply(env)
    assert outcome.kind == restore.OUT_UNCERTAIN and outcome.code == "live_mismatch_after_swap" and outcome.blocks_database
    assert marker_of(env).state == restore.UNCERTAIN
    monkeypatch.undo()
    assert next_start(env).kind == restore.OUT_UNCERTAIN
    assert write_attempt(env.db, table="afterwards")  # the handles are closed even though the outcome is uncertain


def test_a_verification_that_cannot_read_the_database_after_the_replacement_is_uncertain(env, monkeypatch):
    request(env)

    def unreadable(path, cancel=None):
        raise OSError(5, "cannot read")

    monkeypatch.setattr(winfile, "hash_path", unreadable)
    outcome = apply(env)
    assert outcome.kind == restore.OUT_UNCERTAIN and outcome.code == "live_unreadable_after"
    assert marker_of(env).state == restore.UNCERTAIN


def test_a_failure_before_the_replacement_never_leaves_an_applied_marker(env, monkeypatch):
    request(env)
    monkeypatch.setattr(winfile, "open_for_rename", lambda path: (_ for _ in ()).throw(OSError(5, "denied")))
    outcome = apply(env)
    assert outcome.kind == restore.OUT_NOT_APPLIED and live_is_old(env)
    assert marker_of(env).state == restore.NOT_APPLIED


def test_a_crash_while_the_handles_are_held_is_decided_by_hash_at_the_next_start(env):
    request(env)
    from restore_support import crash_at

    with pytest.raises(restore.HardStop):
        apply(env, faults=crash_at("S6:after_replace"))
    assert marker_of(env).state == restore.STAGED and live_is_backup(env)  # the handles were released with the "process"
    outcome = next_start(env)
    assert outcome.kind == restore.OUT_ALREADY_APPLIED and marker_of(env).state == restore.APPLIED
