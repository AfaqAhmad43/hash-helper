"""Support for the batch cancellation/shutdown boundary tests.

Synthetic files and disposable databases only. Nothing here sleeps to create a
race: the orderings are forced with events, hooks on the database connection,
and by choosing when the Qt event loop is allowed to run.
"""

import sqlite3
import threading
import time

from history_support import check_history_rules
from hash_helper.batch import (
    ALREADY_REGISTERED,
    REGISTERED_WITH_BASELINE,
    REGISTERED_WITHOUT_BASELINE,
)


def make_files(tmp_path, count, size=10_000, prefix="f"):
    folder = tmp_path / "files"
    folder.mkdir(exist_ok=True)
    paths = []
    for i in range(count):
        p = folder / f"{prefix}{i}.bin"
        p.write_bytes((f"content {i} ".encode() * size)[:size])
        paths.append(str(p))
    return paths


def pump(app, until, timeout=20.0):
    """Let the Qt event loop run until ``until()`` is true (a bounded wait, not a race)."""
    deadline = time.monotonic() + timeout
    while not until():
        app.processEvents()
        assert time.monotonic() < deadline, "timed out waiting for the event loop"
        time.sleep(0.001)
    app.processEvents()


def dump(db_path):
    conn = sqlite3.connect(db_path)
    try:
        return (conn.execute("SELECT * FROM registered_files ORDER BY id").fetchall(),
                conn.execute("SELECT * FROM baselines ORDER BY id").fetchall())
    finally:
        conn.close()


def check_integrity(db_path):
    """No partial records, orphans, duplicates or broken keys, whatever happened.

    The single public integrity entry point: it also applies the verification-history rules
    (history_support.check_history_rules), which accept legitimate unfinished, cancelled and aborted runs.
    """
    conn = sqlite3.connect(db_path)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone()[0] == "ok"
        assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
        orphans = conn.execute(
            "SELECT count(*) FROM baselines b LEFT JOIN registered_files f ON f.id = b.file_id WHERE f.id IS NULL"
        ).fetchone()[0]
        assert orphans == 0, "orphaned baseline"
        duplicates = conn.execute(
            "SELECT path_key, count(*) FROM registered_files GROUP BY path_key HAVING count(*) > 1"
        ).fetchall()
        assert duplicates == [], "duplicate registrations"
        twice = conn.execute("SELECT file_id FROM baselines GROUP BY file_id HAVING count(*) > 1").fetchall()
        assert twice == [], "a file with two baselines"
    finally:
        conn.close()
    check_history_rules(db_path)


def assert_outcomes_match_database(store, db_path, summary, preexisting=()):
    """Every reported outcome must agree with what is actually committed."""
    check_integrity(db_path)
    registered_by_batch = 0
    baselines_by_batch = 0
    for outcome in summary.outcomes:
        record = store.get_by_path(outcome.path)
        if outcome.outcome == REGISTERED_WITH_BASELINE:
            assert record is not None and record.baseline_sha256 is not None, outcome
            registered_by_batch += 1
            baselines_by_batch += 1
        elif outcome.outcome == REGISTERED_WITHOUT_BASELINE:
            assert record is not None and record.baseline_sha256 is None, outcome
            registered_by_batch += 1
        elif outcome.outcome == ALREADY_REGISTERED:
            assert record is not None and outcome.path in preexisting, outcome
        else:  # cancelled, not processed, missing, failed...: nothing may be committed for it
            assert record is None, f"{outcome.outcome} but the database holds a record: {outcome}"
    old_with = [p for p in preexisting if store.get_by_path(p) and store.get_by_path(p).baseline_sha256]
    old_without = [p for p in preexisting if store.get_by_path(p) and not store.get_by_path(p).baseline_sha256]
    files, baselines = dump(db_path)
    assert len(files) == len(old_with) + len(old_without) + registered_by_batch
    assert len(baselines) == len(old_with) + baselines_by_batch
    assert summary.registered == registered_by_batch  # the summary counts agree with the database


class StatementLog:
    """Wraps a Store's connection to log statements and run hooks exactly at chosen points."""

    def __init__(self, store):
        self.store = store
        self._real = store._conn
        self.statements = []
        self.before = {}  # statement prefix -> callable run just BEFORE the statement executes
        self.after = {}   # statement prefix -> callable run just AFTER it executed
        store._conn = self

    def execute(self, sql, *args):
        text = sql.lstrip()
        self.statements.append(text.split("\n")[0][:60])
        for prefix, hook in list(self.before.items()):
            if text.startswith(prefix):
                hook()
        result = self._real.execute(sql, *args)
        for prefix, hook in list(self.after.items()):
            if text.startswith(prefix):
                hook()
        return result

    def __getattr__(self, name):
        return getattr(self._real, name)

    def restore(self):
        self.store._conn = self._real

    def count(self, prefix):
        return sum(1 for s in self.statements if s.startswith(prefix))


def new_event():
    return threading.Event()


def run_to_end(app, registrar, timeout=20.0):
    summaries = []
    registrar.finished.connect(summaries.append)
    registrar.start()
    pump(app, lambda: bool(summaries), timeout)
    return summaries[0]
