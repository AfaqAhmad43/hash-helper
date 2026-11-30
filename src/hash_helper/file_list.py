"""Table of registered files with their status for the CURRENT SESSION.

Records come from the database. Every record starts as UNVERIFIED. A status
set here (MATCH, CHANGED, MISSING, INACCESSIBLE) comes from a verification run
in this session only: it is kept in memory, never stored, and is shown with the
time it was checked so that it is not mistaken for a current or persisted result.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import QAbstractItemView, QHeaderView, QTableWidget, QTableWidgetItem

from .storage import RegisteredFile
from .verification import CHANGED, INACCESSIBLE, MATCH, MISSING

UNVERIFIED = "UNVERIFIED"
HEADERS = ("File name", "Full path", "Registered (UTC)", "Status", "Checked (this session)")
_NAME, _PATH, _REGISTERED, _STATUS, _CHECKED = range(5)

# Dark enough to read on light and dark themes; the status text always carries the meaning.
_COLORS = {
    MATCH: "#1b7f3b",
    CHANGED: "#c0392b",
    MISSING: "#b9770e",
    INACCESSIBLE: "#b9770e",
    UNVERIFIED: "#7f8c8d",
}


def format_utc(iso_timestamp: str) -> str:
    """``2026-11-29T18:46:27+00:00`` -> ``2026-11-29 18:46:27``."""
    return iso_timestamp.replace("T", " ").split("+")[0]


class RegisteredFileTable(QTableWidget):
    def __init__(self, parent=None) -> None:
        super().__init__(0, len(HEADERS), parent)
        self.setHorizontalHeaderLabels(HEADERS)
        self.verticalHeader().setVisible(False)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self.setAlternatingRowColors(True)
        self.setWordWrap(False)
        self.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        header = self.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(_PATH, QHeaderView.ResizeMode.Stretch)
        self._records: list[RegisteredFile] = []
        self._results: dict[int, tuple[str, str]] = {}  # record id -> (status, checked at)

    # -- data ----------------------------------------------------------------

    def load(self, records: list[RegisteredFile]) -> None:
        """Replace the rows, keeping the selection and this session's results."""
        selected_id = self.selected_id()
        self._records = list(records)
        ids = {r.id for r in self._records}
        self._results = {i: v for i, v in self._results.items() if i in ids}
        self.setRowCount(len(self._records))
        for row in range(len(self._records)):
            self._fill_row(row)
        if selected_id is not None:
            self.select_id(selected_id)

    def set_result(self, record_id: int, status: str, checked_at: str) -> None:
        """Show a verification result from this session (never stored)."""
        self._results[record_id] = (status, checked_at)
        for row, record in enumerate(self._records):
            if record.id == record_id:
                self._fill_row(row)

    def status_of(self, record_id: int) -> str:
        return self._results.get(record_id, (UNVERIFIED, ""))[0]

    # -- selection -----------------------------------------------------------

    def selected_id(self) -> int | None:
        rows = self.selectionModel().selectedRows() if self.selectionModel() else []
        return self._records[rows[0].row()].id if rows else None

    def selected_record(self) -> RegisteredFile | None:
        rows = self.selectionModel().selectedRows() if self.selectionModel() else []
        return self._records[rows[0].row()] if rows else None

    def select_id(self, record_id: int) -> None:
        for row, record in enumerate(self._records):
            if record.id == record_id:
                self.selectRow(row)
                return

    # -- helpers ---------------------------------------------------------------

    def cell_text(self, row: int, column: int) -> str:
        item = self.item(row, column)
        return item.text() if item else ""

    def _fill_row(self, row: int) -> None:
        record = self._records[row]
        status, checked_at = self._results.get(record.id, (record.status, ""))
        values = (
            record.file_name,
            record.path,
            format_utc(record.registered_at),
            status,
            checked_at or "—",
        )
        for column, text in enumerate(values):
            item = QTableWidgetItem(text)
            if column == _PATH:
                item.setToolTip(record.path)
            if column == _STATUS:
                item.setForeground(QBrush(QColor(_COLORS.get(status, _COLORS[UNVERIFIED]))))
                font = item.font()
                font.setBold(True)
                item.setFont(font)
                if checked_at:
                    item.setToolTip(f"Result of a verification run at {checked_at} in this session. Not stored.")
                elif record.baseline_sha256 is None:
                    item.setToolTip(
                        "Registered without a baseline. It cannot be verified until a trusted "
                        "baseline is explicitly authorized."
                    )
                else:
                    item.setToolTip("Not verified in this session.")
            self.setItem(row, column, item)
