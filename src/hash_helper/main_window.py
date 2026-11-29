"""Qt Widgets interface for single-file SHA-256 hashing.

Hashing here is purely informational: nothing is registered, no baseline is
created, and nothing is stored. Selected files are only ever opened read-only.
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
    QProgressBar,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from . import __version__
from .hashing import HashingCancelled, HashingError, hash_file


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
    succeeded = Signal(str)  # lowercase hex digest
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
            self.succeeded.emit(result.sha256)


class MainWindow(QMainWindow):
    def __init__(self) -> None:
        super().__init__()
        self.setWindowTitle(f"Hash-Helper {__version__}")
        self.setMinimumWidth(720)

        self._thread: QThread | None = None
        self._worker: HashWorker | None = None

        self._select_button = QPushButton("Select File…")
        self._select_button.clicked.connect(self.choose_file)
        self._cancel_button = QPushButton("Cancel")
        self._cancel_button.clicked.connect(self._cancel_hashing)
        self._cancel_button.setEnabled(False)

        buttons = QHBoxLayout()
        buttons.addWidget(self._select_button)
        buttons.addWidget(self._cancel_button)
        buttons.addStretch(1)

        self._values: dict[str, QLabel] = {}
        info = QGridLayout()
        for row, name in enumerate(("File name", "Location", "Size", "Last modified")):
            label = QLabel(f"{name}:")
            value = QLabel("—")
            value.setWordWrap(True)
            value.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
            info.addWidget(label, row, 0)
            info.addWidget(value, row, 1)
            self._values[name] = value
        info.setColumnStretch(1, 1)

        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        self._progress.setVisible(False)

        self._status = QLabel("Select a file to calculate its SHA-256 hash.")
        self._status.setWordWrap(True)

        self._digest = QLineEdit()
        self._digest.setReadOnly(True)
        self._digest.setPlaceholderText("SHA-256 digest will appear here")
        self._digest.setStyleSheet("font-family: Consolas, monospace;")
        self._copy_button = QPushButton("Copy Hash")
        self._copy_button.clicked.connect(self.copy_hash)
        self._copy_button.setEnabled(False)

        digest_row = QHBoxLayout()
        digest_row.addWidget(self._digest, 1)
        digest_row.addWidget(self._copy_button)

        note = QLabel(
            "Hashing only reads the selected file. It does not register the file, "
            "create a trusted baseline, or store anything."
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
        layout.addWidget(note)
        layout.addStretch(1)

        central = QWidget()
        central.setLayout(layout)
        self.setCentralWidget(central)

    # -- actions -----------------------------------------------------------

    def choose_file(self) -> None:
        """Show the native file dialog, then hash the chosen file."""
        path, _ = QFileDialog.getOpenFileName(self, "Select a file to hash")
        if path:  # empty string means the user cancelled
            self.hash_path(path)

    def hash_path(self, path: str) -> None:
        """Start hashing ``path`` in the background (read-only)."""
        if self._thread is not None:
            return  # one operation at a time
        self._clear_result()
        if not self._show_file_info(path):
            return

        self._worker = HashWorker(path)
        self._thread = QThread(self)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.progress.connect(self._on_progress)
        self._worker.succeeded.connect(self._on_succeeded)
        self._worker.failed.connect(self._on_failed)
        self._worker.cancelled.connect(self._on_cancelled)

        self._set_busy(True)
        self._status.setText("Calculating SHA-256…")
        self._thread.start()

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

    # -- worker callbacks ----------------------------------------------------

    @Slot(int, int)
    def _on_progress(self, done: int, total: int) -> None:
        self._progress.setValue(100 if total == 0 else int(done * 100 / total))

    @Slot(str)
    def _on_succeeded(self, digest: str) -> None:
        self._digest.setText(digest)
        self._copy_button.setEnabled(True)
        self._status.setText("Done. This hash was not stored or registered.")
        self._finish_worker()

    @Slot(str)
    def _on_failed(self, message: str) -> None:
        self._status.setText(f"Could not hash the file: {message}")
        self._finish_worker()

    @Slot()
    def _on_cancelled(self) -> None:
        self._status.setText("Cancelled. No hash was produced.")
        self._finish_worker()

    # -- helpers ---------------------------------------------------------------

    def _show_file_info(self, path: str) -> bool:
        p = Path(path)
        try:
            info = os.stat(p)
        except OSError as exc:
            self._values["File name"].setText(p.name or str(p))
            self._values["Location"].setText(str(p.parent))
            self._status.setText(f"Could not access the file: {exc.strerror or exc}")
            return False
        self._values["File name"].setText(p.name)
        self._values["Location"].setText(str(p.parent))
        self._values["Size"].setText(format_size(info.st_size))
        modified = datetime.fromtimestamp(info.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        self._values["Last modified"].setText(modified)
        return True

    def _clear_result(self) -> None:
        for value in self._values.values():
            value.setText("—")
        self._digest.clear()
        self._copy_button.setEnabled(False)
        self._progress.setValue(0)

    def _set_busy(self, busy: bool) -> None:
        self._select_button.setEnabled(not busy)
        self._cancel_button.setEnabled(busy)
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
        self._set_busy(False)

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        if self._thread is not None:
            if self._worker is not None:
                self._worker.request_cancel()
            self._thread.quit()
            self._thread.wait()
        super().closeEvent(event)
