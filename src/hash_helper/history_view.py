"""Verification History tab: a strictly READ-ONLY view of the persisted verification runs.

* The view only submits READ commands to the database thread (``ListRuns``, ``RunDetail`` and ``Overview``, which
  call ``list_verification_runs``, ``verification_run_detail`` and ``verification_overview``) and renders the replies
  when they arrive; it never waits. It never writes, repairs, deletes, hashes, or looks at a file.
* It shows what was RECORDED at the time. Nothing is recalculated from current file contents or current
  baselines, and nothing here is the files' current status (that is the Registered files list, and even
  that is only the latest stored result).
* A run with no end record is shown as "No completion recorded": the application cannot tell whether it
  stopped unexpectedly or is still being worked on (for example by another instance), so it never says
  "crashed" or "interrupted". The one exception is a run that THIS window knows it is running right now.
* A target without a saved result is never given an invented outcome.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QBoxLayout,
    QGroupBox,
    QHBoxLayout,
    QHeaderView,
    QFrame,
    QLabel,
    QPushButton,
    QScrollArea,
    QTableWidget,
    QTableWidgetItem,
    QVBoxLayout,
    QWidget,
)

from . import timefmt
from .dbcommands import ErrorKind, ListRuns, Overview, Reply, RunDetail
from .dbthread import as_database
from .file_list import HISTORICAL_TOOLTIP
from .ui import status as ui_status
from .ui import tokens as tk
from .ui.delegates import MONO, MUTED, PROSE, ROW_PROBLEM_ROLE, STATUS, STATUS_KEY_ROLE, install_table_style
from .ui.icons import bind_icon
from .ui.widgets import Card, EmptyState, FlowLayout, InfoBar, StatusChip
from .storage import (
    ATTEMPT_ABORTED,
    ATTEMPT_CANCELLED,
    ATTEMPT_NO_COMPLETION,
    END_ABORTED,
    END_CANCELLED,
    END_COMPLETED,
    OUTCOME_CHANGED,
    OUTCOME_INACCESSIBLE,
    OUTCOME_INCOMPLETE,
    OUTCOME_MATCH,
    OUTCOME_MISSING,
    REASON_RESULT_NOT_SAVED,
    REASON_RESULT_UNCONFIRMED,
    SCOPE_MULTI_FILE,
    SCOPE_SINGLE_FILE,
    FileHistory,
    RunDetailRow,
    RunOverview,
)

PAGE_SIZE = 200

BANNER = "What was recorded at the time, not the Registered files status. Viewing it changes nothing."
NO_HISTORY = "No verification has been recorded yet."
NO_STORAGE = "Verification history is unavailable because local storage could not be opened."

STATE_NO_COMPLETION = "No completion recorded"
STATE_IN_PROGRESS = "In progress (this window)"
NO_COMPLETION_TIP = (
    "A verification was started and no completion was recorded. The application cannot tell whether it stopped "
    "unexpectedly or whether another instance of Hash-Helper is still working on it."
)

RUN_HEADERS = ("Started", "Scope", "State", "Files", "Saved results", "Breakdown", "Without result", "Ended")
_RUN_COLUMNS_IN_SUMMARY = (1, 5, 6, 7)  # Scope, Breakdown, Without result, Ended: kept in the table, shown in the summary card
DETAIL_HEADERS = (
    "File name",
    "Registered path",
    "Recorded outcome",
    "Checked",
    "Baseline checked",
    "Recorded current hash",
    "Standing",
    "Detail",
)

# How a run's state is drawn. Completed is the neutral outlined dot: a completed run is a record, not a clean bill of health.
_STATE_STATUS = {
    "Completed": tk.MATCHED,
    "Cancelled": tk.UNFINISHED,
    "Aborted": tk.WARNING,
    STATE_NO_COMPLETION: tk.NEVER,
    STATE_IN_PROGRESS: tk.UNFINISHED,
}
_BREAKDOWN_ORDER = (
    (OUTCOME_MATCH, "MATCH"),
    (OUTCOME_CHANGED, "CHANGED"),
    (OUTCOME_MISSING, "MISSING"),
    (OUTCOME_INACCESSIBLE, "INACCESSIBLE"),
    (OUTCOME_INCOMPLETE, "could not be completed"),
)
_ORIGIN_WORDS = {"initial_registration": "at registration", "explicit_later_creation": "created later"}


# -- pure formatting (no Qt, no database) ---------------------------------------------------------------------------------


def scope_text(scope: str) -> str:
    return {SCOPE_SINGLE_FILE: "Single file", SCOPE_MULTI_FILE: "Multiple files"}.get(scope, scope)


def state_text(run: RunOverview, active_run_id: int | None = None) -> str:
    if run.state == END_COMPLETED:
        return "Completed"
    if run.state == END_CANCELLED:
        return "Cancelled"
    if run.state == END_ABORTED:
        return "Aborted"
    return STATE_IN_PROGRESS if run.run_id == active_run_id else STATE_NO_COMPLETION


def reason_text(reason: str | None) -> str:
    """The recorded end reason in words (unknown reasons are shown as recorded, never hidden)."""
    if not reason:
        return ""
    return {
        REASON_RESULT_NOT_SAVED: "a result could not be saved",
        REASON_RESULT_UNCONFIRMED: "a result could not be saved, and the database could not be read back to check",
        "no_remaining_targets": "no target was left to process",
    }.get(reason, reason)


def breakdown_text(counts: dict) -> str:
    """Only the outcomes that occur, e.g. ``2 MATCH, 1 CHANGED``; an em dash when no result was saved."""
    parts = [f"{counts[key]} {label}" for key, label in _BREAKDOWN_ORDER if counts.get(key)]
    return ", ".join(parts) if parts else "—"


def run_summary(run: RunOverview, active_run_id: int | None = None) -> str:
    """One honest paragraph about the selected run."""
    if timefmt.try_parse(run.started_at) is None:
        started = "at an unknown time"
    else:
        started = f"{timefmt.exact_local(run.started_at)}, {timefmt.age_text(run.started_at)}"
    head = f"Run #{run.run_id}: {scope_text(run.scope).lower()}, started {started}. "
    files = f"{run.targets} file{'s' if run.targets != 1 else ''} targeted, {run.saved} with a saved result"
    if run.without_result:
        files += f", {run.without_result} without a result"
    files += ". "
    if run.state == END_COMPLETED:
        tail = (
            "Completed: the application finished processing the run and recorded its outcome. A result of "
            "“could not be completed” is a recorded result, not a verification."
        )
    elif run.state == END_CANCELLED:
        tail = "Cancelled: the run was cancelled (or the window was closed). Targets without a result were not processed."
    elif run.state == END_ABORTED:
        why = reason_text(run.end_reason)
        tail = "Aborted: the application stopped the run" + (f" because {why}" if why else "") + ". Targets without a result were not processed."
    elif run.run_id == active_run_id:
        tail = "In progress in this window: results are saved one file at a time as they are known."
    else:
        tail = f"{STATE_NO_COMPLETION}. {NO_COMPLETION_TIP}"
    return head + files + tail


def run_title(run: RunOverview) -> str:
    return f"Run #{run.run_id} · {scope_text(run.scope)}"


def run_counts_text(run: RunOverview) -> str:
    text = f"{run.targets} file{'s' if run.targets != 1 else ''} targeted · {run.saved} with a saved result"
    if run.without_result:
        text += f" · {run.without_result} without a result"
    return text


def run_tail(run: RunOverview, active_run_id: int | None = None) -> str:
    """How the run ended, in words: the recorded state and reason (never an inferred one)."""
    if run.state == END_COMPLETED:
        return (
            "Completed: the application finished processing the run and recorded its outcome. A result of "
            "“could not be completed” is a recorded result, not a verification."
        )
    if run.state == END_CANCELLED:
        return "Cancelled: the run was cancelled (or the window was closed). Targets without a result were not processed."
    if run.state == END_ABORTED:
        why = reason_text(run.end_reason)
        return "Aborted: the application stopped the run" + (f" because {why}" if why else "") + ". Targets without a result were not processed."
    if run.run_id == active_run_id:
        return "In progress in this window: results are saved one file at a time as they are known."
    return f"{STATE_NO_COMPLETION}. {NO_COMPLETION_TIP}"


def name_tooltip(row: RunDetailRow, run: RunOverview, result, baseline: str, outcome: str, standing: str, detail: str) -> str:
    """Everything the narrow table leaves out, labelled as what was recorded in this run (never the file's current state)."""
    lines = [
        f"Recorded in run #{run.run_id}. These are the values recorded at the time, not the file's current state.",
        f"Registered path: {row.path}",
        f"Recorded outcome: {outcome}",
        f"Checked: {timefmt.exact_tooltip(result.checked_at).splitlines()[0]}" if result else "Checked: no result was recorded",
        f"Baseline checked: {baseline}",
        f"Recorded current hash: {result.current_sha256}" if result and result.current_sha256 else "Recorded current hash: —",
        f"Detail: {detail or '—'}",
        f"Standing: {standing}",
    ]
    return "\n".join(lines)


def attempt_label(history: FileHistory) -> str:
    return {
        OUTCOME_INCOMPLETE: "could not be completed",
        ATTEMPT_CANCELLED: "cancelled",
        ATTEMPT_ABORTED: "aborted",
        ATTEMPT_NO_COMPLETION: "no completion recorded",
    }.get(history.attempt_state, history.attempt_state)


def outcome_text(row: RunDetailRow, run: RunOverview, active_run_id: int | None = None) -> str:
    """The RECORDED outcome; for a target with no saved result, an explicit statement of that, never an outcome."""
    if row.result is not None:
        if row.result.outcome == OUTCOME_INCOMPLETE:
            return "Could not be completed (not a definitive result)"
        return row.result.outcome
    if run.state == END_CANCELLED:
        return "No result: not processed (run cancelled)"
    if run.state == END_ABORTED:
        return "No result: not processed (run aborted)"
    if run.run_id == active_run_id:
        return "No result yet (run in progress)"
    return "No result recorded"


def standing_text(row: RunDetailRow, run_id: int, history: FileHistory | None) -> str:
    """Where this recorded result stands against the file's newest attempt and newest definitive result."""
    result = row.result
    definitive = result is not None and result.definitive
    newest_definitive_is_this = (
        definitive and history is not None and history.definitive is not None and history.definitive.id == result.id
    )
    if history is None or history.attempt_run_id <= run_id:  # nothing newer: this run holds the latest attempt
        if result is None:
            return "Latest attempt (no result)"
        if not definitive:
            return "Latest attempt (not a definitive result)"
        if newest_definitive_is_this or history is None:
            return "Latest attempt and latest definitive verification"
        return "Latest attempt; a newer definitive result exists"
    base = f"Superseded by a newer attempt (run #{history.attempt_run_id}: {attempt_label(history)})"
    if definitive:
        return base + (
            "; still the latest definitive verification" if newest_definitive_is_this else "; a newer definitive result exists"
        )
    return base


def short_hash(digest: str | None) -> str:
    return f"{digest[:12]}…" if digest else "—"


# -- tables ------------------------------------------------------------------------------------------------------------------


def _read_only_table(headers: tuple[str, ...], columns: dict[int, str] | None = None, table_class=None) -> QTableWidget:
    table = QTableWidget(0, len(headers)) if table_class is None else table_class(headers)
    table.setHorizontalHeaderLabels(headers)
    table.verticalHeader().setVisible(False)
    table.setEditTriggers(QAbstractItemView.EditTrigger.NoEditTriggers)  # nothing here can be edited
    table.setSelectionBehavior(QAbstractItemView.SelectionBehavior.SelectRows)
    table.setSelectionMode(QAbstractItemView.SelectionMode.SingleSelection)
    install_table_style(table, columns or {})
    table.setWordWrap(False)
    table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
    table.horizontalHeader().setSectionResizeMode(QHeaderView.ResizeMode.ResizeToContents)
    return table


def _item(text: str, key: str | None = None, tip: str | None = None, problem: str | None = None) -> QTableWidgetItem:
    """A cell. ``key`` is the status dot drawn in front of the text; ``problem`` marks the row with an edge bar."""
    item = QTableWidgetItem(text)
    if key:
        item.setData(STATUS_KEY_ROLE, key)
    if problem:
        item.setData(ROW_PROBLEM_ROLE, problem)
    if tip:
        item.setToolTip(tip)
    return item


class _DetailTable(QTableWidget):
    """The selected run's targets. It fits its columns to the width: the file name, the recorded outcome and the standing always
    stay; the check time, the detail, the path, the baseline and the recorded hash give way (in that order, last first) when
    there is not enough room. Nothing is lost: the file name's tooltip carries all of it, marked as recorded history."""

    ALWAYS = (0, 2, 6)  # File name, Recorded outcome, Standing
    OPTIONAL = (3, 7, 1, 4, 5)  # most to least important: Checked, Detail, Registered path, Baseline checked, Recorded hash

    def __init__(self, headers: tuple[str, ...]) -> None:
        super().__init__(0, len(headers))
        self._defaults: dict[int, int] = {}

    def hidden_columns(self) -> set[int]:
        header = self.horizontalHeader()
        return {c for c in self.OPTIONAL if header.isSectionHidden(c)}

    def set_default_widths(self, widths: dict[int, int]) -> None:
        """The width each bounded column wants (the last column shown is stretched to fill the room, which says nothing
        about how much it needs)."""
        self._defaults = dict(widths)

    def _natural_width(self, column: int) -> int:
        if column in self._defaults:
            return self._defaults[column]
        return max(self.sizeHintForColumn(column), self.horizontalHeader().sectionSizeHint(column))

    def fit_columns(self) -> None:
        header = self.horizontalHeader()
        room = self.viewport().width()
        if room <= 0:
            return
        used = sum(self._natural_width(c) for c in self.ALWAYS)
        fits = True
        for column in self.OPTIONAL:  # in order of importance; once one does not fit, the rest are left out too
            width = self._natural_width(column)
            fits = fits and used + width <= room
            if fits:
                used += width
            if fits == header.isSectionHidden(column):
                header.setSectionHidden(column, not fits)

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        super().resizeEvent(event)
        self.fit_columns()


class _MasterDetail(QWidget):
    """The runs list on the left and the selected run on the right; one above the other when the page is narrow."""

    def __init__(self, master: QWidget, detail: QWidget, *, threshold: int = 1000, master_width: int = 500) -> None:
        super().__init__()
        self._threshold, self._master, self._detail, self._master_width = threshold, master, detail, master_width
        self._compact: bool | None = None
        self._layout = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(16)
        self._layout.addWidget(master)
        self._layout.addWidget(detail, 1)
        self._arrange(False)

    def is_compact(self) -> bool:
        return bool(self._compact)

    def _arrange(self, compact: bool) -> None:
        if compact is self._compact:
            return
        self._compact = compact
        if compact:  # the list above, a few rows tall; the selected run below, taking the rest
            self._layout.setDirection(QBoxLayout.Direction.TopToBottom)
            self._master.setMinimumWidth(0)
            self._master.setMaximumWidth(16777215)
            self._master.setMinimumHeight(120)
            self._master.setMaximumHeight(210)
            self._layout.setStretchFactor(self._master, 1)  # a third of the height for the list, the rest for the run
            self._layout.setStretchFactor(self._detail, 2)
        else:
            self._layout.setDirection(QBoxLayout.Direction.LeftToRight)
            self._master.setMinimumHeight(0)
            self._master.setMaximumHeight(16777215)
            self._master.setFixedWidth(self._master_width)
            self._layout.setStretchFactor(self._master, 0)
            self._layout.setStretchFactor(self._detail, 1)

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        super().resizeEvent(event)
        self._arrange(self.width() < self._threshold)


class VerificationHistoryView(QGroupBox):
    """The page: the runs list (newest first) and, beside or below it, the selected run and its targets. Read-only."""

    run_selected = Signal(object)  # RunOverview | None

    def __init__(self, store=None, parent: QWidget | None = None) -> None:
        """``store`` is a ``Database`` (a ``Store`` is accepted for tests and embedding and is served inline)."""
        super().__init__("Verification history", parent)
        self._db = as_database(store)
        self._gone = [False]  # set when the widget is destroyed: a late reply must not touch it
        self.destroyed.connect(lambda *_: self._gone.__setitem__(0, True))
        self._refresh_generation = 0  # the newest refresh wins; an older reply is dropped
        self._older_generation = 0
        self._detail_generation = 0
        self._runs: list[RunOverview] = []
        self._detail_cache: tuple | None = None  # (run, detail rows, histories) of the selected run
        self._active_run_id: int | None = None
        self._more_available = False
        self._wanted_run: int | None = None  # a run to select when the next read arrives (see show_run)

        self._banner = InfoBar(BANNER, "neutral")  # what this view is: history, not a current status
        self._notice = InfoBar("", "warning")  # a problem that does not make the history empty (older runs not loaded)
        self._notice.setVisible(False)
        self._placeholder = EmptyState(icon="rotate-ccw-clock")

        # The toolbar above the runs list: how many runs are shown, and the two read-only actions.
        self._count_label = QLabel()
        self._count_label.setProperty("role", "secondary")
        self._count_label.setAccessibleName("Runs shown")
        self._refresh_button = QPushButton("Refresh History")
        self._refresh_button.setToolTip("Reads the history again. It never changes anything.")
        self._refresh_button.clicked.connect(self.refresh)
        bind_icon(self._refresh_button, "refresh-cw", "text", 16)
        self._older_button = QPushButton("Load Older Runs")
        self._older_button.clicked.connect(self.load_older)
        self._toolbar = QWidget()
        toolbar = QHBoxLayout(self._toolbar)
        toolbar.setContentsMargins(0, 0, 0, 0)
        toolbar.setSpacing(8)
        toolbar.addWidget(self._count_label, 1)
        toolbar.addWidget(self._refresh_button)
        toolbar.addWidget(self._older_button)

        # The runs list: Started, State, Files and Saved. Scope, Breakdown, Without result and Ended are still in the table (so
        # they can be read from it) but hidden: the selected run's summary shows them.
        self._runs_table = _read_only_table(RUN_HEADERS, {2: STATUS, 6: STATUS})
        self._runs_table.setMinimumHeight(80)
        for column in _RUN_COLUMNS_IN_SUMMARY:
            self._runs_table.setColumnHidden(column, True)
        self._runs_table.itemSelectionChanged.connect(self._on_run_selected)
        runs_card = Card(padding=(0, 0, 0, 6))
        runs_card.body.setSpacing(0)
        runs_card.body.addWidget(self._runs_table, 1)

        # The selected run: a summary card (what and when, how many, what was recorded, why it ended) over its targets.
        self._summary_title = QLabel()
        self._summary_title.setProperty("role", "h2")
        self._summary_title.setAccessibleName("Run")
        self._state_chip = StatusChip()
        self._started_value = QLabel()
        self._ended_value = QLabel()
        self._counts_value = QLabel()
        self._breakdown = QWidget()
        self._breakdown_layout = FlowLayout(self._breakdown, spacing=6)
        self._breakdown_layout.setContentsMargins(0, 0, 0, 0)
        self._summary = QLabel()  # how the run ended, in words (the recorded state and reason)
        self._summary.setWordWrap(True)
        self._summary.setProperty("role", "secondary")
        self._note = QLabel()  # "Loading…" / "could not be loaded", never a result
        self._note.setWordWrap(True)
        self._note.setProperty("role", "hint")
        self._note.setVisible(False)
        self._facts = QWidget()  # the facts flow onto as many lines as the width needs, so a short window is not squeezed
        facts = FlowLayout(self._facts, spacing=18)
        facts.setContentsMargins(0, 0, 0, 0)
        for name, value in (("Started", self._started_value), ("Ended", self._ended_value), ("Files", self._counts_value)):
            fact = QWidget()
            fact_row = QHBoxLayout(fact)
            fact_row.setContentsMargins(0, 0, 0, 0)
            fact_row.setSpacing(6)
            caption = QLabel(name)
            caption.setProperty("role", "hint")
            fact_row.addWidget(caption)
            fact_row.addWidget(value)
            facts.addWidget(fact)
        title_row = QHBoxLayout()
        title_row.setSpacing(10)
        title_row.addWidget(self._summary_title)
        title_row.addWidget(self._state_chip)
        title_row.addStretch(1)
        self._summary_box = QWidget()
        summary = QVBoxLayout(self._summary_box)
        summary.setContentsMargins(16, 12, 16, 10)
        summary.setSpacing(8)
        summary.addLayout(title_row)
        summary.addWidget(self._facts)
        summary.addWidget(self._breakdown)
        summary.addWidget(self._summary)
        summary.addWidget(self._note)

        self._detail_table = _read_only_table(
            DETAIL_HEADERS, {1: MUTED, 2: STATUS, 4: MONO, 5: MONO, 6: PROSE, 7: PROSE}, table_class=_DetailTable
        )
        # A long name, path or sentence must not push the recorded outcome off screen: these columns keep a bounded width
        # (elided; the full text is in the tooltip) that the user can change; the others fit their contents.
        header = self._detail_table.horizontalHeader()
        char = self._detail_table.fontMetrics().averageCharWidth()
        header.setStretchLastSection(True)  # the last column shown takes up the room that is left
        for column, chars in ((0, 26), (1, 28), (2, 26), (6, 34), (7, 30)):
            header.setSectionResizeMode(column, QHeaderView.ResizeMode.Interactive)
            header.resizeSection(column, char * chars)
        self._detail_table.set_default_widths({column: char * chars for column, chars in ((0, 26), (1, 28), (2, 26), (6, 34), (7, 30))})
        self._detail_table.setMinimumHeight(80)
        self._pick = EmptyState("Select a run to see its files and their recorded results.", icon="rotate-ccw-clock")
        detail_card = Card(padding=(0, 0, 0, 6))
        detail_card.body.setSpacing(0)
        detail_card.body.addWidget(self._summary_box)
        detail_card.body.addWidget(self._detail_table, 1)
        detail_card.body.addWidget(self._pick, 1)

        # The selected run keeps the room it needs (so its summary is never squeezed); a short window scrolls it instead.
        detail_card.setMinimumHeight(380)
        detail_scroll = QScrollArea()
        detail_scroll.setWidgetResizable(True)
        detail_scroll.setFrameShape(QFrame.Shape.NoFrame)
        detail_scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        detail_scroll.viewport().setAutoFillBackground(False)  # the page colour shows between the card and the edge
        detail_scroll.setWidget(detail_card)
        self._master_detail = _MasterDetail(runs_card, detail_scroll)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        layout.addWidget(self._banner)
        layout.addWidget(self._toolbar)
        layout.addWidget(self._notice)
        layout.addWidget(self._placeholder)
        layout.addWidget(self._master_detail, 1)
        self._show_empty(NO_STORAGE if self._db is None else NO_HISTORY, "storage" if self._db is None else "empty")
        self._update_buttons()

    # -- public ---------------------------------------------------------------------------------------------------------

    def set_active_run(self, run_id: int | None) -> None:
        """The run THIS window is running right now (its end record does not exist yet, and that is expected)."""
        if run_id == self._active_run_id:
            return
        self._active_run_id = run_id
        self._render_runs()

    def _usable(self, reply: Reply) -> bool:
        """Is this reply still wanted? (not after the widget is gone, and not once the application is closing)"""
        if self._gone[0]:
            return False
        return reply.ok or reply.error.kind is not ErrorKind.SHUTDOWN

    def show_run(self, run_id: int) -> None:
        """Read the history again and select this run (the Activity page's "Open run"). Nothing is changed.

        A run older than the runs already loaded is not found; the page then says so and Load Older Runs gets it.
        """
        self._wanted_run = run_id
        self.refresh()

    def refresh(self) -> None:
        """Read the history again (the first page, or as many runs as are already shown), keeping the selection."""
        if self._db is None:
            self._show_empty(NO_STORAGE, "storage")
            return
        selected = self._wanted_run if self._wanted_run is not None else self.selected_run_id()
        wanted = max(PAGE_SIZE, len(self._runs))
        self._refresh_generation += 1
        generation = self._refresh_generation
        self._db.submit(ListRuns(wanted), lambda reply: self._on_refreshed(generation, selected, wanted, reply))

    def _on_refreshed(self, generation: int, selected: int | None, wanted: int, reply: Reply) -> None:
        if generation != self._refresh_generation or not self._usable(reply):
            return
        if not reply.ok:  # a failure is never shown as an empty history
            self._show_empty(f"The verification history could not be loaded: {reply.error.message}", "failed")
            return
        self._notice.setVisible(False)
        self._runs = reply.value
        self._more_available = len(self._runs) == wanted  # a full page: there may be older runs
        self._render_runs(select=selected)
        if self._wanted_run is not None and self.selected_run_id() != self._wanted_run:
            self._notice.setText(
                f"Run #{self._wanted_run} is older than the runs loaded. Use Load Older Runs to find it."
            )
            self._notice.setVisible(True)
        self._wanted_run = None

    def load_older(self) -> None:
        if self._db is None or not self._runs:
            return
        self._older_generation += 1
        generation = self._older_generation
        before = len(self._runs)
        self._db.submit(
            ListRuns(PAGE_SIZE, before_id=self._runs[-1].run_id),
            lambda reply: self._on_older(generation, before, reply),
        )

    def _on_older(self, generation: int, before: int, reply: Reply) -> None:
        if generation != self._older_generation or not self._usable(reply):
            return
        if not reply.ok:
            self._notice.setText(f"The older runs could not be loaded: {reply.error.message}")
            self._notice.setVisible(True)
            return
        if len(self._runs) != before:  # the list was refreshed meanwhile: these "older" runs may already be in it
            return
        self._notice.setVisible(False)
        self._runs = self._runs + reply.value
        self._more_available = len(reply.value) == PAGE_SIZE
        self._render_runs(select=self.selected_run_id())

    def selected_run_id(self) -> int | None:
        row = self._selected_row()
        return self._runs[row].run_id if row is not None and row < len(self._runs) else None

    def selected_run(self) -> RunOverview | None:
        row = self._selected_row()
        return self._runs[row] if row is not None and row < len(self._runs) else None

    def cell_text(self, table: QTableWidget, row: int, column: int) -> str:
        item = table.item(row, column)
        return item.text() if item else ""

    def run_text(self, row: int, column: int) -> str:
        return self.cell_text(self._runs_table, row, column)

    def detail_text(self, row: int, column: int) -> str:
        return self.cell_text(self._detail_table, row, column)

    # -- rendering ------------------------------------------------------------------------------------------------------

    def _selected_row(self) -> int | None:
        rows = self._runs_table.selectionModel().selectedRows() if self._runs_table.selectionModel() else []
        return rows[0].row() if rows else None

    def _show_empty(self, message: str, kind: str = "empty") -> None:
        """Nothing to list. ``kind`` says why, and each reason looks different: ``empty`` (nothing recorded yet), ``storage``
        (no database) and ``failed`` (the history could not be read: that is never presented as an empty history)."""
        self._runs = []
        self._more_available = False
        icon, title = {
            "empty": ("rotate-ccw-clock", "Nothing recorded yet"),
            "storage": ("triangle-exclamation-point", "History is unavailable"),
            "failed": ("circle-x", "History could not be loaded"),
        }[kind]
        self._empty_kind = kind
        self._placeholder.set_icon(icon)
        self._placeholder.set_title(title)
        self._placeholder.setText(message)
        self._placeholder.setVisible(True)
        self._master_detail.setVisible(False)
        self._runs_table.setRowCount(0)
        self._detail_table.setRowCount(0)
        self._summary.clear()
        self._update_buttons()

    def _render_runs(self, select: int | None = None) -> None:
        if not self._runs:
            self._show_empty(
                NO_STORAGE if self._db is None else NO_HISTORY, "storage" if self._db is None else "empty"
            )
            return
        self._placeholder.setVisible(False)
        self._master_detail.setVisible(True)
        table = self._runs_table
        table.blockSignals(True)
        table.setRowCount(len(self._runs))
        for row, run in enumerate(self._runs):
            state = state_text(run, self._active_run_id)
            tip = NO_COMPLETION_TIP if state == STATE_NO_COMPLETION else None
            if run.state == END_ABORTED and reason_text(run.end_reason):
                tip = f"Aborted because {reason_text(run.end_reason)}."
            key = _STATE_STATUS.get(state)
            values = (
                (timefmt.age_text(run.started_at), None, timefmt.exact_tooltip(run.started_at)),
                (scope_text(run.scope), None, None),
                (state, key, tip),
                (str(run.targets), None, None),
                (str(run.saved), None, None),
                (breakdown_text(run.counts), None, None),
                (str(run.without_result), tk.WARNING if run.without_result else None, None),
                (timefmt.age_text(run.ended_at) if run.ended_at else "—", None,
                 timefmt.exact_tooltip(run.ended_at) if run.ended_at else None),
            )
            for column, (text, col, tooltip) in enumerate(values):
                table.setItem(row, column, _item(text, col, tooltip))
        table.blockSignals(False)
        if select is not None:
            for row, run in enumerate(self._runs):
                if run.run_id == select:
                    table.selectRow(row)
                    break
        if self._selected_row() is None:
            self._show_no_selection()
        else:
            self._render_detail()
        self._update_buttons()

    def _show_no_selection(self) -> None:
        self._detail_table.setRowCount(0)
        self._detail_cache = None
        self._summary_box.setVisible(False)
        self._detail_table.setVisible(False)
        self._pick.setVisible(True)

    def _on_run_selected(self) -> None:
        self._render_detail()
        self.run_selected.emit(self.selected_run())

    def _render_detail(self) -> None:
        run = self.selected_run()
        table = self._detail_table
        if run is None:
            self._show_no_selection()
            return
        self._pick.setVisible(False)
        self._summary_box.setVisible(True)
        table.setVisible(True)
        self._set_summary(run)
        if self._db is None:
            self._detail_cache = (run, [], {})
            self._fill_detail()
            return
        # Never show the previous run's files under this run: clear them now and say what is happening until they arrive.
        self._detail_table.setRowCount(0)
        self._detail_cache = None
        self._note.setText("Loading the files of this run…")
        self._note.setVisible(True)
        self._detail_generation += 1
        generation = self._detail_generation
        self._db.submit(RunDetail(run.run_id), lambda reply: self._on_detail_rows(generation, run, reply))

    def _detail_failed(self, run: RunOverview, reply: Reply) -> None:
        self._detail_table.setRowCount(0)
        self._detail_cache = None
        self._note.setText(f"The details of run #{run.run_id} could not be loaded: {reply.error.message}")
        self._note.setVisible(True)

    def _on_detail_rows(self, generation: int, run: RunOverview, reply: Reply) -> None:
        if generation != self._detail_generation or not self._usable(reply):
            return
        if not reply.ok:
            self._detail_failed(run, reply)
            return
        rows = reply.value
        self._db.submit(
            Overview(tuple(r.file_id for r in rows)),
            lambda histories: self._on_detail_histories(generation, run, rows, histories),
        )

    def _on_detail_histories(self, generation: int, run: RunOverview, rows, reply: Reply) -> None:
        if generation != self._detail_generation or not self._usable(reply):
            return
        if not reply.ok:
            self._detail_failed(run, reply)
            return
        self._detail_cache = (run, rows, reply.value)  # kept so the ages can be re-read without asking the database again
        self._note.setVisible(False)
        self._set_summary(run)
        self._fill_detail()

    def _set_summary(self, run: RunOverview) -> None:
        """The summary card: what the run was, when, how many files, what was recorded, and how it ended. All of it is what
        was recorded; absent information (no end time, no saved result) is shown as absent, never filled in."""
        self._summary_title.setText(run_title(run))
        state = state_text(run, self._active_run_id)
        self._state_chip.set_status(_STATE_STATUS.get(state), state)
        self._started_value.setText(timefmt.age_text(run.started_at))
        self._started_value.setToolTip(timefmt.exact_tooltip(run.started_at))  # the exact local time, and UTC
        self._ended_value.setText(timefmt.age_text(run.ended_at) if run.ended_at else "—")
        self._ended_value.setToolTip(timefmt.exact_tooltip(run.ended_at) if run.ended_at else "No end was recorded.")
        self._counts_value.setText(run_counts_text(run))
        while self._breakdown_layout.count():  # the chips of what was saved, then of what was not
            item = self._breakdown_layout.takeAt(0)
            if item.widget() is not None:
                item.widget().deleteLater()
        for outcome, label in _BREAKDOWN_ORDER:
            if run.counts.get(outcome):
                chip = StatusChip()
                chip.set_status(ui_status.key_for_outcome(outcome) or tk.UNFINISHED, f"{run.counts[outcome]} {label}")
                chip.setToolTip("Recorded results in this run; not the files' current state.")
                self._breakdown_layout.addWidget(chip)
        if run.without_result:
            chip = StatusChip()
            chip.set_status(tk.WARNING, f"{run.without_result} without a result")
            chip.setToolTip("Targets of this run that have no saved result. No outcome is assumed for them.")
            self._breakdown_layout.addWidget(chip)
        self._breakdown.setVisible(self._breakdown_layout.count() > 0)
        self._summary.setText(run_tail(run, self._active_run_id))
        self._summary.setToolTip(timefmt.exact_tooltip(run.started_at))

    def _fill_detail(self) -> None:
        """Build the detail rows from what was read (the database is not touched here)."""
        if self._detail_cache is None:
            return
        run, rows, histories = self._detail_cache
        table = self._detail_table
        table.setRowCount(len(rows))
        for index, row in enumerate(rows):
            result = row.result
            outcome_key = ui_status.key_for_outcome(result.outcome) if result else tk.UNFINISHED  # no result: not finished
            problem = ui_status.problem_key(result.outcome) if result else None
            detail = (result.detail or "") if result else ""
            if result and result.reason:
                detail = f"{detail} (reason: {result.reason})".strip()
            standing = standing_text(row, run.run_id, histories.get(row.file_id))
            baseline = (
                f"{short_hash(row.baseline_sha256)} ({_ORIGIN_WORDS.get(row.baseline_origin, row.baseline_origin)}, "
                f"{timefmt.age_text(row.baseline_created_at)})"
            )
            baseline_tip = (
                f"Baseline recorded for this run: {row.baseline_sha256} ({row.baseline_size:,} bytes)\n"
                f"Created {timefmt.exact_tooltip(row.baseline_created_at)}"
            )
            outcome = outcome_text(row, run, self._active_run_id)
            cells = (
                _item(row.file_name, problem=problem, tip=name_tooltip(row, run, result, baseline, outcome, standing, detail)),
                _item(row.path, tip=f"{row.path}\nThe file's current registered path; the history stores only which file it was."),
                _item(outcome, outcome_key, HISTORICAL_TOOLTIP if result else None),
                _item(timefmt.age_text(result.checked_at) if result else "—",
                      tip=timefmt.exact_tooltip(result.checked_at) if result else None),
                _item(baseline, tip=baseline_tip),
                _item(short_hash(result.current_sha256) if result else "—",
                      tip=result.current_sha256 if result and result.current_sha256 else None),
                _item(standing, tip=standing),
                _item(detail or "—", tip=detail or None),
            )
            for column, item in enumerate(cells):
                table.setItem(index, column, item)
        table.fit_columns()

    def refresh_ages(self) -> None:
        """Re-read the relative ages from the clock (the history tables are small, and nothing is fetched again)."""
        table = self._runs_table
        for row, run in enumerate(self._runs[: table.rowCount()]):
            for column, iso in ((0, run.started_at), (7, run.ended_at)):
                item = table.item(row, column)
                if item is not None and iso:
                    item.setText(timefmt.age_text(iso))
        run = self.selected_run()
        if run is not None and self._detail_cache is not None:
            self._set_summary(run)
            self._fill_detail()

    def _update_buttons(self) -> None:
        self._refresh_button.setEnabled(self._db is not None)
        self._older_button.setEnabled(self._db is not None and self._more_available)
        shown = len(self._runs)
        if shown:
            self._count_label.setText(f"Showing {shown:,} run{'s' if shown != 1 else ''}")  # exactly what is listed
        else:
            self._count_label.setText("")
