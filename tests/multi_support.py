"""Support for the multi-file verification tests (synthetic files and disposable databases only).

Nothing here sleeps to create a race: orderings are forced with events, hooks on the database
connection, and by choosing when the Qt event loop is allowed to run.
"""

import os
import threading
import time

from hash_helper.file_list import ATTEMPT, DEFINITIVE
from hash_helper.hashing import HashingCancelled, HashingError, hash_file


def make_library(store, tmp_path, specs):
    """Create synthetic files and register them. ``specs``: (name, data, with_baseline). Returns {name: (record, path)}."""
    folder = tmp_path / "lib"
    folder.mkdir(exist_ok=True)
    library = {}
    for name, data, with_baseline in specs:
        path = folder / name
        path.write_bytes(data)
        if with_baseline:
            record = store.add_registration(hash_file(path))
        else:
            record = store.add_registration_without_baseline(path, len(data))
        library[name] = (record, path)
    return library


def wait_run(app, window, timeout=20.0):
    """Let the Qt event loop run until the multi-file run has finished (a bounded wait, not a race)."""
    deadline = time.monotonic() + timeout
    while window._verifier is not None:
        app.processEvents()
        assert time.monotonic() < deadline, "the verification run did not finish"
        time.sleep(0.001)
    app.processEvents()


def pump_until(app, condition, timeout=20.0):
    deadline = time.monotonic() + timeout
    while not condition():
        app.processEvents()
        assert time.monotonic() < deadline, "timed out waiting for the event loop"
        time.sleep(0.001)
    app.processEvents()


def rows_by_name(window):
    table = window._list
    return {
        table.cell_text(r, 0): (table.cell_text(r, ATTEMPT), table.cell_text(r, DEFINITIVE)) for r in range(table.rowCount())
    }


def select_names(window, *names):
    table = window._list
    table.clearSelection()
    model = table.selectionModel()
    flags = model.SelectionFlag.Select | model.SelectionFlag.Rows
    for r in range(table.rowCount()):
        if table.cell_text(r, 0) in names:
            model.select(table.model().index(r, 0), flags)
    window._update_buttons()


def snapshot(paths):
    """Everything about user files that verification must never change."""
    out = {}
    for p in paths:
        p = str(p)
        if os.path.exists(p):
            st = os.stat(p)
            with open(p, "rb") as fh:
                out[p] = (fh.read(), st.st_mtime_ns, st.st_size, st.st_mode)
        else:
            out[p] = None
    return out


class ControlledHash:
    """A stand-in for ``main_window.hash_file`` whose behaviour is chosen per file name.

    * default: the real hash.
    * ``fail(name, reason)``: raise a HashingError with that reason.
    * ``block(name)``: report ``started[name]`` and wait until ``release(name)``; while waiting it honours
      the cancel check (like the real hashing) by raising HashingCancelled.
    """

    def __init__(self):
        self.calls = []
        self.started = {}
        self._release = {}
        self._failures = {}
        self._blocked = set()

    def fail(self, name, reason="inaccessible", message="Access is denied"):
        self._failures[name] = HashingError(message, reason)

    def block(self, name):
        self._blocked.add(name)
        self.started[name] = threading.Event()
        self._release[name] = threading.Event()

    def release(self, name):
        self._release[name].set()

    def __call__(self, path, progress_callback=None, cancel_check=None, **kwargs):
        name = os.path.basename(str(path))
        self.calls.append(name)
        if name in self._blocked:
            self.started[name].set()
            while not self._release[name].wait(0.002):  # an event wait, not a timing assumption
                if cancel_check is not None and cancel_check():
                    raise HashingCancelled()
        if name in self._failures:
            raise self._failures[name]
        return hash_file(path, progress_callback=progress_callback, cancel_check=cancel_check)
