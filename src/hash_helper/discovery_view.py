"""Reviewable table of a folder-discovery result.

Showing a file here does not register it, hash it, or store anything. Only
files found by discovery can be selected for registration; skipped entries are
listed with the reason, but cannot be registered from this table.
"""

from __future__ import annotations

import os

from PySide6.QtCore import QItemSelection, QItemSelectionModel, QObject, Signal, Slot
from PySide6.QtGui import QFont
from PySide6.QtWidgets import QAbstractItemView, QHeaderView, QTableWidget, QTableWidgetItem

from . import batch
from .discovery import FOUND, DiscoveredFile, DiscoveryResult, discover
from .storage import RegisteredFile, path_key
from .ui import tokens as tk
from .ui.delegates import MONO_RIGHT, MUTED, STATUS, STATUS_KEY_ROLE, install_table_style

HEADERS = ("File name", "Full path", "Size", "Outcome", "Accessibility / details", "Registration", "Batch result")
_NAME, _PATH, _SIZE, _OUTCOME, _DETAILS, _REGISTRATION, _BATCH = range(7)
NOT_REGISTERED = "Not registered"

# How a batch result is drawn (a chip). The icon's shape and the word, not only the colour, say what happened. A registration is
# never drawn as a verification: a registered file is "never verified" here (or "no baseline"), whatever its history.
_BATCH_STATUS = {
    "Queued": tk.UNFINISHED,
    batch.REGISTERED_WITH_BASELINE: tk.NEVER,
    batch.REGISTERED_WITHOUT_BASELINE: tk.NO_BASELINE,
    batch.ALREADY_REGISTERED: tk.NEVER,
    batch.MISSING: tk.MISSING,
    batch.INACCESSIBLE: tk.INACCESSIBLE,
    batch.CHANGED_DURING_HASHING: tk.WARNING,
    batch.HASHING_FAILED: tk.WARNING,
    batch.STORAGE_FAILED: tk.WARNING,
    batch.NOT_ELIGIBLE: tk.WARNING,
    batch.CANCELLED: tk.UNFINISHED,
    batch.NOT_PROCESSED: tk.UNFINISHED,
}
_REGISTRATION_STATUS = {
    NOT_REGISTERED: tk.UNFINISHED,  # nothing has been done yet: it can still be registered
    "Registered, with baseline": tk.NEVER,
    "Registered, no baseline": tk.NO_BASELINE,
}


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
        # Several files can be selected for a reviewed batch registration. Rows that are
        # not eligible (skipped entries, already-registered files) can be looked at, but
        # are never part of what a registration acts on.
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        install_table_style(
            self, {_PATH: MUTED, _SIZE: MONO_RIGHT, _OUTCOME: STATUS, _DETAILS: MUTED, _REGISTRATION: STATUS, _BATCH: STATUS}
        )
        self.setWordWrap(False)
        header = self.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(_PATH, QHeaderView.ResizeMode.Stretch)
        # A very long file name must not push the other columns off screen: the name keeps a bounded, user-adjustable width.
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)
        header.resizeSection(0, self.fontMetrics().averageCharWidth() * 34)
        header.setMinimumSectionSize(self.fontMetrics().averageCharWidth() * 12)
        # One entry per row: a DiscoveredFile for a found file, None for a skipped entry.
        self._rows: list[DiscoveredFile | None] = []
        self._path_keys: list[str] = []
        # Columns are fitted to the width: the registration columns always stay; the path and then the details give way first
        # (the name's tooltip carries both), and "Batch result" appears only once a batch has produced a result.
        self.horizontalHeaderItem(_DETAILS).setToolTip(
            "File attributes only: whether a file can really be read is checked when it is opened."
        )
        self._saved_widths: dict[int, int] = {}
        self._has_batch_results = False
        self.horizontalHeader().setSectionHidden(_BATCH, True)

    # -- fitting the columns to the width ------------------------------------------------------------------------------

    def hidden_columns(self) -> set[int]:
        """The columns left out for want of room (and the batch column before any batch result)."""
        header = self.horizontalHeader()
        return {c for c in (_PATH, _DETAILS, _BATCH) if header.isSectionHidden(c)}

    def _natural_width(self, column: int) -> int:
        header = self.horizontalHeader()
        if header.isSectionHidden(column):
            return self._saved_widths.get(column, 0)
        width = header.sectionSize(column)
        self._saved_widths[column] = width
        return width

    def fit_columns(self) -> None:
        header = self.horizontalHeader()
        room = self.viewport().width()
        if room <= 0:
            return
        show_batch = self._has_batch_results
        fixed = sum(self._natural_width(c) for c in (_NAME, _SIZE, _OUTCOME, _REGISTRATION))
        if show_batch:
            fixed += self._natural_width(_BATCH)
        path_min = header.minimumSectionSize()
        details = self._natural_width(_DETAILS)
        show_details = fixed + details <= room
        show_path = fixed + (details if show_details else 0) + path_min <= room
        for column, show in ((_BATCH, show_batch), (_DETAILS, show_details), (_PATH, show_path)):
            if show == header.isSectionHidden(column):
                if not show:
                    self._natural_width(column)  # remember its width before it is hidden
                header.setSectionHidden(column, not show)

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        super().resizeEvent(event)
        self.fit_columns()

    # -- data ----------------------------------------------------------------

    def clear_result(self) -> None:
        self._rows, self._path_keys = [], []
        self._has_batch_results = False
        self.setRowCount(0)
        self.fit_columns()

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
                    registration_text(registered.get(path_key(found.path))), "—",
                ))
            for offset, skipped in enumerate(result.skipped):
                row = len(result.files) + offset
                name = os.path.basename(skipped.path.rstrip("\\/")) or skipped.path
                self._set(row, (name, skipped.path, "—", skipped.outcome, skipped.details, "—", "—"), skipped=True)
                self.item(row, _NAME).setToolTip(f"{skipped.path}\n{skipped.details}")  # the reason, when the details are hidden
        finally:
            self.setUpdatesEnabled(True)
        self.fit_columns()

    def mark_registered(self, path: str, record: RegisteredFile | None) -> None:
        """Reflect a registration made after the scan (no effect if the file is not listed)."""
        key = path_key(path)
        for row, existing in enumerate(self._path_keys):
            if existing and existing == key:
                self._set_cell(row, _REGISTRATION, registration_text(record))

    def set_batch_outcome(self, path: str, outcome: str, detail: str = "") -> None:
        """Show what a batch registration did with this file."""
        key = path_key(path)
        for row, existing in enumerate(self._path_keys):
            if existing and existing == key:
                if not self._has_batch_results:
                    self._has_batch_results = True
                    self.fit_columns()  # the first batch result brings its column
                self._set_cell(row, _BATCH, outcome)
                item = self.item(row, _BATCH)
                if item is not None:
                    item.setData(STATUS_KEY_ROLE, _BATCH_STATUS.get(outcome))  # the chip
                    if detail:
                        item.setToolTip(detail)

    # -- selection ----------------------------------------------------------------

    def _selected_rows(self) -> list[int]:
        model = self.selectionModel()
        return sorted(index.row() for index in model.selectedRows()) if model else []

    def selected_file(self) -> DiscoveredFile | None:
        """The one selected file. None unless exactly one row is selected and it is a found file."""
        rows = self._selected_rows()
        return self._rows[rows[0]] if len(rows) == 1 else None

    def selected_registration_text(self) -> str | None:
        rows = self._selected_rows()
        if len(rows) != 1 or self._rows[rows[0]] is None:
            return None
        return self.cell_text(rows[0], _REGISTRATION)

    def _is_eligible(self, row: int) -> bool:
        return self._rows[row] is not None and self.cell_text(row, _REGISTRATION) == NOT_REGISTERED

    def selected_count(self) -> int:
        """Selected FILES (skipped entries are not files)."""
        return sum(1 for row in self._selected_rows() if self._rows[row] is not None)

    def selected_eligible_files(self) -> list[DiscoveredFile]:
        """Selected files that can be registered right now, in list order."""
        return [self._rows[row] for row in self._selected_rows() if self._is_eligible(row)]

    def eligible_count(self) -> int:
        """Every file in the list that is not registered yet (what Select All would select)."""
        return sum(1 for row in range(len(self._rows)) if self._is_eligible(row))

    def select_all_eligible(self) -> None:
        """Select every eligible file. Skipped and already-registered entries are left out."""
        selection = QItemSelection()
        for row in range(len(self._rows)):
            if self._is_eligible(row):
                selection.select(self.model().index(row, 0), self.model().index(row, len(HEADERS) - 1))
        self.selectionModel().select(
            selection,
            QItemSelectionModel.SelectionFlag.ClearAndSelect | QItemSelectionModel.SelectionFlag.Rows,
        )

    def clear_selection(self) -> None:
        self.clearSelection()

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
        if column == _NAME and 0 <= row < len(self._rows):
            entry = self._rows[row]
            if entry is not None:
                item.setToolTip(f"{entry.path}\n{entry.details}")  # what a narrow window leaves out of the table
        if column == _OUTCOME and not skipped:
            item.setData(STATUS_KEY_ROLE, tk.NEVER)  # Found: neutral (a listing says nothing about the file's state)
        elif column == _REGISTRATION:
            item.setData(STATUS_KEY_ROLE, _REGISTRATION_STATUS.get(text))
        if skipped:
            if column == _OUTCOME:
                item.setData(STATUS_KEY_ROLE, tk.WARNING)  # a skipped entry is marked with the warning chip
            font = QFont(item.font())
            font.setItalic(True)
            item.setFont(font)
        self.setItem(row, column, item)
