"""The restore/startup lock (U10b) with REAL operating-system processes: exclusivity, release on a kill, instances respecting the
gate before opening the database, the gate held through every step of an apply, the hand-over, and two instances racing to apply
the same pending request.

Synthetic data in tmp_path only. A simulated lock would not be enough, so every cross-process claim here uses a child process."""

import json
import os
import queue
import random
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from history_support import HISTORY_TABLES, full_dump
from restore_support import make_env, pre_restore_copies, request, sha
from test_restore import POINTS, marker_of
from hash_helper import backup, locking, restore
from hash_helper.storage import Store

SRC = str(Path(__file__).resolve().parent.parent / "src")
CHILD = str(Path(__file__).resolve().parent / "lock_child.py")


class Child:
    """A child process whose output lines can be read with a timeout (so a hang fails the test instead of freezing it)."""

    def __init__(self, *args):
        self.process = subprocess.Popen(
            [sys.executable, "-I", CHILD, args[0], SRC, *map(str, args[1:])],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
        )
        self.lines = queue.Queue()
        threading.Thread(target=self._read, daemon=True).start()

    def _read(self):
        for line in self.process.stdout:
            self.lines.put(line)
        self.lines.put(None)

    def read(self, timeout=60.0):
        try:
            line = self.lines.get(timeout=timeout)
        except queue.Empty:
            self.process.kill()
            raise AssertionError("the child process did not answer in time")
        if line is None:
            raise AssertionError("the child exited: " + self.process.stderr.read())
        return json.loads(line)

    def send(self, text="go"):
        self.process.stdin.write(text + "\n")
        self.process.stdin.flush()

    def kill(self):
        self.process.kill()
        self.process.wait()

    def finish(self):
        try:
            self.process.stdin.close()
        except OSError:
            pass
        try:
            self.process.wait(timeout=20)
        except subprocess.TimeoutExpired:
            self.process.kill()

    def probe(self):
        self.send("probe")
        return self.read()


@pytest.fixture
def children():
    started = []
    yield started
    for child in started:
        child.finish()


def spawn(children, *args):
    child = Child(*args)
    children.append(child)
    return child


@pytest.fixture
def lockfile(tmp_path):
    return tmp_path / "data" / locking.LOCK_FILE_NAME


def wait_until(condition, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "timed out"
        time.sleep(0.01)


# -- exclusivity between processes ----------------------------------------------------------------------------------------------------------


@pytest.mark.parametrize("region, name", [(locking.GATE, "gate"), (locking.PRESENCE, "presence")])
@pytest.mark.parametrize("held", ["shared", "exclusive"])
def test_the_locks_behave_as_shared_and_exclusive_locks_between_real_processes(children, lockfile, region, name, held):
    child = spawn(children, "hold", lockfile, name, held)
    assert child.read()["state"] == "ready"
    mine = locking.LockFile(lockfile)
    try:
        assert mine.try_lock(region, False) is (held == "shared")  # shared coexists with shared, never with exclusive
        if mine.held[region]:
            mine.unlock(region)
        assert mine.try_lock(region, True) is False  # exclusive is never granted while anyone holds the region
        other = locking.PRESENCE if region == locking.GATE else locking.GATE
        assert mine.try_lock(other, True) is True  # the two regions are independent
    finally:
        mine.close()


def test_a_killed_process_releases_its_locks_at_once(children, lockfile):
    child = spawn(children, "hold", lockfile, "gate", "exclusive")
    assert child.read()["state"] == "ready"
    mine = locking.LockFile(lockfile)
    try:
        assert mine.try_lock(locking.GATE, False) is False and mine.try_lock(locking.GATE, True) is False
        child.kill()  # a crash: no cleanup runs in the child
        wait_until(lambda: mine.try_lock(locking.GATE, True))  # the operating system released it
        assert mine.held[locking.GATE] == "exclusive"
    finally:
        mine.close()


def test_the_lock_file_is_a_separate_zero_byte_file_that_is_never_deleted(tmp_path):
    locks = locking.StartupLocks(tmp_path / "data")
    locks.gate_shared()
    locks.presence_shared()
    locks.close()
    path = tmp_path / "data" / locking.LOCK_FILE_NAME
    assert path.exists() and path.stat().st_size == 0 and path.name != "hash_helper.db"


# -- an instance respects the gate before it opens the database --------------------------------------------------------------------------------


def test_an_instance_does_not_open_the_database_while_another_holds_the_gate_and_stops_when_told_to(children, tmp_path, lockfile):
    db = tmp_path / "data" / "hash_helper.db"
    child = spawn(children, "hold", lockfile, "gate", "exclusive")
    assert child.read()["state"] == "ready"
    opened = []
    result, db_object = restore.run_startup(db, lambda: opened.append(1) or "database", wait=lambda: False)
    result.close()
    assert result.exit_requested and opened == [] and db_object is None  # Exit chosen: nothing was opened


def test_a_waiting_instance_proceeds_only_after_the_gate_is_released_and_then_opens_once(children, tmp_path, lockfile):
    db = tmp_path / "data" / "hash_helper.db"
    child = spawn(children, "hold", lockfile, "gate", "exclusive")
    assert child.read()["state"] == "ready"
    opened, waits = [], []

    def wait():
        waits.append(1)
        if len(waits) == 3:
            child.send("release")  # the holder lets go
        time.sleep(0.1)
        return True

    result, db_object = restore.run_startup(db, lambda: opened.append(len(waits)) or "database", wait=wait)
    try:
        assert len(waits) >= 3 and opened == [opened[0]] and opened[0] >= 3  # it waited, then opened exactly once, after
        assert db_object == "database" and not result.exit_requested
        assert result.locks.holds() == {"gate": None, "presence": "shared"}  # the gate is released after the open
    finally:
        result.close()


def test_every_instance_holds_presence_shared_for_its_life_and_instances_coexist(children, tmp_path):
    db = tmp_path / "data" / "hash_helper.db"
    first = restore.startup(db)
    second = restore.startup(db)  # a second ordinary instance starts while the first is running
    try:
        assert first.outcome.kind == second.outcome.kind == restore.OUT_NONE
        assert first.locks.holds()["presence"] == second.locks.holds()["presence"] == "shared"
    finally:
        first.close()
        second.close()


# -- the apply holds the locks continuously ------------------------------------------------------------------------------------------------------


def probe_all(prober):
    return prober.probe()


def test_the_gate_and_presence_are_held_exclusively_through_every_step_and_released_after(children, tmp_path, lockfile):
    env = make_env(tmp_path)
    request(env)
    prober = spawn(children, "prober", lockfile)
    assert prober.read()["state"] == "ready"
    seen = {}

    def faults(point):
        seen[point] = probe_all(prober)  # another process tries every lock at every step boundary

    result = restore.startup(env.db, faults=faults)
    try:
        assert result.outcome.kind == restore.OUT_APPLIED_NOW and set(seen) == set(POINTS)
        for point, answer in seen.items():
            assert answer == {"gate_shared": False, "gate_exclusive": False, "presence_shared": False,
                              "presence_exclusive": False}, point  # held exclusively, continuously
        after = probe_all(prober)  # decision recorded; presence downgraded; the gate still held through the first open
        assert after["gate_shared"] is False and after["gate_exclusive"] is False
        assert after["presence_exclusive"] is False and after["presence_shared"] is True
        result.release_gate()
        after = probe_all(prober)
        assert after["gate_shared"] is True and after["presence_exclusive"] is False  # presence stays for the instance's life
    finally:
        result.close()
    assert probe_all(prober) == {"gate_shared": True, "gate_exclusive": True, "presence_shared": True, "presence_exclusive": True}


@pytest.mark.parametrize("scenario", ["not_applied", "cancelled", "uncertain", "crash"])
def test_the_locks_are_released_after_failure_cancellation_uncertainty_and_a_crash(children, tmp_path, lockfile, scenario):
    env = make_env(tmp_path)
    request(env)
    prober = spawn(children, "prober", lockfile)
    assert prober.read()["state"] == "ready"
    cancel = threading.Event()
    faults = None
    if scenario == "not_applied":
        Path(str(env.db) + "-journal").write_bytes(b"")
    elif scenario == "cancelled":
        faults = lambda point: cancel.set() if point == "S4:after_marker" else None  # noqa: E731
    elif scenario == "uncertain":
        faults = lambda point: Path(str(env.db) + "-journal").write_bytes(b"x") if point == "S6:after_replace" else None  # noqa: E731
    elif scenario == "crash":
        def faults(point):
            if point == "S5:after_checks":
                raise restore.HardStop(point)
    if scenario == "crash":
        locks = locking.StartupLocks(env.data)
        try:
            with pytest.raises(restore.HardStop):
                restore.startup(env.db, faults=faults)
        finally:
            locks.close()
        # startup() closed its own locks on the way out (as the operating system does for a dead process)
        assert probe_all(prober) == {"gate_shared": True, "gate_exclusive": True, "presence_shared": True, "presence_exclusive": True}
        return
    result = restore.startup(env.db, cancel=cancel, faults=faults)
    try:
        expected = {"not_applied": restore.OUT_NOT_APPLIED, "cancelled": restore.OUT_NOT_APPLIED, "uncertain": restore.OUT_UNCERTAIN}
        assert result.outcome.kind == expected[scenario]
        assert result.locks.holds() == {"gate": "exclusive", "presence": "shared"}
        result.release_gate()
        answer = probe_all(prober)
        assert answer["gate_shared"] is True and answer["presence_exclusive"] is False
    finally:
        result.close()
    assert probe_all(prober)["presence_exclusive"] is True


def test_the_downgrade_from_exclusive_to_shared_presence_cannot_be_raced(children, lockfile):
    """While the gate is held exclusively, a starting instance (which must take the gate first) never gets in, however often
    the applier changes its presence lock underneath."""
    locks = locking.StartupLocks(lockfile.parent)
    try:
        assert locks.gate_exclusive()
        poller = spawn(children, "poller", lockfile)  # started once the gate is held: it must never get in from now on
        assert poller.read()["state"] == "ready"
        for _ in range(300):
            assert locks.presence_exclusive()
            locks.downgrade_presence()
            locks.release_presence()
        poller.send("stop")
        answer = poller.read()
        assert answer["tries"] > 100 and answer["got"] == 0  # it tried hard, and was never let in
    finally:
        locks.close()


# -- a pending request and other running instances ------------------------------------------------------------------------------------------------


def test_a_request_is_deferred_not_failed_while_another_instance_is_running(children, tmp_path):
    env = make_env(tmp_path)
    running = spawn(children, "instance", env.db, tmp_path / "go-now", 0, 0)
    assert running.read()["state"] == "ready"
    (tmp_path / "go-now").write_text("go")
    assert running.read()["kind"] == restore.OUT_NONE  # a normal instance, nothing pending yet: it keeps presence
    request(env)  # the user asks for a restore in that running application
    result = restore.startup(env.db)  # a second start finds it pending but cannot get exclusive presence
    try:
        assert result.outcome.kind == restore.OUT_DEFERRED and result.locks.holds() == {"gate": "shared", "presence": "shared"}
        assert marker_of(env).state == restore.REQUESTED and sha(env.db) == env.old_sha  # untouched, still pending
        assert pre_restore_copies(env) == []
    finally:
        result.release_gate()
        result.close()
    running.send("quit")


# -- two real instances racing to apply the same pending request ---------------------------------------------------------------------------------------


@pytest.mark.parametrize("attempt", range(12))
def test_two_instances_racing_to_apply_the_same_request_apply_it_exactly_once(children, tmp_path, attempt):
    env = make_env(tmp_path)
    request(env)
    barrier = tmp_path / "start-now"
    rng = random.Random(attempt)
    first = spawn(children, "instance", env.db, barrier, rng.uniform(0, 0.05), 1)
    second = spawn(children, "instance", env.db, barrier, rng.uniform(0, 0.05), 1)
    assert first.read()["state"] == "ready" and second.read()["state"] == "ready"
    barrier.write_text("go")
    answers = [first.read(), second.read()]
    kinds = sorted(a["kind"] for a in answers)
    assert kinds == [restore.OUT_ALREADY_APPLIED, restore.OUT_APPLIED_NOW], answers  # never two applications
    assert sorted(a["recorded"] for a in answers) == [False, True]  # the Activity entry was written once, not twice
    assert not any(a["exit"] for a in answers)
    first.send("quit")
    second.send("quit")
    first.finish()
    second.finish()
    core = ["registered_files", "baselines", *HISTORY_TABLES]  # (the instances then used the database, so compare its records)
    assert full_dump(env.db, core)["rows"] == full_dump(env.backup, core)["rows"] and marker_of(env).state == restore.APPLIED
    assert len(pre_restore_copies(env)) == 1  # one pre-restore backup: the restore was prepared once
    reader = Store.open(env.db)
    try:
        applied = [e for e in reader.list_activity(100) if e.event == "recovery.restore_applied"]
        assert len(applied) == 1 and applied[0].detail == marker_of(env).request_id
    finally:
        reader.close()
    assert not [p for p in env.data.iterdir() if ".restore-" in p.name]


def test_an_instance_that_is_already_running_when_the_applier_finishes_keeps_the_database_consistent(children, tmp_path):
    """A running instance holds presence for its whole life, so a restore can never be applied from under it."""
    env = make_env(tmp_path)
    running = spawn(children, "instance", env.db, tmp_path / "go", 0, 0)
    assert running.read()["state"] == "ready"
    (tmp_path / "go").write_text("go")
    assert running.read()["kind"] == restore.OUT_NONE
    request(env)
    for _ in range(3):  # however many instances try, none can apply it while that instance lives
        result = restore.startup(env.db)
        try:
            assert result.outcome.kind == restore.OUT_DEFERRED
        finally:
            result.release_gate()
            result.close()
    assert sha(env.db) == env.old_sha and marker_of(env).state == restore.REQUESTED
    running.send("quit")
    running.finish()
    result = restore.startup(env.db)  # once it is gone, the next start applies it
    result.close()
    assert result.outcome.kind == restore.OUT_APPLIED_NOW and sha(env.db) == env.backup_sha
