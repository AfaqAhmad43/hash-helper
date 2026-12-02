"""Helpers for tests that run against a REAL database thread (disposable databases in tmp_path only)."""

import time

from hash_helper.dbthread import Database, DbState
from hash_helper.storage import Store


def start_database(path, **kwargs) -> Database:
    """The application's startup handover: the schema is created/validated on this thread, then the database thread opens it."""
    Store.open(path).close()
    database = Database(path, allow_blocking=True, **kwargs)
    database.start()
    return database


def pump(app, condition, timeout=20.0):
    deadline = time.monotonic() + timeout
    while not condition():
        app.processEvents()
        assert time.monotonic() < deadline, "timed out waiting for the event loop"
        time.sleep(0.001)
    app.processEvents()


def stop_database(app, database: Database, timeout=20.0) -> None:
    """Shut down the way the window does: stop accepting, let queued writes finish, then stop the thread."""
    if database.state is DbState.STOPPED:
        return
    database.begin_shutdown()
    database.finish_when_idle()
    pump(app, lambda: database.state is DbState.STOPPED, timeout)


def close_window(app, window, timeout=20.0) -> None:
    """Close a window that owns a database thread: it stays open until the thread has stopped, then closes itself."""
    window.close()
    pump(app, lambda: window._db_stopped, timeout)
