"""Helpers for the restore tests: a synthetic data folder with a live database that has moved on since its backup.

Synthetic files and disposable databases in tmp_path only."""

import hashlib
import sqlite3
from pathlib import Path
from types import SimpleNamespace

from hash_helper import backup, restore
from hash_helper.hashing import hash_file
from hash_helper.restore import HardStop
from hash_helper.storage import Store
from test_history_view import build_every_kind


def sha(path) -> str:
    return hashlib.sha256(Path(path).read_bytes()).hexdigest()


def make_env(tmp_path):
    """A live database that has changed since its manual backup was made (so restoring really replaces something)."""
    data = tmp_path / "data"
    db = data / "hash_helper.db"
    store = Store.open(db)
    library = build_every_kind(store, tmp_path)
    store.close()
    dest = tmp_path / "backups"
    dest.mkdir()
    store = Store.open(db)
    made = backup.create_backup(store._conn, dest, backup.KIND_MANUAL)
    assert made.state == backup.STATE_CREATED
    later = tmp_path / "lib" / "later.bin"
    later.write_bytes(b"registered after the backup")
    store.add_registration(hash_file(later))  # the live database now differs from the backup
    store.close()
    path = Path(made.path)
    return SimpleNamespace(
        data=data, db=db, dest=dest, backup=path, tmp=tmp_path, library=library, old_bytes=db.read_bytes(), old_sha=sha(db),
        backup_sha=sha(path), later=later, files=[Path(r.path) for r, _ in library.values()] + [later])


def request(env, path=None, kind=backup.KIND_MANUAL):
    return restore.request_restore(env.data, path or env.backup, kind)


def snapshot(folder):
    return {p.name: (p.read_bytes(), p.stat().st_mtime_ns) for p in Path(folder).iterdir() if p.is_file()}


def crash_at(point, nth=1):
    """A ``faults`` callable that simulates a crash (a BaseException, so nothing cleans up) at the nth visit of ``point``."""
    seen = []

    def faults(name):
        if name == point:
            seen.append(1)
            if len(seen) == nth:
                raise HardStop(point)

    return faults


def pre_restore_copies(env):
    folder = env.data / backup.PRE_RESTORE_FOLDER_NAME
    return backup.scan_folder(folder, backup.KIND_PRE_RESTORE).backups if folder.exists() else []


def represents_old_database(env) -> bool:
    """Is some valid pre-restore backup the same pages as the database that was replaced?"""
    scratch = env.tmp / "old-copy.db"
    scratch.write_bytes(env.old_bytes)
    for entry in pre_restore_copies(env):
        path = env.data / backup.PRE_RESTORE_FOLDER_NAME / entry.name
        if backup.validate_backup(path, backup.KIND_PRE_RESTORE).valid and backup.pages_equal(scratch, path):
            return True
    return False


def hot_journal_database(path: Path, source: Path):
    """``path`` becomes a copy of ``source`` that has a HOT JOURNAL beside it, as a crash in the middle of a write leaves one."""
    import shutil

    shutil.copy(source, path)
    conn = sqlite3.connect(path, isolation_level=None)
    conn.execute("CREATE TABLE junk (id INTEGER PRIMARY KEY, v TEXT)")
    conn.execute("BEGIN")
    conn.executemany("INSERT INTO junk (v) VALUES (?)", [("j" * 200,)] * 3000)
    conn.execute("COMMIT")
    clean = path.read_bytes()
    conn.execute("PRAGMA cache_size = 10")
    conn.execute("BEGIN IMMEDIATE")
    conn.execute("UPDATE junk SET v = ?", ("X" * 200,))
    assert Path(str(path) + "-journal").exists() and Path(str(path) + "-journal").stat().st_size > 0
    shutil.copy(path, str(path) + ".crash")
    shutil.copy(str(path) + "-journal", str(path) + ".crash-journal")
    conn.execute("ROLLBACK")
    conn.close()
    path.unlink()
    Path(str(path) + ".crash").rename(path)
    Path(str(path) + ".crash-journal").rename(str(path) + "-journal")
    return clean
