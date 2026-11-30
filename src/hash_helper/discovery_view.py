"""Reviewable table of a folder-discovery result.

Showing a file here does not register it, hash it, or store anything. Only
files found by discovery can be selected for registration; skipped entries are
listed with the reason, but cannot be registered from this table.
"""

from __future__ import annotations

import os

from PySide6.QtCore import QObject, Signal, Slot
from PySide6.QtGui import QBrush, QColor, QFont
from PySide6.QtWidgets import QAbstractItemView, QHeaderView, QTableWidget, QTableWidgetItem

from .discovery import FOUND, DiscoveredFile, DiscoveryResult, discover
from .storage import RegisteredFile, path_key

HEADERS = ("File name", "Full path", "Size", "Outcome", "Accessibility / details", "Registration")
_NAME, _PATH, _SIZE, _OUTCOME, _DETAILS, _REGISTRATION = range(6)
NOT_REGISTERED = "Not registered"


def format_bytes(size: int) -> str:
    return f"{size:,} bytes"


def registration_text(record: RegisteredFile | None) -> str:
    if record is None:
        return NOT_REGISTERED
    return "Registered, with baseline" if record.baseline_sha256 is not None else "Registered, no baseline"


class DiscoveryWorker(QObject):
    """Scans a folder on a background thread so the window stays responsive."""

    progress = Signal(int, int, str)  # files found, folders scanned, current folder
    finished_scan = Signal(object)  # DiscoveryResult (also when cancelled: partial results)
    failed = Signal(str)

    def __init__(self, root: str, include_hidden: bool) -> None:
        super().__init__()
        self._root = root
        self._include_hidden = include_hidden
        self._cancel_requested = False

    def request_cancel(self) -> None:
        self._cancel_requested = True  # a plain bool write; the scan thread only reads it

    @Slot()
    def run(self) -> None:
        try:
            result = discover(
                self._root,
                include_hidden=self._include_hidden,
                cancel_check=lambda: self._cancel_requested,
                progress_callback=self.progress.emit,
            )
        except Exception as exc:  # never let a worker error crash the app
            self.failed.emit(f"Unexpected error: {exc}")
        else:
            self.finished_scan.emit(result)


class DiscoveredFileTable(QTableWidget):
    def __init__(self, parent=None) -> None:
        super().__init__(0, len(HEADERS), parent)
        self.setHorizontalHeaderLabels(HEADERS)
        self.verticalHeader().setVisible(False)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setAlternatingRowColors(True)
        self.setWordWrap(False)
        header = self.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(_PATH, QHeaderView.ResizeMode.Stretch)
        # One entry per row: a DiscoveredFile for a found file, None for a skipped entry.
        self._rows: list[DiscoveredFile | None] = []
        self._path_keys: list[str] = []

    # -- data ----------------------------------------------------------------

    def clear_result(self) -> None:
        self._rows, self._path_keys = [], []
        self.setRowCount(0)

    def show_result(self, result: DiscoveryResult, registered: dict[str, RegisteredFile]) -> None:
        """Fill the table: found files first, then every skipped entry with its reason."""
        self.setUpdatesEnabled(False)
        try:
            self._rows = [*result.files, *([None] * len(result.skipped))]
            self._path_keys = [path_key(f.path) for f in result.files] + [""] * len(result.skipped)
            self.setRowCount(len(self._rows))
            for row, found in enumerate(result.files):
                self._set(row, (
                    found.name, found.path, format_bytes(found.size), FOUND, found.details,
                    registration_text(registered.get(path_key(found.path))),
                ))
            for offset, skipped in enumerate(result.skipped):
                row = len(result.files) + offset
                name = os.path.basename(skipped.path.rstrip("\\/")) or skipped.path
                self._set(row, (name, skipped.path, "—", skipped.outcome, skipped.details, "—"), skipped=True)
        finally:
            self.setUpdatesEnabled(True)

    def mark_registered(self, path: str, record: RegisteredFile | None) -> None:
        """Reflect a registration made after the scan (no effect if the file is not listed)."""
        key = path_key(path)
        for row, existing in enumerate(self._path_keys):
            if existing and existing == key:
                self._set_cell(row, _REGISTRATION, registration_text(record))

    # -- selection ----------------------------------------------------------------

    def selected_file(self) -> DiscoveredFile | None:
        """The selected row if it is a found file (skipped entries give None)."""
        rows = self.selectionModel().selectedRows() if self.selectionModel() else []
        return self._rows[rows[0].row()] if rows else None

    def selected_registration_text(self) -> str | None:
        rows = self.selectionModel().selectedRows() if self.selectionModel() else []
        if not rows or self._rows[rows[0].row()] is None:
            return None
        return self.cell_text(rows[0].row(), _REGISTRATION)

    def select_path(self, path: str) -> None:
        key = path_key(path)
        for row, existing in enumerate(self._path_keys):
            if existing and existing == key:
                self.selectRow(row)
                return

    def cell_text(self, row: int, column: int) -> str:
        item = self.item(row, column)
        return item.text() if item else ""

    # -- helpers ---------------------------------------------------------------------

    def _set(self, row: int, values: tuple[str, ...], skipped: bool = False) -> None:
        for column, text in enumerate(values):
            self._set_cell(row, column, text, skipped)

    def _set_cell(self, row: int, column: int, text: str, skipped: bool = False) -> None:
        item = QTableWidgetItem(text)
        if column == _PATH:
            item.setToolTip(text)
        if skipped:
            item.setForeground(QBrush(QColor("#b9770e")))
            font = QFont(item.font())
            font.setItalic(True)
            item.setFont(font)
        self.setItem(row, column, item)
