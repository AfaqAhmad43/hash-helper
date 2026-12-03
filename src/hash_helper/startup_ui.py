"""The start-up lock protocol and the restore apply, run off the UI thread behind a small dialog.

The protocol (``restore.startup``) may wait for another Hash-Helper instance (shown with an Exit button, no time limit: a crashed
holder releases its lock by itself) or apply a pending restore (shown with progress and Cancel, which works until the database
is about to be replaced and is then disabled). It touches no Qt object; only this class does.
"""

from __future__ import annotations

import threading
import time

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QProgressDialog

from . import restore

SHOW_AFTER_SECONDS = 0.3  # a quick start never flashes a dialog
REPLACING = "Replacing the database"


class StartupUi:
    def __init__(self, app: QApplication | None = None) -> None:
        self._app = app or QApplication.instance()
        self.cancel = threading.Event()
        self.exit_requested = False
        self.waiting = False
        self.stage = ""
        self.done = 0
        self.total = 0
        self.dialog: QProgressDialog | None = None

    # -- called on the worker thread ------------------------------------------------------------------------------------------

    def wait(self) -> bool:
        self.waiting = True
        time.sleep(0.25)
        return not self.exit_requested

    def progress(self, stage: str, done: int, total: int) -> None:
        self.waiting = False
        self.stage, self.done, self.total = stage, done, total

    # -- UI thread ------------------------------------------------------------------------------------------------------------

    def _on_cancel(self) -> None:
        if self.waiting:
            self.exit_requested = True
        elif self.stage != REPLACING:
            self.cancel.set()

    def _update_dialog(self) -> None:
        if self.dialog is None:
            if not (self.waiting or self.stage):
                return
            self.dialog = QProgressDialog("", "Exit", 0, 0)
            self.dialog.setWindowTitle("Hash-Helper")
            self.dialog.setWindowModality(Qt.WindowModality.ApplicationModal)
            self.dialog.setMinimumDuration(0)
            self.dialog.setAutoClose(False)
            self.dialog.setAutoReset(False)
            self.dialog.setMinimumWidth(420)
            self.dialog.canceled.connect(self._on_cancel)
            self.dialog.show()
        dialog = self.dialog
        if self.waiting:
            dialog.setLabelText("Another Hash-Helper is starting, applying a restore, or cleaning up old backups. Waiting for it to finish…")
            dialog.setCancelButtonText("Exit")
        else:
            dialog.setLabelText(self.stage + "…")
            dialog.setCancelButtonText("Cancel")
            dialog.setCancelButton(None) if self.stage == REPLACING else None
            if self.total > 0:
                dialog.setMaximum(self.total)
                dialog.setValue(min(self.done, self.total))
            else:
                dialog.setMaximum(0)

    def run(self, db_path):
        """Run ``restore.startup`` and return its StartupResult (raises what it raised)."""
        holder: dict = {}

        def target() -> None:
            try:
                holder["result"] = restore.startup(db_path, wait=self.wait, cancel=self.cancel, progress=self.progress)
            except BaseException as exc:  # noqa: BLE001 - handed back to the caller's thread
                holder["error"] = exc

        worker = threading.Thread(target=target, daemon=True)
        worker.start()
        started = time.monotonic()
        while worker.is_alive():
            self._app.processEvents()
            if time.monotonic() - started >= SHOW_AFTER_SECONDS or self.dialog is not None:
                self._update_dialog()
            worker.join(0.02)
        if self.dialog is not None:
            self.dialog.close()
            self.dialog = None
        if "error" in holder:
            raise holder["error"]
        return holder["result"]
