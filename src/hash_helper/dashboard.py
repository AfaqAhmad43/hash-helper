"""The Dashboard: the landing page. A summary of what is RECORDED about the registered files. Read-only; it starts nothing.

Everything on it is derived from two reads the application already makes: ``LoadList`` (the registered files and each file's
stored verification history) and ``ListRuns`` (the newest run). No other query exists, and nothing here writes, hashes,
discovers, registers or creates a baseline.

What the numbers mean (each file is counted in exactly ONE of the first seven, so they always add up to the total):

* The first five are decided by the file's LATEST ATTEMPT. When that attempt produced a definitive result (MATCH, CHANGED,
  MISSING or INACCESSIBLE) the file is counted under that result.
* ``not_finished``: the latest attempt did NOT produce one (cancelled, aborted, could not be completed, or no completion was
  recorded). An older definitive result never stands in for a newer attempt; it is only mentioned.
* ``never_verified``: the file has a baseline and no verification has ever been attempted for it (so nothing was recorded).
* ``no_baseline``: registered without a baseline and never attempted; it cannot be verified yet.
* "Needs attention" lists the files whose recorded definitive result is CHANGED, MISSING or INACCESSIBLE: those counted under
  those results, and also those counted under ``not_finished`` whose OLDER definitive result is one of them (marked as older
  than the latest attempt).
* "Most recent verification result" is the newest ``checked_at`` among the files' latest definitive results: the last time a
  file was actually checked to a definitive outcome, whatever the outcome was.

A recorded MATCH is history: it is never presented as a fresh check, and CHANGED is never called corruption or tampering.
"""

from __future__ import annotations

from dataclasses import dataclass, field

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QFrame,
    QGridLayout,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QScrollArea,
    QStackedWidget,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from . import timefmt
from .history_view import _STATE_STATUS, run_counts_text, run_tail, run_title, state_text
from .storage import (
    OUTCOME_CHANGED,
    OUTCOME_INACCESSIBLE,
    OUTCOME_MATCH,
    OUTCOME_MISSING,
    FileHistory,
    RegisteredFile,
    RunOverview,
)
from .ui import status as ui_status
from .ui import tokens as tk
from .ui.delegates import MUTED, STATUS, STATUS_KEY_ROLE, install_table_style
from .ui.icons import bind_icon
from .ui.widgets import AdaptiveRow, Card, EmptyState, InfoBar, StatusChip

DISCLAIMER = (
    "These figures are the latest RECORDED results, not a check made now. A recorded MATCH is history, not a fresh "
    "verification, and nothing here shows that a file is intact today. Run “Verify All Registered Files” to check your "
    "files now."
)
ATTENTION_LIMIT = 6  # rows shown; the Registered files page has the rest
_PROBLEMS = (OUTCOME_CHANGED, OUTCOME_MISSING, OUTCOME_INACCESSIBLE)
_PROBLEM_ORDER = {OUTCOME_CHANGED: 0, OUTCOME_MISSING: 1, OUTCOME_INACCESSIBLE: 2}
_PROBLEM_WORDS = {OUTCOME_CHANGED: "Changed", OUTCOME_MISSING: "Missing", OUTCOME_INACCESSIBLE: "Inaccessible"}


# -- the numbers (pure: no Qt, no database) -----------------------------------------------------------------------------------------


@dataclass(frozen=True)
class AttentionItem:
    file_id: int
    file_name: str
    path: str
    outcome: str  # CHANGED, MISSING or INACCESSIBLE: the recorded definitive result
    checked_at: str
    older_than_latest_attempt: bool  # a newer attempt exists and it did not produce a definitive result
    latest_attempt: str  # the newest attempt's state (an outcome, or cancelled / aborted / no completion recorded)


@dataclass
class DashboardStats:
    total: int = 0
    changed: int = 0
    missing: int = 0
    inaccessible: int = 0
    matched: int = 0
    not_finished: int = 0
    never_verified: int = 0
    no_baseline: int = 0
    not_finished_with_older_problem: int = 0  # of not_finished: their older definitive result is CHANGED / MISSING / INACCESSIBLE
    not_finished_with_older_match: int = 0  # of not_finished: their older definitive result is a MATCH
    attention: list[AttentionItem] = field(default_factory=list)
    last_result_at: str | None = None  # the newest definitive result's check time, of any outcome
    last_result_outcome: str | None = None

    @property
    def counted(self) -> int:
        """Every file is in exactly one of these, so this equals ``total``."""
        return (self.changed + self.missing + self.inaccessible + self.matched + self.not_finished
                + self.never_verified + self.no_baseline)


def compute_stats(records: list[RegisteredFile], history: dict[int, FileHistory]) -> DashboardStats:
    """The statistics, from the registered files and their stored histories (see the module docstring for what each means)."""
    stats = DashboardStats(total=len(records))
    newest: tuple | None = None
    for record in records:
        h = history.get(record.id)
        if h is None:  # no verification was ever attempted for this file
            if record.baseline_sha256 is None:
                stats.no_baseline += 1
            else:
                stats.never_verified += 1
            continue
        d = h.definitive
        if d is not None:
            when = timefmt.try_parse(d.checked_at)
            if when is not None and (newest is None or when > newest[0]):
                newest = (when, d.checked_at, d.outcome)
        if d is not None and h.definitive_is_latest_attempt:
            if d.outcome == OUTCOME_CHANGED:
                stats.changed += 1
            elif d.outcome == OUTCOME_MISSING:
                stats.missing += 1
            elif d.outcome == OUTCOME_INACCESSIBLE:
                stats.inaccessible += 1
            else:
                stats.matched += 1
        else:  # the newest attempt produced no definitive result: it is not hidden behind an older one
            stats.not_finished += 1
            if d is not None and d.outcome in _PROBLEMS:
                stats.not_finished_with_older_problem += 1
            elif d is not None and d.outcome == OUTCOME_MATCH:
                stats.not_finished_with_older_match += 1
        if d is not None and d.outcome in _PROBLEMS:
            stats.attention.append(AttentionItem(
                record.id, record.file_name, record.path, d.outcome, d.checked_at,
                not h.definitive_is_latest_attempt, h.attempt_state,
            ))
    stats.attention.sort(key=lambda item: (_PROBLEM_ORDER[item.outcome], -(_epoch(item.checked_at))))
    if newest is not None:
        stats.last_result_at, stats.last_result_outcome = newest[1], newest[2]
    return stats


def _epoch(iso: str) -> float:
    when = timefmt.try_parse(iso)
    return when.timestamp() if when is not None else 0.0


# -- the widgets ----------------------------------------------------------------------------------------------------------------------


class _Tile(Card):
    """One number with its status chip and a short definition."""

    def __init__(self, key: str | None, label: str, caption: str, tip: str) -> None:
        super().__init__(padding=(12, 8, 12, 8), shadow=False)
        self.setMinimumWidth(170)
        self.setToolTip(tip)
        self.body.setSpacing(4)
        self.chip: StatusChip | None = None
        top = QHBoxLayout()
        top.setContentsMargins(0, 0, 0, 0)
        if key is None:
            title = QLabel(label)
            title.setProperty("role", "card-title")
            top.addWidget(title)
        else:
            self.chip = StatusChip()
            self.chip.set_status(key, label)
            top.addWidget(self.chip)
        top.addStretch(1)
        self.number = QLabel("—")
        self.number.setProperty("role", "stat")
        self.number.setAccessibleName(label)
        top.addWidget(self.number)
        self.caption = QLabel(caption)
        self.caption.setProperty("role", "hint")
        self.caption.setWordWrap(True)
        self.body.addLayout(top)
        self.body.addWidget(self.caption)
        self.label = label

    def set_value(self, value: int | None) -> None:
        self.number.setText("—" if value is None else f"{value:,}")


class DashboardView(QWidget):
    """The landing page. It shows what is recorded; every action it offers is an existing one, wired by the window."""

    showFiles = Signal(object)  # tuple of file ids to look at in the Registered files page
    showHistory = Signal()
    discoverRequested = Signal()

    # what the page is showing: "loading", "unavailable", "failed", "empty" (no registered files) or "content"
    LOADING, UNAVAILABLE, FAILED, EMPTY, CONTENT = "loading", "unavailable", "failed", "empty", "content"

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._kind = self.LOADING
        self._stats: DashboardStats | None = None
        self._records: list[RegisteredFile] = []
        self._history_problem: str | None = None
        self._latest_run: RunOverview | None = None
        self._run_known = False  # has the newest run been read yet?
        self._run_problem: str | None = None
        self._active_run_id: int | None = None
        self._attention_ids: list[int] = []

        self._disclaimer = InfoBar(DISCLAIMER, "neutral")  # outside the scroll area: always visible with the statistics
        self._disclaimer.setAccessibleName("Historical data notice")
        self._problem = InfoBar("", "warning")
        self._problem.setVisible(False)

        # one tile per bucket: every file is in exactly one of them
        self.tiles = {
            "total": _Tile(None, "Registered files", "Every file Hash-Helper has registered.", "All registered files."),
            "changed": _Tile(tk.CHANGED, "Changed", "Latest recorded result: contents differed from the baseline.",
                             "The file's latest attempt recorded CHANGED. It says the contents differed from the baseline at "
                             "that moment, nothing about why."),
            "missing": _Tile(tk.MISSING, "Missing", "Latest recorded result: the file was not found.",
                             "The file's latest attempt recorded MISSING at the registered path."),
            "inaccessible": _Tile(tk.INACCESSIBLE, "Inaccessible", "Latest recorded result: it could not be read.",
                                  "The file's latest attempt recorded INACCESSIBLE: it exists but could not be read."),
            "matched": _Tile(tk.MATCHED, "Matched (recorded)", "Matched the baseline when last checked. History, not a fresh check.",
                             "The file's latest attempt recorded MATCH. That was true at that moment; verify again to check "
                             "the file now."),
            "not_finished": _Tile(tk.UNFINISHED, "Attempt not finished", "The latest attempt was cancelled, aborted or incomplete.",
                                  "A newer attempt did not produce a definitive result. An older result is not shown in its place."),
            "never_verified": _Tile(tk.NEVER, "Never verified", "Has a baseline; no verification was ever attempted.",
                                    "Registered with a baseline, and no verification attempt is recorded for it."),
            "no_baseline": _Tile(tk.NO_BASELINE, "No baseline", "Registered without a baseline; it cannot be verified yet.",
                                 "Registered without a baseline, so there is nothing to verify against."),
        }
        self._tiles_box = QWidget()
        self._tiles_grid = QGridLayout(self._tiles_box)
        self._tiles_grid.setContentsMargins(0, 0, 0, 0)
        self._tiles_grid.setSpacing(10)
        self._tile_columns = 0
        self._arrange_tiles(900)
        self._not_finished_note = QLabel()
        self._not_finished_note.setProperty("role", "hint")
        self._not_finished_note.setWordWrap(True)

        # Needs attention: compact, not a second file table
        self._attention_title = QLabel("Needs attention")
        self._attention_title.setProperty("role", "card-title")
        self._attention_count = QLabel()
        self._attention_count.setProperty("role", "hint")
        self._attention_table = QTableWidget(0, 3)
        self._attention_table.setHorizontalHeaderLabels(("Recorded result", "File", "Recorded"))
        self._attention_table.verticalHeader().setVisible(False)
        self._attention_table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)
        self._attention_table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
        self._attention_table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
        self._attention_table.setWordWrap(False)
        self._attention_table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        install_table_style(self._attention_table, {0: STATUS, 2: MUTED})
        header = self._attention_table.horizontalHeader()
        header.setSectionResizeMode(0, QHeaderView.ResizeMode.ResizeToContents)
        header.setSectionResizeMode(1, QHeaderView.ResizeMode.Stretch)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.ResizeToContents)
        self._attention_table.cellActivated.connect(self._open_attention_row)
        self._attention_table.cellDoubleClicked.connect(self._open_attention_row)
        self._attention_empty = QLabel()
        self._attention_empty.setWordWrap(True)
        self._attention_empty.setProperty("role", "secondary")
        self._attention_more = QLabel()
        self._attention_more.setProperty("role", "hint")
        self._attention_more.setWordWrap(True)
        self.open_files_button = QPushButton("View in Registered files")
        self.open_files_button.setToolTip("Opens the Registered files page with these files selected. It changes nothing.")
        self.open_files_button.clicked.connect(self._open_all_attention)
        bind_icon(self.open_files_button, "files", "text", 16)
        attention = Card()
        attention_head = QHBoxLayout()
        attention_head.addWidget(self._attention_title)
        attention_head.addWidget(self._attention_count)
        attention_head.addStretch(1)
        attention_head.addWidget(self.open_files_button)
        attention.body.addLayout(attention_head)
        attention.body.addWidget(self._attention_empty)
        attention.body.addWidget(self._attention_table)
        attention.body.addWidget(self._attention_more)

        # the latest verification run
        self._run_title = QLabel("Latest verification run")
        self._run_title.setProperty("role", "card-title")
        self._run_heading = QLabel()
        self._run_heading.setProperty("role", "h2")
        self._run_chip = StatusChip()
        self._run_started = QLabel()
        self._run_counts = QLabel()
        self._run_counts.setWordWrap(True)
        self._run_tail = QLabel()
        self._run_tail.setWordWrap(True)
        self._run_tail.setProperty("role", "secondary")
        self._last_result = QLabel()
        self._last_result.setWordWrap(True)
        self._last_result.setProperty("role", "secondary")
        self._run_empty = QLabel()
        self._run_empty.setWordWrap(True)
        self._run_empty.setProperty("role", "secondary")
        self.open_history_button = QPushButton("Open Verification history")
        self.open_history_button.setToolTip("Shows every recorded run. Read-only.")
        self.open_history_button.clicked.connect(self.showHistory.emit)
        bind_icon(self.open_history_button, "rotate-ccw-clock", "text", 16)
        run_row = QHBoxLayout()
        run_row.setSpacing(8)
        run_row.addWidget(self._run_heading)
        run_row.addWidget(self._run_chip)
        run_row.addStretch(1)
        self._run_box = QWidget()
        run_box = QVBoxLayout(self._run_box)
        run_box.setContentsMargins(0, 0, 0, 0)
        run_box.setSpacing(4)
        run_box.addLayout(run_row)
        run_box.addWidget(self._run_started)
        run_box.addWidget(self._run_counts)
        run_box.addWidget(self._run_tail)
        latest = Card()
        latest.body.addWidget(self._run_title)
        latest.body.addWidget(self._run_empty)
        latest.body.addWidget(self._run_box)
        latest.body.addWidget(self._last_result)
        latest.body.addStretch(1)
        latest.body.addWidget(self.open_history_button, 0, Qt.AlignmentFlag.AlignLeft)
        self._lower = AdaptiveRow(attention, latest, threshold=1000, side_width=380)

        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 12)
        content_layout.setSpacing(12)
        content_layout.addWidget(self._problem)
        content_layout.addWidget(self._tiles_box)
        content_layout.addWidget(self._not_finished_note)
        content_layout.addWidget(self._lower)
        content_layout.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.viewport().setAutoFillBackground(False)
        scroll.setWidget(content)
        self._scroll = scroll
        content.setAutoFillBackground(False)

        self._state = EmptyState(icon="refresh-cw")
        self._state.actionClicked.connect(self.discoverRequested.emit)
        self._state_card = Card()
        self._state_card.body.addWidget(self._state, 1)
        self._pages = QStackedWidget()
        self._pages.addWidget(self._state_card)
        self._pages.addWidget(scroll)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        layout.addWidget(self._disclaimer)
        layout.addWidget(self._pages, 1)
        self.set_loading()

    def _arrange_tiles(self, width: int) -> None:
        """Four tiles to a row when wide, down to two when narrow; every tile shares the width."""
        columns = max(2, min(4, width // 190))
        if columns == self._tile_columns:
            return
        self._tile_columns = columns
        tiles = list(self.tiles.values())
        for tile in tiles:
            self._tiles_grid.removeWidget(tile)
        for index, tile in enumerate(tiles):
            self._tiles_grid.addWidget(tile, index // columns, index % columns)
        for column in range(4):
            self._tiles_grid.setColumnStretch(column, 1 if column < columns else 0)

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        super().resizeEvent(event)
        self._arrange_tiles(self.width() - 24)

    # -- what is shown ----------------------------------------------------------------------------------------------------------

    def kind(self) -> str:
        return self._kind

    def stats(self) -> DashboardStats | None:
        return self._stats

    def _show_state(self, kind: str, icon: str, title: str, text: str, action: str | None = None) -> None:
        self._kind = kind
        self._stats = None
        self._state.set_icon(icon)
        self._state.set_title(title)
        self._state.setText(text)
        self._state.set_action(action, "folder-plus" if action else None)
        self._pages.setCurrentIndex(0)
        self._disclaimer.setVisible(False)  # there are no statistics to qualify

    def set_loading(self) -> None:
        self._show_state(self.LOADING, "refresh-cw", "Loading the Dashboard…", "Reading the local database.")

    def set_unavailable(self) -> None:
        self._show_state(self.UNAVAILABLE, "triangle-exclamation-point", "Storage is unavailable",
                         "Local storage could not be opened, so there is nothing to summarize.")

    def set_failed(self, message: str) -> None:
        self._show_state(self.FAILED, "circle-x", "The Dashboard could not be loaded",
                         f"The registered files could not be read: {message} No figures are shown, and none are assumed.")

    def set_library(self, records: list[RegisteredFile], history: dict[int, FileHistory] | None,
                    history_problem: str | None = None) -> None:
        """The registered files and, if it could be read, their stored history (``None``: it could not)."""
        self._records = records
        self._history_problem = history_problem
        if not records:
            self._show_state(self.EMPTY, "folder-plus", "No files are registered yet",
                             "Register a file or a folder to see its recorded status here. Nothing is registered until you "
                             "authorize it.", "Discover Folder…")
            return
        self._kind = self.CONTENT
        self._pages.setCurrentIndex(1)
        self._disclaimer.setVisible(True)
        if history is None:  # the history could not be read: the total is known, the rest is not (never shown as zero)
            self._stats = None
            self._problem.setText(
                "The stored verification history could not be loaded"
                + (f": {history_problem}" if history_problem else ".")
                + " The figures that depend on it are shown as unavailable, not as zero."
            )
            self._problem.setVisible(True)
        else:
            self._stats = compute_stats(records, history)
            self._problem.setVisible(False)
        self._render()

    def set_latest_run(self, run: RunOverview | None, problem: str | None = None) -> None:
        """The newest run (``None``: there is none), or why it could not be read."""
        self._latest_run, self._run_problem, self._run_known = run, problem, True
        self._render_run()

    def set_active_run(self, run_id: int | None) -> None:
        if run_id != self._active_run_id:
            self._active_run_id = run_id
            self._render_run()

    # -- rendering ----------------------------------------------------------------------------------------------------------------

    def _render(self) -> None:
        stats = self._stats
        self.tiles["total"].set_value(len(self._records))
        for key in ("changed", "missing", "inaccessible", "matched", "not_finished", "never_verified", "no_baseline"):
            self.tiles[key].set_value(None if stats is None else getattr(stats, key))
        for key, tile in self.tiles.items():
            tile.number.setToolTip("" if stats is not None or key == "total" else "Unavailable: the history could not be read.")
        if stats is not None and stats.not_finished:
            parts = []
            if stats.not_finished_with_older_problem:
                parts.append(f"{stats.not_finished_with_older_problem} have an older recorded Changed, Missing or Inaccessible result")
            if stats.not_finished_with_older_match:
                parts.append(f"{stats.not_finished_with_older_match} an older recorded Match")
            self._not_finished_note.setText(
                f"{stats.not_finished} file{'s' if stats.not_finished != 1 else ''} had a newer attempt that did not finish"
                + (": " + ", ".join(parts) + ". The older results are history; the newer attempt is what was last recorded." if parts else ".")
            )
            self._not_finished_note.setVisible(True)
        else:
            self._not_finished_note.setVisible(False)
        self._render_attention()
        self._render_run()

    def _render_attention(self) -> None:
        stats = self._stats
        table = self._attention_table
        table.setRowCount(0)
        self._attention_ids = []
        self._attention_more.setVisible(False)
        if stats is None:
            self._attention_count.setText("")
            self._attention_empty.setText("It could not be worked out, because the stored verification history could not be read.")
            self._attention_empty.setVisible(True)
            table.setVisible(False)
            self.open_files_button.setEnabled(False)
            return
        items = stats.attention
        self._attention_count.setText(f"{len(items):,} file{'s' if len(items) != 1 else ''}" if items else "")
        if not items:
            self._attention_empty.setText(
                "No file has a recorded Changed, Missing or Inaccessible result. That is a statement about the records, not "
                "about the files now."
            )
            self._attention_empty.setVisible(True)
            table.setVisible(False)
            self.open_files_button.setEnabled(False)
            return
        self._attention_empty.setVisible(False)
        table.setVisible(True)
        shown = items[:ATTENTION_LIMIT]
        table.setRowCount(len(shown))
        for row, item in enumerate(shown):
            self._attention_ids.append(item.file_id)
            word = _PROBLEM_WORDS[item.outcome]
            result = f"{word}, older than the latest attempt" if item.older_than_latest_attempt else word
            cells = (
                (result, ui_status.key_for_outcome(item.outcome), self._result_tip(item)),
                (item.file_name, None, f"{item.path}\nThe registered path. The result is a record from the past, not the file's current state."),
                (timefmt.age_text(item.checked_at), None, timefmt.exact_tooltip(item.checked_at)),
            )
            for column, (text, key, tip) in enumerate(cells):
                cell = QTableWidgetItem(text)
                if key:
                    cell.setData(STATUS_KEY_ROLE, key)
                cell.setToolTip(tip)
                table.setItem(row, column, cell)
        table.setFixedHeight(tk.ROW_HEIGHT * len(shown) + table.horizontalHeader().height() + 2)
        if len(items) > len(shown):
            self._attention_more.setText(f"{len(items) - len(shown):,} more are in the Registered files page.")
            self._attention_more.setVisible(True)
        self.open_files_button.setEnabled(True)

    @staticmethod
    def _result_tip(item: AttentionItem) -> str:
        tip = "A recorded result: what was found when it was last checked. It is not the file's current state."
        if item.older_than_latest_attempt:
            tip += f" A newer attempt ({item.latest_attempt.lower()}) did not produce a result, so this one is older."
        return tip

    def _render_run(self) -> None:
        run = self._latest_run
        stats = self._stats
        for widget in (self._run_box, self._run_empty, self._last_result):
            widget.setVisible(False)
        if not self._run_known:
            self._run_empty.setText("Reading the latest run…")
            self._run_empty.setVisible(True)
        elif self._run_problem is not None:
            self._run_empty.setText(f"The latest run could not be read: {self._run_problem}")
            self._run_empty.setVisible(True)
        elif run is None:
            self._run_empty.setText("No verification has been recorded yet. Use “Verify All Registered Files” to start one.")
            self._run_empty.setVisible(True)
        else:
            state = state_text(run, self._active_run_id)
            self._run_heading.setText(run_title(run))
            self._run_chip.set_status(_STATE_STATUS.get(state), state)
            self._run_started.setText(f"Started {timefmt.age_text(run.started_at)}")
            self._run_started.setToolTip(timefmt.exact_tooltip(run.started_at))
            self._run_counts.setText(run_counts_text(run))
            self._run_tail.setText(run_tail(run, self._active_run_id))
            self._run_box.setVisible(True)
        if stats is not None and stats.last_result_at is not None:
            self._last_result.setText(
                f"Most recent verification result: {timefmt.age_text(stats.last_result_at)} "
                f"(a file was last checked to a recorded {stats.last_result_outcome}). Any of MATCH, CHANGED, MISSING or "
                "INACCESSIBLE counts as a completed check."
            )
            self._last_result.setToolTip(timefmt.exact_tooltip(stats.last_result_at))
            self._last_result.setVisible(True)
        elif stats is not None:
            self._last_result.setText("No file has a recorded verification result yet.")
            self._last_result.setToolTip("")
            self._last_result.setVisible(True)

    # -- navigation ---------------------------------------------------------------------------------------------------------------

    def _open_attention_row(self, row: int, _column: int = 0) -> None:
        if 0 <= row < len(self._attention_ids):
            self.showFiles.emit((self._attention_ids[row],))

    def _open_all_attention(self) -> None:
        if self._stats is not None and self._stats.attention:
            self.showFiles.emit(tuple(item.file_id for item in self._stats.attention))
