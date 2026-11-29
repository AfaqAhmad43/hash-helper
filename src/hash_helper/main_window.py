"""Qt Widgets interface: hash a file, or register it with an initial baseline.

* "Calculate SHA-256" is informational only: nothing is registered or stored.
* "Register and Create Baseline…" asks for explicit authorization, then hashes
  the file and records it together with its trusted baseline in one atomic
  step. A baseline is never created without that authorization.

Selected files are only ever opened read-only.
"""

from __future__ import annotations

import os
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QObject, Qt, QThread, Signal, Slot
from PySide6.QtGui import QGuiApplication
from PySide6.QtWidgets import (
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from . import __version__
from .hashing import HashingCancelled, HashingError, HashResult, hash_file
from .storage import AlreadyRegisteredError, StorageError, Store

_INFO_ROWS = ("File name", "Location", "Size", "Last modified", "Registration", "Integrity status")


def format_size(size: int) -> str:
    """Return a human-readable size, e.g. ``1.5 MiB (1,572,864 bytes)``."""
    if size < 1024:
        return f"{size:,} bytes"
    value = float(size)
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        value /= 1024
        if value < 1024 or unit == "TiB":
            return f"{value:.2f} {unit} ({size:,} bytes)"
    raise AssertionError("unreachable")


class HashWorker(QObject):
    """Hashes one file on a background thread so the window stays responsive."""

    progress = Signal(int, int)  # bytes_read, total_bytes
    succeeded = Signal(object)  # HashResult
    failed = Signal(str)  # user-readable message
    cancelled = Signal()

    def __init__(self, path: str) -> None:
        super().__init__()
        self._path = path
        self._cancel_requested = False

    def request_cancel(self) -> None:
        # A plain bool write is safe: the worker thread only ever reads it.
        self._cancel_requested = True

    @Slot()
    def run(self) -> None:
        try:
            result = hash_file(
                self._path,
                progress_callback=self.progress.emit,
                cancel_check=lambda: self._cancel_requested,
            )
        except HashingCancelled:
            self.cancelled.emit()
        except HashingError as exc:
            self.failed.emit(str(exc))
        except Exception as exc:  # never let a worker error crash the app
            self.failed.emit(f"Unexpected error: {exc}")
        else:
            self.succeeded.emit(result)


class MainWindow(QMainWindow):
    def __init__(self, store: Store | None = None, storage_problem: str | None = None) -> None:
        super().__init__()
        self.setWindowTitle(f"Hash-Helper {__version__}")
        self.setMinimumWidth(720)

        self._store = store
        self._storage_problem = storage_problem
        self._selected_path: str | None = None
        self._registering = False
        self._closing = False
        self._thread: QThread | None = None
        self._worker: HashWorker | None = None

        self._select_button = QPushButton("Select File…")
        self._select_button.clicked.connect(self.choose_file)
        self._hash_button = QPushButton("Calculate SHA-256")
        self._hash_button.clicked.connect(self.calculate_hash)
        self._register_button = QPushButton("Register and Create Baseline…")
        self._register_button.clicked.connect(self.register_selected)
        self._cancel_button = QPushButton("Cancel")
        self._cancel_button.clicked.connect(self._cancel_hashing)

        buttons = QHBoxLayout()
        for button in (self._select_button, self._hash_button, self._register_button, self._cancel_button):
            buttons.addWidget(button)
        buttons.addStretch(1)

        self._values: dict[str, QLabel] = {}
        info = QGridLayout()
        for row, name in enumerate(_INFO_ROWS):
            value = QLabel("—")
            value.setWordWrap(True)
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            info.addWidget(QLabel(f"{name}:"), row, 0)
            info.addWidget(value, row, 1)
            self._values[name] = value
        info.setColumnStretch(1, 1)

        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setVisible(False)

        self._status = QLabel("Select a file to review it.")
        self._status.setWordWrap(True)

        self._digest = QLineEdit()
        self._digest.setReadOnly(True)
        self._digest.setPlaceholderText("SHA-256 digest will appear here")
        self._digest.setStyleSheet("font-family: Consolas, monospace;")
        self._copy_button = QPushButton("Copy Hash")
        self._copy_button.clicked.connect(self.copy_hash)

        digest_row = QHBoxLayout()
        digest_row.addWidget(self._digest, 1)
        digest_row.addWidget(self._copy_button)

        note = QLabel(
            "Files are only ever read, never modified. Calculating a hash stores nothing. "
            "Registering a file records it, with its initial SHA-256 baseline, only after "
            "you explicitly authorize it."
        )
        note.setWordWrap(True)
        note.setStyleSheet("color: gray;")

        layout = QVBoxLayout()
        layout.addLayout(buttons)
        layout.addLayout(info)
        layout.addWidget(QLabel("SHA-256:"))
        layout.addLayout(digest_row)
        layout.addWidget(self._progress)
        layout.addWidget(self._status)
        if storage_problem:
            problem = QLabel(f"Registration is unavailable: {storage_problem}")
            problem.setWordWrap(True)
            problem.setStyleSheet("color: #b00020;")
            layout.addWidget(problem)
        layout.addWidget(note)
        layout.addStretch(1)

        central = QWidget()
        central.setLayout(layout)
        self.setCentralWidget(central)
        self._update_buttons()

    # -- actions -----------------------------------------------------------

    def choose_file(self) -> None:
        """Show the native file dialog and select (review) the chosen file."""
        path, _ = QFileDialog.getOpenFileName(self, "Select a file")
        if path:  # empty string means the user cancelled
            self.select_path(path)

    def select_path(self, path: str) -> bool:
        """Show the file's details for review. Nothing is hashed or stored."""
        if self._thread is not None:
            return False  # one operation at a time
        self._clear_result()
        self._selected_path = None
        ok = self._show_file_info(path)
        if ok:
            self._selected_path = path
            self._status.setText("Review the file, then calculate its hash or register it.")
        self._update_buttons()
        return ok

    def calculate_hash(self) -> None:
        """Informational hash only; nothing is registered or stored."""
        self._start(registering=False)

    def register_selected(self) -> None:
        """Ask for explicit authorization, then hash and register with a baseline."""
        if self._thread is not None or self._selected_path is None:
            return
        if self._store is None:
            self._status.setText("Registration is unavailable: local storage could not be opened.")
            return
        try:
            existing = self._store.get_by_path(self._selected_path)
        except StorageError as exc:
            self._status.setText(f"Registration failed: {exc}")
            return
        if existing is not None:
            self._values["Registration"].setText(f"Already registered on {existing.registered_at} (UTC)")
            self._values["Integrity status"].setText(existing.status)
            self._status.setText(
                "This file is already registered. Its record and baseline were not changed."
            )
            return
        if not self._confirm_registration(self._selected_path):
            self._status.setText("Registration cancelled. Nothing was recorded.")
            return
        self._start(registering=True)

    def _confirm_registration(self, path: str) -> bool:
        """Explicit authorization for registration AND initial baseline creation."""
        box = QMessageBox(self)
        box.setIcon(QMessageBox.Icon.Question)
        box.setWindowTitle("Authorize registration and baseline")
        box.setText(f"Register this file and create its initial SHA-256 baseline?\n\n{path}")
        box.setInformativeText(
            "The file's current contents will be read now, and the resulting hash will be "
            "recorded as its trusted baseline, the reference for all future verification. "
            "The file itself will not be modified. Baselines cannot be replaced in this version."
        )
        accept = box.addButton("Register and Create Baseline", QMessageBox.ButtonRole.AcceptRole)
        cancel = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        return box.clickedButton() is accept

    def copy_hash(self) -> None:
        digest = self._digest.text()
        if digest:
            QGuiApplication.clipboard().setText(digest)
            self._status.setText("SHA-256 hash copied to the clipboard.")

    def _cancel_hashing(self) -> None:
        if self._worker is not None:
            self._worker.request_cancel()
            self._cancel_button.setEnabled(False)
            self._status.setText("Cancelling…")

    # -- background hashing ----------------------------------------------------

    def _start(self, *, registering: bool) -> None:
        if self._thread is not None or self._selected_path is None:
            return
        self._registering = registering
        self._digest.clear()
        self._progress.setValue(0)
        self._worker = HashWorker(self._selected_path)
        self._thread = QThread(self)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.progress.connect(self._on_progress)
        self._worker.succeeded.connect(self._on_succeeded)
        self._worker.failed.connect(self._on_failed)
        self._worker.cancelled.connect(self._on_cancelled)
        self._status.setText(
            "Calculating the baseline hash…" if registering else "Calculating SHA-256…"
        )
        self._progress.setVisible(True)
        self._thread.start()
        self._update_buttons()

    @Slot(int, int)
    def _on_progress(self, done: int, total: int) -> None:
        self._progress.setValue(100 if total == 0 else int(done * 100 / total))

    @Slot(object)
    def _on_succeeded(self, result: HashResult) -> None:
        registering = self._registering
        self._finish_worker()
        if self._closing:  # window closed mid-operation: record nothing
            return
        self._digest.setText(result.sha256)
        if not registering:
            self._status.setText("Done. This hash was not stored or registered.")
            self._update_buttons()
            return
        self._persist_registration(result)
        self._update_buttons()

    def _persist_registration(self, result: HashResult) -> None:
        if self._store is None:  # cannot happen: registration requires storage
            self._status.setText("Registration failed: local storage is unavailable. Nothing was recorded.")
            return
        try:
            record = self._store.add_registration(result)
        except AlreadyRegisteredError as exc:
            self._digest.clear()
            self._status.setText(str(exc))
        except StorageError as exc:
            self._digest.clear()
            self._status.setText(f"Registration failed: {exc}")
        else:
            self._values["Registration"].setText(f"Registered on {record.registered_at} (UTC)")
            self._values["Integrity status"].setText(
                f"{record.status} — baseline recorded; not yet verified against it"
            )
            self._status.setText(
                "Registered. The initial SHA-256 baseline was created and saved. "
                "The file has not been verified yet, so its status is UNVERIFIED."
            )

    @Slot(str)
    def _on_failed(self, message: str) -> None:
        registering = self._registering
        self._finish_worker()
        if self._closing:
            return
        if registering:
            self._status.setText(f"Registration failed: {message} Nothing was recorded.")
        else:
            self._status.setText(f"Could not hash the file: {message}")
        self._update_buttons()

    @Slot()
    def _on_cancelled(self) -> None:
        registering = self._registering
        self._finish_worker()
        if self._closing:
            return
        self._status.setText(
            "Cancelled. No hash was produced."
            + (" Nothing was recorded." if registering else "")
        )
        self._update_buttons()

    # -- helpers ---------------------------------------------------------------

    def _show_file_info(self, path: str) -> bool:
        p = Path(path)
        self._values["File name"].setText(p.name or str(p))
        self._values["Location"].setText(str(p.parent))
        try:
            info = os.stat(p)
        except OSError as exc:
            self._status.setText(f"Could not access the file: {exc.strerror or exc}")
            return False
        self._values["Size"].setText(format_size(info.st_size))
        modified = datetime.fromtimestamp(info.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        self._values["Last modified"].setText(modified)
        return True

    def _clear_result(self) -> None:
        for value in self._values.values():
            value.setText("—")
        self._digest.clear()
        self._progress.setValue(0)

    def _update_buttons(self) -> None:
        busy = self._thread is not None
        has_file = self._selected_path is not None
        self._select_button.setEnabled(not busy)
        self._hash_button.setEnabled(has_file and not busy)
        self._register_button.setEnabled(has_file and not busy and self._store is not None)
        self._cancel_button.setEnabled(busy)
        self._copy_button.setEnabled(bool(self._digest.text()) and not busy)
        self._progress.setVisible(busy)

    def _finish_worker(self) -> None:
        thread, self._thread = self._thread, None
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.deleteLater()
        if thread is not None:
            thread.quit()
            thread.wait()
            thread.deleteLater()

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        self._closing = True  # results that arrive after this are discarded, never recorded
        if self._thread is not None:
            if self._worker is not None:
                self._worker.request_cancel()
            self._thread.quit()
            self._thread.wait()
        super().closeEvent(event)
