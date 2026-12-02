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

The table is a Qt model/view. The model holds the records once, keeps the visible rows as a list of
indexes (sorted and filtered by the model itself), and builds a row's display text only when the view
asks for that row. Nothing is ever set cell by cell and no column is sized from its contents, so
reloading, sorting and filtering stay fast with very large libraries. Sorting and filtering only change
what is shown: they never change a record, a baseline, or which files a verification run covers.
"""

from __future__ import annotations

from types import MappingProxyType

from PySide6.QtCore import (
    QAbstractTableModel,
    QItemSelection,
    QItemSelectionModel,
    QModelIndex,
    Qt,
    Signal,
)
from PySide6.QtGui import QBrush, QColor
from PySide6.QtWidgets import QAbstractItemView, QApplication, QHeaderView, QTableView

from .storage import (
    ATTEMPT_ABORTED,
    ATTEMPT_CANCELLED,
    ATTEMPT_NO_COMPLETION,
    DEFINITIVE_OUTCOMES,
    OUTCOME_INCOMPLETE,
    FileHistory,
    RegisteredFile,
)
from . import timefmt
from .ui import status as ui_status
from .ui import theme, tokens as tk
from .ui.delegates import MONO_RIGHT, MUTED, ROW_PROBLEM_ROLE, STATUS, STATUS_KEY_ROLE, install_table_style

_NO_ATTEMPTS = MappingProxyType({})  # a library in which nothing has been verified
UNVERIFIED = "UNVERIFIED"
NO_BASELINE = "No baseline"
NEVER_ATTEMPTED = "UNVERIFIED (never attempted)"
HISTORY_UNAVAILABLE = "History unavailable"
IN_PROGRESS = "Verification in progress…"  # a file in the run that is running right now (known in memory, not stored)
HEADERS = (
    "File name",
    "Full path",
    "Size",
    "Registered",
    "Latest attempt",
    "Last definitive verification",
)
NAME, PATH, SIZE, REGISTERED, ATTEMPT, DEFINITIVE = range(6)
AUTO_HIDE = (REGISTERED, PATH)  # left out, in this order, when the table is too narrow for every column

HISTORICAL_TOOLTIP = (
    "A historical record of the file at that moment. It does not show the file's current state: "
    "the file may have changed since. Verify again to check it now."
)

# Status filter. Every choice is about what is STORED (the last definitive result, or the latest attempt),
# never about a file's current state. A file can match more than one choice, for example a file whose last
# definitive result is MATCH and whose latest attempt did not finish.
CAT_CHANGED, CAT_MISSING, CAT_INACCESSIBLE, CAT_MATCH = 1, 2, 4, 8
CAT_NEVER, CAT_NO_BASELINE, CAT_UNFINISHED = 16, 32, 64
STATUS_FILTERS = (
    ("All files", 0),
    ("Last result: Changed", CAT_CHANGED),
    ("Last result: Missing", CAT_MISSING),
    ("Last result: Inaccessible", CAT_INACCESSIBLE),
    ("Last result: Match (historical)", CAT_MATCH),
    ("Never verified (has a baseline)", CAT_NEVER),
    ("No baseline", CAT_NO_BASELINE),
    ("Latest attempt not finished", CAT_UNFINISHED),
)
MAX_SELECTION_RANGES = 25_000  # see RegisteredFileTable.select_ids
_OUTCOME_BITS = {
    ui_status.OUTCOME_MATCH: CAT_MATCH,
    ui_status.OUTCOME_CHANGED: CAT_CHANGED,
    ui_status.OUTCOME_MISSING: CAT_MISSING,
    ui_status.OUTCOME_INACCESSIBLE: CAT_INACCESSIBLE,
}


def format_utc(iso_timestamp: str) -> str:
    """``2026-11-29T18:46:27+00:00`` -> ``2026-11-29 18:46:27``."""
    return iso_timestamp.replace("T", " ").split("+")[0]


def attempt_text(history: FileHistory) -> str:
    """The latest attempt, always with its age (the exact times are in the tooltip and the file panel)."""
    when = timefmt.age_text(history.attempt_at)
    state = history.attempt_state
    if state == OUTCOME_INCOMPLETE:
        return f"Could not be completed, {when}"
    if state == ATTEMPT_CANCELLED:
        return f"Cancelled, no result (started {when})"
    if state == ATTEMPT_ABORTED:
        return f"Aborted, no result (started {when})"
    if state == ATTEMPT_NO_COMPLETION:
        return f"No completion recorded (started {when})"
    return f"{state}, {when}"


def definitive_text(history: FileHistory, newer_attempt_pending: bool = False) -> str:
    """The last definitive finding: marked historical, flagged when it is not the newest attempt, then its age.

    The qualifiers come BEFORE the age, so a narrow column that has to cut the end of the sentence cuts the age and
    never the words that say this is an old record.

    ``newer_attempt_pending``: the file is part of a verification run that is still running, so whatever
    finding is stored is older than that attempt.
    """
    result = history.definitive
    if result is None:
        return "None yet"
    text = f"{result.outcome}, historical"
    if newer_attempt_pending or not history.definitive_is_latest_attempt:
        text += ", older than the latest attempt"
    return f"{text}, {timefmt.age_text(result.checked_at)}"


def format_size_compact(size: int) -> str:
    """``812 B``, ``1.5 MiB``: short enough for a column (the exact size is in the tooltip)."""
    if size < 1024:
        return f"{size:,} B"
    value = float(size)
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        value /= 1024
        if value < 1024 or unit == "TiB":
            return f"{value:.1f} {unit}"
    raise AssertionError("unreachable")


class _Row:
    """What one row shows. Built on demand, only for rows the view actually asks about."""

    __slots__ = ("size", "size_tip", "attempt", "attempt_tip", "attempt_key", "definitive", "definitive_tip", "definitive_key",
                 "problem", "attempt_at", "definitive_at")

    def __init__(self, record: RegisteredFile, history_loaded: bool, history: FileHistory | None, pending: bool) -> None:
        self.size = format_size_compact(record.size_bytes)
        self.size_tip = (
            f"{record.size_bytes:,} bytes, as recorded when the file was registered. "
            "The file's size now may differ."
        )
        if pending:
            attempt = IN_PROGRESS
            definitive = definitive_text(history, True) if history is not None else "None yet"
            key = tk.UNFINISHED
            attempt_tip = (
                "This file is part of a verification run that is still running. Its result is saved, and "
                "shown here, as soon as it is known."
            )
            definitive_tip = (
                HISTORICAL_TOOLTIP
                if history is not None and history.definitive
                else "No MATCH, CHANGED, MISSING or INACCESSIBLE result is stored for this file."
            )
        elif not history_loaded:
            attempt, definitive = HISTORY_UNAVAILABLE, HISTORY_UNAVAILABLE
            attempt_tip = definitive_tip = "The stored verification history could not be loaded."
            key = None
        elif history is not None:
            attempt, definitive = attempt_text(history), definitive_text(history)
            key = ui_status.key_for_attempt(history.attempt_state)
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
            key = tk.NO_BASELINE
            attempt_tip = definitive_tip = (
                "Registered without a baseline. It cannot be verified until a trusted "
                "baseline is explicitly authorized."
            )
        else:
            attempt, definitive = NEVER_ATTEMPTED, "None yet"
            key = tk.NEVER
            attempt_tip = "No verification has been attempted for this file."
            definitive_tip = "No verification result is stored for this file."
        result = history.definitive if history and history_loaded else None
        # the exact times (local with its offset, and UTC) are one hover away, and in the file panel
        self.attempt_at = history.attempt_at if history is not None and history_loaded and not pending else None
        self.definitive_at = result.checked_at if result is not None else None
        if self.attempt_at:
            attempt_tip += "\n\n" + timefmt.exact_tooltip(self.attempt_at)
        if self.definitive_at:
            definitive_tip += "\n\n" + timefmt.exact_tooltip(self.definitive_at)
        self.attempt, self.attempt_tip, self.attempt_key = attempt, attempt_tip, key
        self.definitive, self.definitive_tip = definitive, definitive_tip
        if not history_loaded:
            self.definitive_key = None
        elif result is not None:
            self.definitive_key = ui_status.key_for_outcome(result.outcome)
        else:
            self.definitive_key = tk.NO_BASELINE if record.baseline_sha256 is None and history is None else None
        self.problem = ui_status.problem_key(result.outcome) if result is not None else None


_BRUSHES: dict[str, QBrush] = {}


def _brush(color: str) -> QBrush:
    brush = _BRUSHES.get(color)
    if brush is None:
        brush = _BRUSHES[color] = QBrush(QColor(color))
    return brush


class RegisteredFilesModel(QAbstractTableModel):
    """The registered files, sorted and filtered here (not by a proxy), with display text built lazily."""

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._records: list[RegisteredFile] = []
        self._history: dict[int, FileHistory] | None = {}  # None: the history could not be loaded
        self._pending: set[int] = set()  # files in the verification run that is running now, not yet saved
        self._blobs: list[str] = []  # lower-cased "name path" per record, for the search
        self._cats: list[int] = []  # status-filter bits per record
        self._index_of_id: dict[int, int] = {}
        self._cache: dict[int, _Row] = {}
        self._sorted: list[int] = []  # every record index, in the chosen sort order
        self._order: list[int] = []  # the visible record indexes (the rows), in the same order
        self._row_of_cache: list[int] | None = None  # record index -> row, or -1 when hidden by the filter
        self._sort_column = -1
        self._sort_order = Qt.SortOrder.AscendingOrder
        self._terms: tuple[str, ...] = ()
        self._mask = 0
        self.path_column_hidden = False  # then the name's tooltip also gives the full path

    def facts_for_id(self, record_id: int):
        """What the list shows in the two verification columns for a registered file, plus the stored times, or None.

        ``(attempt, attempt key, definitive, definitive key, attempt time, definitive time)``; the times are the stored
        UTC timestamps (None when there is none), for the panel's exact local times.
        """
        index = self._index_of_id.get(record_id)
        if index is None:
            return None
        row = self._row(index)
        return row.attempt, row.attempt_key, row.definitive, row.definitive_key, row.attempt_at, row.definitive_at

    def refresh_ages(self, first: int, last: int) -> None:
        """Ages move on with the clock: forget the built row text (rows are rebuilt lazily, only when drawn) and tell the
        view that the rows it shows, ``first`` to ``last``, may read differently. Nothing is reloaded or re-sorted."""
        self._cache = {}
        count = len(self._order)
        if count == 0 or last < first:
            return
        first, last = max(0, first), min(count - 1, last)
        roles = [Qt.ItemDataRole.DisplayRole, Qt.ItemDataRole.ToolTipRole]
        self.dataChanged.emit(self.index(first, REGISTERED), self.index(last, DEFINITIVE), roles)

    # -- Qt model interface ----------------------------------------------------

    def rowCount(self, parent=QModelIndex()) -> int:  # noqa: N802 (Qt naming)
        return 0 if parent.isValid() else len(self._order)

    def columnCount(self, parent=QModelIndex()) -> int:  # noqa: N802 (Qt naming)
        return 0 if parent.isValid() else len(HEADERS)

    def headerData(self, section, orientation, role=Qt.ItemDataRole.DisplayRole):  # noqa: N802 (Qt naming)
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.DisplayRole:
            return HEADERS[section]
        if orientation == Qt.Orientation.Horizontal and role == Qt.ItemDataRole.TextAlignmentRole:
            right = section == SIZE  # sizes are right-aligned, so their header is too
            return int((Qt.AlignmentFlag.AlignRight if right else Qt.AlignmentFlag.AlignLeft) | Qt.AlignmentFlag.AlignVCenter)
        return None

    def flags(self, index):
        if not index.isValid():
            return Qt.ItemFlag.NoItemFlags
        return Qt.ItemFlag.ItemIsEnabled | Qt.ItemFlag.ItemIsSelectable

    def data(self, index, role=Qt.ItemDataRole.DisplayRole):
        if not index.isValid() or index.row() >= len(self._order):
            return None
        column = index.column()
        record_index = self._order[index.row()]
        record = self._records[record_index]
        if role == Qt.ItemDataRole.DisplayRole:
            if column == NAME:
                return record.file_name
            if column == PATH:
                return record.path
            if column == REGISTERED:
                return timefmt.age_text(record.registered_at)
            row = self._row(record_index)
            if column == SIZE:
                return row.size
            return row.attempt if column == ATTEMPT else row.definitive
        if role == Qt.ItemDataRole.ToolTipRole:
            if column == NAME:
                return record.file_name + ("\n" + record.path if self.path_column_hidden else "")
            if column == PATH:
                return record.path
            if column == REGISTERED:
                return timefmt.exact_tooltip(record.registered_at)
            if column == SIZE:
                return self._row(record_index).size_tip
            if column == ATTEMPT:
                return self._row(record_index).attempt_tip
            if column == DEFINITIVE:
                return self._row(record_index).definitive_tip
            return None
        if role == STATUS_KEY_ROLE:
            if column == ATTEMPT:
                return self._row(record_index).attempt_key
            if column == DEFINITIVE:
                return self._row(record_index).definitive_key
            return None
        if role == ROW_PROBLEM_ROLE:
            return self._row(record_index).problem if column == NAME else None
        if role == Qt.ItemDataRole.ForegroundRole:  # the delegate paints from the tokens; this serves other readers
            if column in (ATTEMPT, DEFINITIVE):
                row = self._row(record_index)
                key = row.attempt_key if column == ATTEMPT else row.definitive_key
                style = theme.tokens().status.get(key)
                return _brush(style.fg if style else theme.tokens().text_muted)
            return None
        if role == Qt.ItemDataRole.TextAlignmentRole and column == SIZE:
            return int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter)
        return None

    def sort(self, column: int, order=Qt.SortOrder.AscendingOrder) -> None:
        """Sort the rows (column -1: back to registration order). Only the order changes, never a record."""
        column = column if 0 <= column < len(HEADERS) else -1
        if column == self._sort_column and (column < 0 or order == self._sort_order):
            return  # already in this order (Qt asks twice for one click on a header)
        self.beginResetModel()
        self._sort_column = column
        self._sort_order = order
        self._rebuild_order(resort=True)
        self.endResetModel()

    # -- data ------------------------------------------------------------------

    def load(self, records: list[RegisteredFile], history=_NO_ATTEMPTS) -> None:
        """Replace the records. ``history`` is keyed by file id; ``None`` means it could not be loaded."""
        self.beginResetModel()
        self._records = list(records)
        self._history = None if history is None else dict(history)
        self._index_of_id = {record.id: i for i, record in enumerate(self._records)}
        self._blobs = [(r.file_name + "\n" + r.path).casefold() for r in self._records]
        self._cache = {}
        self._cats = [self._category(r) for r in self._records]
        self._rebuild_order(resort=True)
        self.endResetModel()

    def set_pending(self, record_ids) -> None:
        """Mark the files of the run that is running now. They show "in progress" until their result is stored."""
        self._pending = set(record_ids)
        self._cache = {}
        self._rows_changed(0, len(self._order) - 1)

    def update_history(self, record_id: int, history: FileHistory | None) -> None:
        """Show one file's freshly stored history without reloading, re-sorting or re-filtering.

        The row stays where it is until the next reload, sort or filter change.
        """
        self._pending.discard(record_id)
        if self._history is None:
            return
        if history is None:
            self._history.pop(record_id, None)
        else:
            self._history[record_id] = history
        index = self._index_of_id.get(record_id)
        if index is None:
            return
        self._cats[index] = self._category(self._records[index])
        self._cache.pop(index, None)
        row = self._row_of[index]
        if row >= 0:
            self._rows_changed(row, row)

    def set_filter(self, text: str, mask: int = 0) -> None:
        """Show only the files whose name or path contains every word of ``text`` and that fit the status choice."""
        terms = tuple(text.casefold().split())
        if terms == self._terms and mask == self._mask:
            return
        self.beginResetModel()
        self._terms, self._mask = terms, mask
        self._rebuild_order(resort=False)
        self.endResetModel()

    def history_of(self, record_id: int) -> FileHistory | None:
        return (self._history or {}).get(record_id)

    # -- lookups -----------------------------------------------------------------

    def total_count(self) -> int:
        """Every registered file, whatever the filter shows."""
        return len(self._records)

    def record_at(self, row: int) -> RegisteredFile:
        return self._records[self._order[row]]

    def rows_for_ids(self, record_ids) -> list[int]:
        """The visible rows of these registrations, ascending (hidden or unknown ones are left out)."""
        rows = []
        for record_id in record_ids:
            index = self._index_of_id.get(record_id)
            if index is not None and self._row_of[index] >= 0:
                rows.append(self._row_of[index])
        rows.sort()
        return rows

    @property
    def filter_active(self) -> bool:
        return bool(self._terms) or self._mask != 0

    # -- internals -----------------------------------------------------------------

    @property
    def _row_of(self) -> list[int]:
        row_of = self._row_of_cache
        if row_of is None:
            row_of = [-1] * len(self._records)
            for row, record_index in enumerate(self._order):
                row_of[record_index] = row
            self._row_of_cache = row_of
        return row_of

    def _rows_changed(self, first: int, last: int) -> None:
        if self._order and first <= last:
            self.dataChanged.emit(self.index(first, 0), self.index(last, len(HEADERS) - 1))

    def _row(self, record_index: int) -> _Row:
        row = self._cache.get(record_index)
        if row is None:
            record = self._records[record_index]
            history = None if self._history is None else self._history.get(record.id)
            row = self._cache[record_index] = _Row(
                record, self._history is not None, history, record.id in self._pending
            )
        return row

    def _category(self, record: RegisteredFile) -> int:
        if self._history is None:
            return 0
        history = self._history.get(record.id)
        if history is None:
            return CAT_NO_BASELINE if record.baseline_sha256 is None else CAT_NEVER
        bits = 0
        if history.definitive is not None:
            bits |= _OUTCOME_BITS[history.definitive.outcome]
        if history.attempt_state not in DEFINITIVE_OUTCOMES:
            bits |= CAT_UNFINISHED
        return bits

    def _sort_keys(self, column: int) -> list:
        records = self._records
        if column == NAME:
            return [r.file_name.casefold() for r in records]
        if column == PATH:
            return [r.path.casefold() for r in records]
        if column == SIZE:
            return [r.size_bytes for r in records]
        if column == REGISTERED:
            return [r.registered_at for r in records]
        history = self._history or {}
        if column == ATTEMPT:
            return [(h.attempt_state, h.attempt_at) if (h := history.get(r.id)) else ("", "") for r in records]
        return [
            (h.definitive.outcome, h.definitive.checked_at) if (h := history.get(r.id)) and h.definitive else ("", "")
            for r in records
        ]

    def _rebuild_order(self, resort: bool) -> None:
        if resort:
            count = len(self._records)
            if self._sort_column < 0:
                self._sorted = list(range(count))
            else:
                keys = self._sort_keys(self._sort_column)
                # sorted() is stable, also when reversed, so ties keep registration order
                self._sorted = sorted(
                    range(count), key=keys.__getitem__, reverse=self._sort_order == Qt.SortOrder.DescendingOrder
                )
        order = self._sorted
        if self._mask:  # one pass per condition: a plain comprehension per pass is the fastest way to filter in Python
            cats, mask = self._cats, self._mask
            order = [i for i in order if cats[i] & mask]
        for term in self._terms:
            blobs = self._blobs
            order = [i for i in order if term in blobs[i]]
        self._order = order
        self._row_of_cache = None  # built on first use: only updates and selection need it


class RegisteredFileTable(QTableView):
    """The view. Keeps the behaviour the window relies on: selection by id, search, status filter, sorting."""

    itemSelectionChanged = Signal()  # the selection changed (also after a reload, sort or filter)

    def __init__(self, parent=None) -> None:
        super().__init__(parent)
        self._saved_widths: dict[int, int] = {}  # widths of columns hidden for want of room (see fit_columns)
        self._model = RegisteredFilesModel(self)
        self.setModel(self._model)
        self.verticalHeader().setVisible(False)
        self.verticalHeader().setSectionResizeMode(QHeaderView.ResizeMode.Fixed)  # no per-row measuring
        self.verticalHeader().setDefaultSectionSize(tk.ROW_HEIGHT)
        self.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self.setSelectionMode(QAbstractItemView.SelectionMode.ExtendedSelection)
        install_table_style(self, {PATH: MUTED, SIZE: MONO_RIGHT, REGISTERED: MUTED, ATTEMPT: STATUS, DEFINITIVE: STATUS})
        self.setWordWrap(False)
        self.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        self.setHorizontalScrollMode(QAbstractItemView.ScrollMode.ScrollPerPixel)
        header = self.horizontalHeader()
        header.setSectionsClickable(True)
        header.setMinimumSectionSize(self.fontMetrics().averageCharWidth() * 14)  # the stretching path never shrinks to an unreadable sliver
        # Column widths are set once, from the font, and then belong to the user: nothing here ever sizes a
        # column from its contents (that cost grows with the square of the row count when rows are reloaded).
        # The path takes whatever space is left.
        char = self.fontMetrics().averageCharWidth()
        for column, chars in ((NAME, 22), (SIZE, 10), (REGISTERED, 17), (ATTEMPT, 30), (DEFINITIVE, 37)):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Interactive)
            header.resizeSection(column, chars * char)
        header.setSectionResizeMode(PATH, QHeaderView.ResizeMode.Stretch)
        header.setSortIndicator(-1, Qt.SortOrder.AscendingOrder)  # start in registration order
        header.setSortIndicatorClearable(True)  # a third click on a column goes back to registration order
        self.setSortingEnabled(True)
        # Every time it paints, a header asks the selection model whether the whole column next to each section is
        # selected, and that question walks the rows. With the rows selected that is slow (Select All on 100,000 rows
        # took 11 s per repaint). The header never needs the real selection (clicking it sorts), so it gets one of its
        # own that is always empty and answers at once.
        header.setSelectionModel(QItemSelectionModel(self._model, header))
        self._remembered: list[int] = []
        theme.notifier.changed.connect(self._on_theme_changed)  # a bound method: Qt disconnects it with the widget
        self._model.modelAboutToBeReset.connect(self._remember_selection)
        self._model.modelReset.connect(self._restore_selection)
        self.selectionModel().selectionChanged.connect(lambda *_: self.itemSelectionChanged.emit())

    # -- data ----------------------------------------------------------------

    # -- fitting the columns to the width -----------------------------------------------------------------------------------

    def hidden_columns(self) -> set[int]:
        """The columns left out for want of room (the registration time first, then the path). They are not lost:
        the selected file's panel gives both, and with the path hidden the name's tooltip carries it."""
        return {c for c in AUTO_HIDE if self.horizontalHeader().isSectionHidden(c)}

    def _natural_width(self, column: int) -> int:
        """A column's width as the user (or the default) set it: a hidden section reports 0, so its width is remembered."""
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
        fixed = sum(self._natural_width(c) for c in (NAME, SIZE, ATTEMPT, DEFINITIVE))
        path_min = header.minimumSectionSize()
        registered = self._natural_width(REGISTERED)
        show_registered = fixed + registered + path_min <= room
        show_path = fixed + (registered if show_registered else 0) + path_min <= room
        for column, show in ((REGISTERED, show_registered), (PATH, show_path)):
            if show == header.isSectionHidden(column):
                if not show:
                    self._natural_width(column)  # remember its width before it is hidden
                header.setSectionHidden(column, not show)
        self._model.path_column_hidden = not show_path

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        super().resizeEvent(event)
        self.fit_columns()

    def _on_theme_changed(self, *_args) -> None:
        self.viewport().update()

    def load(self, records: list[RegisteredFile], history=_NO_ATTEMPTS) -> None:
        """Replace the rows, keeping the selection.

        ``history`` is the stored verification history keyed by file id; a file
        without an entry has never been attempted (the default). ``None`` means the
        history could not be loaded, which is shown as such rather than as "never attempted".
        """
        self._model.load(records, history)

    def set_pending(self, record_ids) -> None:
        self._model.set_pending(record_ids)

    def update_history(self, record_id: int, history: FileHistory | None) -> None:
        self._model.update_history(record_id, history)

    def history_of(self, record_id: int) -> FileHistory | None:
        return self._model.history_of(record_id)

    def refresh_ages(self) -> None:
        """Re-read the relative ages of the rows that are on screen (see ``RegisteredFilesModel.refresh_ages``)."""
        height = self.viewport().height()
        first = self.rowAt(0)
        last = self.rowAt(max(0, height - 1))
        count = self._model.rowCount()
        self._model.refresh_ages(max(first, 0), count - 1 if last < 0 else last)

    def facts_for(self, record_id: int):
        """What the list shows in the two verification columns for this file (see ``RegisteredFilesModel.facts_for_id``)."""
        return self._model.facts_for_id(record_id)

    def set_filter(self, text: str, mask: int = 0) -> None:
        self._model.set_filter(text, mask)

    def total_count(self) -> int:
        """Every registered file, including those the search or status filter hides."""
        return self._model.total_count()

    def rowCount(self) -> int:  # noqa: N802 (Qt naming) - the rows shown
        return self._model.rowCount()

    def columnCount(self) -> int:  # noqa: N802 (Qt naming)
        return self._model.columnCount()

    # -- selection -----------------------------------------------------------

    def _selected_rows(self) -> list[int]:
        model = self.selectionModel()
        if model is None:
            return []
        rows: set[int] = set()
        for selected in model.selection():
            rows.update(range(selected.top(), selected.bottom() + 1))
        return sorted(rows)

    def selected_records(self) -> list[RegisteredFile]:
        """Every selected registration that is shown, in the order shown."""
        count = self._model.rowCount()
        return [self._model.record_at(row) for row in self._selected_rows() if row < count]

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
        rows = self._model.rows_for_ids([record_id])
        if rows:
            self.selectRow(rows[0])

    def select_ids(self, record_ids) -> None:
        """Select exactly these rows (those that are shown), leaving anything else unselected.

        Neighbouring rows are selected as one range. Qt merges ranges in time that grows with the square of
        their number (16,000 separate rows take about 1.5 s), so a selection made of more than
        MAX_SELECTION_RANGES separate runs of rows is not restored: that only happens when a hand-made selection
        of tens of thousands of scattered rows meets a reload, sort or filter.
        """
        model = self.selectionModel()
        if model is None:
            return
        self.clearSelection()
        rows = self._model.rows_for_ids(record_ids)
        if not rows:
            return
        ranges: list[tuple[int, int]] = []
        start = previous = rows[0]
        for row in rows[1:]:
            if row == previous + 1:
                previous = row
                continue
            ranges.append((start, previous))
            start = previous = row
        ranges.append((start, previous))
        if len(ranges) > MAX_SELECTION_RANGES:
            return
        selection = QItemSelection()
        last_column = self._model.columnCount() - 1
        for top, bottom in ranges:
            selection.select(self._model.index(top, 0), self._model.index(bottom, last_column))
        model.select(selection, QItemSelectionModel.SelectionFlag.Select | QItemSelectionModel.SelectionFlag.Rows)

    def _remember_selection(self) -> None:
        self._remembered = self.selected_ids()

    def _restore_selection(self) -> None:
        wanted, self._remembered = self._remembered, []
        model = self.selectionModel()
        if model is not None:
            model.blockSignals(True)
            try:
                self.select_ids(wanted)
            finally:
                model.blockSignals(False)
        self.itemSelectionChanged.emit()

    # -- widths ----------------------------------------------------------------

    def column_widths(self) -> dict[int, int]:
        """The widths of the resizable columns (the path column takes the remaining space)."""
        header = self.horizontalHeader()
        return {c: header.sectionSize(c) for c in range(self._model.columnCount()) if c != PATH}

    def set_column_widths(self, widths: dict[int, int]) -> None:
        header = self.horizontalHeader()
        for column, width in widths.items():
            if column != PATH and 0 <= column < self._model.columnCount() and width > 0:
                header.resizeSection(column, width)

    # -- helpers ---------------------------------------------------------------

    def _data(self, row: int, column: int, role):
        return self._model.data(self._model.index(row, column), role)

    def cell_text(self, row: int, column: int) -> str:
        value = self._data(row, column, Qt.ItemDataRole.DisplayRole)
        return value if value else ""

    def cell_tooltip(self, row: int, column: int) -> str:
        return self._data(row, column, Qt.ItemDataRole.ToolTipRole) or ""

    def cell_color(self, row: int, column: int) -> str:
        brush = self._data(row, column, Qt.ItemDataRole.ForegroundRole)
        return brush.color().name() if brush is not None else ""

    def cell_status_key(self, row: int, column: int) -> str | None:
        return self._data(row, column, STATUS_KEY_ROLE)

    def row_problem(self, row: int) -> str | None:
        return self._data(row, NAME, ROW_PROBLEM_ROLE)

    def header_text(self, column: int) -> str:
        return self._model.headerData(column, Qt.Orientation.Horizontal, Qt.ItemDataRole.DisplayRole)

    def row_selected(self, row: int) -> bool:
        return self.selectionModel().isRowSelected(row)
