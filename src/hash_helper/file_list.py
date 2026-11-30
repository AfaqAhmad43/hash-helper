"""Table of registered files with their STORED verification history.

Records and history both come from the database; nothing is kept in memory only.
Two columns keep the newest attempt and the last definitive finding apart, so an
older result can never stand in for a newer attempt:

* "Latest attempt": the newest verification attempt for the file, whatever became
  of it (a result, cancelled, aborted, or no completion recorded).
* "Last definitive verification": the newest MATCH / CHANGED / MISSING /
  INACCESSIBLE result. It is always shown with the time it was recorded, labelled
  historical, and marked when it is older than the latest attempt. A stored MATCH
  describes the file at that moment only; it is never proof of its current state.
"""

from __future__ import annotations

from types import MappingProxyType

from PySide6.QtCore import Qt
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import QAbstractItemView, QHeaderView, QTableWidget, QTableWidgetItem

from .storage import (
    ATTEMPT_ABORTED,
    ATTEMPT_CANCELLED,
    ATTEMPT_NO_COMPLETION,
    OUTCOME_INCOMPLETE,
    FileHistory,
    RegisteredFile,
)
from .verification import CHANGED, INACCESSIBLE, MATCH, MISSING

_NO_ATTEMPTS = MappingProxyType({})  # a library in which nothing has been verified
UNVERIFIED = "UNVERIFIED"
NO_BASELINE = "No baseline"
NEVER_ATTEMPTED = "UNVERIFIED (never attempted)"
HISTORY_UNAVAILABLE = "History unavailable"
IN_PROGRESS = "Verification in progress…"  # a file in the run that is running right now (known in memory, not stored)
HEADERS = ("File name", "Full path", "Registered (UTC)", "Latest attempt", "Last definitive verification")
_NAME, _PATH, _REGISTERED, _ATTEMPT, _DEFINITIVE = range(5)

HISTORICAL_TOOLTIP = (
    "A historical record of the file at that moment. It does not show the file's current state: "
    "the file may have changed since. Verify again to check it now."
)

# Stored results are history, so none is drawn in a reassuring colour: MATCH is neutral grey.
_NEUTRAL = "#5d6d7e"
_COLORS = {
    MATCH: _NEUTRAL,
    CHANGED: "#c0392b",
    MISSING: "#b9770e",
    INACCESSIBLE: "#b9770e",
    OUTCOME_INCOMPLETE: "#b9770e",
    ATTEMPT_CANCELLED: _NEUTRAL,
    ATTEMPT_ABORTED: "#b9770e",
    ATTEMPT_NO_COMPLETION: "#b9770e",
    UNVERIFIED: "#7f8c8d",
}


def format_utc(iso_timestamp: str) -> str:
    """``2026-11-29T18:46:27+00:00`` -> ``2026-11-29 18:46:27``."""
    return iso_timestamp.replace("T", " ").split("+")[0]


def attempt_text(history: FileHistory) -> str:
    """The latest attempt, always with its time."""
    when = f"{format_utc(history.attempt_at)} UTC"
    state = history.attempt_state
    if state == OUTCOME_INCOMPLETE:
        return f"Could not be completed, recorded {when}"
    if state == ATTEMPT_CANCELLED:
        return f"Cancelled, no result (started {when})"
    if state == ATTEMPT_ABORTED:
        return f"Aborted, no result (started {when})"
    if state == ATTEMPT_NO_COMPLETION:
        return f"No completion recorded (started {when})"
    return f"{state}, recorded {when}"


def definitive_text(history: FileHistory, newer_attempt_pending: bool = False) -> str:
    """The last definitive finding: historical, timestamped, and marked when it is not the newest attempt.

    ``newer_attempt_pending``: the file is part of a verification run that is still running, so whatever
    finding is stored is older than that attempt.
    """
    result = history.definitive
    if result is None:
        return "None yet"
    text = f"{result.outcome}, recorded {format_utc(result.checked_at)} UTC (historical)"
    if newer_attempt_pending or not history.definitive_is_latest_attempt:
        text += ", older than the latest attempt"
    return text


class RegisteredFileTable(QTableWidget):
    def __init__(self, parent=None) -> None:
        super().__init__(0, len(HEADERS), parent)
        self.setHorizontalHeaderLabels(HEADERS)
        self.verticalHeader().setVisible(False)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        self.setAlternatingRowColors(True)
        self.setWordWrap(False)
        self.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        header = self.horizontalHeader()
        header.setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(_PATH, QHeaderView.ResizeMode.Stretch)
        self._records: list[RegisteredFile] = []
        self._history = _NO_ATTEMPTS  # None: the history could not be loaded
        self._pending: set[int] = set()  # files in the verification run that is running now, not yet saved

    # -- data ----------------------------------------------------------------

    def load(self, records: list[RegisteredFile], history=_NO_ATTEMPTS) -> None:
        """Replace the rows, keeping the selection.

        ``history`` is the stored verification history keyed by file id; a file
        without an entry has never been attempted (the default). ``None`` means the
        history could not be loaded, which is shown as such rather than as "never attempted".
        """
        selected = self.selected_ids()
        self._records = list(records)
        self._history = None if history is None else dict(history)
        self.setRowCount(len(self._records))
        for row in range(len(self._records)):
            self._fill_row(row)
        self.select_ids(selected)

    def set_pending(self, record_ids) -> None:
        """Mark the files of the run that is running now. They show "in progress" until their result is stored."""
        self._pending = set(record_ids)
        for row in range(len(self._records)):
            self._fill_row(row)

    def update_history(self, record_id: int, history: FileHistory | None) -> None:
        """Show one file's freshly stored history (read from the database) without reloading the table."""
        self._pending.discard(record_id)
        if self._history is None:
            return
        if history is None:
            self._history.pop(record_id, None)
        else:
            self._history[record_id] = history
        for row, record in enumerate(self._records):
            if record.id == record_id:
                self._fill_row(row)

    def history_of(self, record_id: int) -> FileHistory | None:
        return (self._history or {}).get(record_id)

    # -- selection -----------------------------------------------------------

    def _selected_rows(self) -> list[int]:
        model = self.selectionModel()
        return sorted(index.row() for index in model.selectedRows()) if model else []

    def selected_records(self) -> list[RegisteredFile]:
        """Every selected registration, in list order."""
        return [self._records[row] for row in self._selected_rows() if row < len(self._records)]

    def selected_ids(self) -> list[int]:
        return [record.id for record in self.selected_records()]

    def selected_count(self) -> int:
        return len(self.selected_records())

    def selected_id(self) -> int | None:
        """The selected file's id, or None unless exactly one row is selected."""
        ids = self.selected_ids()
        return ids[0] if len(ids) == 1 else None

    def selected_record(self) -> RegisteredFile | None:
        """The selected registration, or None unless exactly one row is selected (single-file actions)."""
        records = self.selected_records()
        return records[0] if len(records) == 1 else None

    def select_id(self, record_id: int) -> None:
        for row, record in enumerate(self._records):
            if record.id == record_id:
                self.selectRow(row)
                return

    def select_ids(self, record_ids) -> None:
        """Select exactly these rows (those that exist), leaving anything else unselected."""
        wanted = set(record_ids)
        model = self.selectionModel()
        if model is None:
            return
        self.clearSelection()
        if not wanted:
            return
        flags = model.SelectionFlag.Select | model.SelectionFlag.Rows
        for row, record in enumerate(self._records):
            if record.id in wanted:
                model.select(self.model().index(row, 0), flags)

    # -- helpers ---------------------------------------------------------------

    def cell_text(self, row: int, column: int) -> str:
        item = self.item(row, column)
        return item.text() if item else ""

    def _fill_row(self, row: int) -> None:
        record = self._records[row]
        history = (self._history or {}).get(record.id)
        if record.id in self._pending:
            attempt = IN_PROGRESS
            definitive = definitive_text(history, True) if history is not None else "None yet"
            key = UNVERIFIED
            attempt_tip = (
                "This file is part of a verification run that is still running. Its result is saved, and "
                "shown here, as soon as it is known."
            )
            definitive_tip = (
                HISTORICAL_TOOLTIP
                if history is not None and history.definitive
                else "No MATCH, CHANGED, MISSING or INACCESSIBLE result is stored for this file."
            )
        elif self._history is None:
            attempt, definitive = HISTORY_UNAVAILABLE, HISTORY_UNAVAILABLE
            attempt_tip = definitive_tip = "The stored verification history could not be loaded."
            key = UNVERIFIED
        elif history is not None:
            attempt, definitive = attempt_text(history), definitive_text(history)
            key = history.attempt_state
            attempt_tip = "The newest verification attempt for this file." + (
                f" Reason: {history.attempt_reason}." if history.attempt_reason else ""
            )
            definitive_tip = (
                HISTORICAL_TOOLTIP
                if history.definitive
                else "No MATCH, CHANGED, MISSING or INACCESSIBLE result is stored for this file."
            )
            if history.attempt_state == ATTEMPT_NO_COMPLETION:
                attempt_tip = (
                    "A verification of this file was started and no completion was recorded. The application "
                    "cannot tell whether it stopped unexpectedly or whether another instance of Hash-Helper "
                    "is still working on it."
                )
        elif record.baseline_sha256 is None:
            attempt = definitive = NO_BASELINE
            key = UNVERIFIED
            attempt_tip = definitive_tip = (
                "Registered without a baseline. It cannot be verified until a trusted "
                "baseline is explicitly authorized."
            )
        else:
            attempt, definitive = NEVER_ATTEMPTED, "None yet"
            key = UNVERIFIED
            attempt_tip = "No verification has been attempted for this file."
            definitive_tip = "No verification result is stored for this file."
        values = (
            record.file_name,
            record.path,
            format_utc(record.registered_at),
            attempt,
            definitive,
        )
        for column, text in enumerate(values):
            item = QTableWidgetItem(text)
            if column == _PATH:
                item.setToolTip(record.path)
            if column == _ATTEMPT:
                item.setForeground(QBrush(QColor(_COLORS.get(key, _COLORS[UNVERIFIED]))))
                font = item.font()
                font.setBold(True)
                item.setFont(font)
                item.setToolTip(attempt_tip)
            if column == _DEFINITIVE:
                result = history.definitive if history else None
                item.setForeground(QBrush(QColor(_COLORS.get(result.outcome, _NEUTRAL) if result else _NEUTRAL)))
                item.setToolTip(definitive_tip)
            self.setItem(row, column, item)
