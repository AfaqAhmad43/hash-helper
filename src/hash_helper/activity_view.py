"""The Activity page: a strictly READ-ONLY, chronological (newest first) record of significant operations and how they ended.

* The view only submits the READ command ``ListActivity`` to the database thread and renders the reply when it arrives; it never
  writes, repairs, deletes, hashes, or looks at a file, and it offers no way to change anything.
* An entry is a fixed sentence written when the operation was recorded. Per-file verification results are not repeated here:
  they stay in the Verification history, which a run's entry opens.
* A run that was started and has no end entry is simply shown as started: nothing is invented about how it ended.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QVBoxLayout,
    QWidget,
)

from . import timefmt
from .activity import (
    EV_AUTOMATIC_SKIPPED,
    EV_BACKUP_DELETED,
    EV_CLEANUP_FINISHED,
    EV_BACKUP_CANCELLED,
    EV_BACKUP_CREATED,
    EV_BACKUP_FAILED,
    EV_BACKUP_INVALID,
    EV_BACKUP_VALIDATED,
    EV_BASELINE_CREATED,
    EV_BASELINE_FAILED,
    EV_BATCH_FINISHED,
    EV_FILE_UNREADABLE,
    EV_REGISTRATION_ADDED,
    EV_REGISTRATION_ADDED_NO_BASELINE,
    EV_REGISTRATION_FAILED,
    EV_RUN_ABORTED,
    EV_RUN_CANCELLED,
    EV_RUN_COMPLETED,
    EV_REQUEST_CANCELLED,
    EV_RESTORE_APPLIED,
    EV_RESTORE_NOT_APPLIED,
    EV_RESTORE_REQUESTED,
    EV_RESTORE_UNCERTAIN,
    EV_RUN_STARTED,
    EV_SAFETY_COPY_CREATED,
    OUTCOME_ABORTED,
    OUTCOME_CANCELLED,
    OUTCOME_COMPLETED,
    OUTCOME_FAILED,
    OUTCOME_NOT_CONFIRMED,
    OUTCOME_RECORDED,
    OUTCOME_STARTED,
    PAGE_SIZE,
    ActivityEntry,
)
from .dbcommands import ErrorKind, ListActivity, Reply
from .dbthread import as_database
from .history_view import _item, _read_only_table
from .ui import tokens as tk
from .ui.delegates import STATUS
from .ui.icons import bind_icon
from .ui.widgets import Card, EmptyState, InfoBar, StatusChip, WrapText

BANNER = (
    "Each entry is a sentence fixed when the operation was recorded. Each file's verification results stay in the "
    "Verification history, which a run's entries open."
)
NO_ACTIVITY = "Registrations, baselines and verification runs appear here as they happen."
NO_STORAGE = "Local storage could not be opened, so there is nothing to show."

HEADERS = ("When", "Event", "Description", "File", "Outcome")
EVENT_WORDS = {
    EV_REGISTRATION_ADDED: "Registered",
    EV_REGISTRATION_ADDED_NO_BASELINE: "Registered (no baseline)",
    EV_BASELINE_CREATED: "Baseline created",
    EV_RUN_STARTED: "Run started",
    EV_RUN_COMPLETED: "Run completed",
    EV_RUN_CANCELLED: "Run cancelled",
    EV_RUN_ABORTED: "Run aborted",
    EV_REGISTRATION_FAILED: "Registration problem",
    EV_BASELINE_FAILED: "Baseline problem",
    EV_BATCH_FINISHED: "Batch registration",
    EV_FILE_UNREADABLE: "File unreadable",
    EV_BACKUP_CREATED: "Backup created",
    EV_BACKUP_FAILED: "Backup problem",
    EV_BACKUP_CANCELLED: "Backup cancelled",
    EV_BACKUP_VALIDATED: "Backup validated",
    EV_BACKUP_INVALID: "Backup invalid",
    EV_SAFETY_COPY_CREATED: "Safety copy created",
    EV_AUTOMATIC_SKIPPED: "Automatic backup skipped",
    EV_RESTORE_REQUESTED: "Restore requested",
    EV_RESTORE_APPLIED: "Restore applied",
    EV_RESTORE_NOT_APPLIED: "Restore not applied",
    EV_RESTORE_UNCERTAIN: "Restore uncertain",
    EV_REQUEST_CANCELLED: "Restore request cancelled",
    EV_BACKUP_DELETED: "Backup deleted",
    EV_CLEANUP_FINISHED: "Cleanup finished",
}
OUTCOME_WORDS = {
    OUTCOME_RECORDED: "Recorded",
    OUTCOME_STARTED: "Started",
    OUTCOME_COMPLETED: "Completed",
    OUTCOME_CANCELLED: "Cancelled",
    OUTCOME_ABORTED: "Aborted",
    OUTCOME_FAILED: "Failed",
    OUTCOME_NOT_CONFIRMED: "Not confirmed",
}
# How an outcome is drawn: a recorded or completed operation is the neutral outlined dot (a record, not a clean bill of health).
OUTCOME_STATUS = {
    OUTCOME_RECORDED: tk.MATCHED,
    OUTCOME_STARTED: tk.NEVER,
    OUTCOME_COMPLETED: tk.MATCHED,
    OUTCOME_CANCELLED: tk.UNFINISHED,
    OUTCOME_ABORTED: tk.WARNING,
    OUTCOME_FAILED: tk.WARNING,
    OUTCOME_NOT_CONFIRMED: tk.WARNING,
}


def event_text(event: str) -> str:
    return EVENT_WORDS.get(event, event)  # an event this version does not know is shown as recorded, never hidden


def outcome_text(outcome: str) -> str:
    return OUTCOME_WORDS.get(outcome, outcome)


def file_text(entry: ActivityEntry) -> str:
    if not entry.path:
        return "—"
    return entry.path.replace("\\", "/").rsplit("/", 1)[-1] or entry.path


class ActivityView(QWidget):
    """The page. Read-only; ``openRunRequested`` is emitted with a run id when the user asks to see that run in the history."""

    openRunRequested = Signal(int)

    LOADING, EMPTY, STORAGE, FAILED, CONTENT = "loading", "empty", "storage", "failed", "content"

    def __init__(self, store=None, parent: QWidget | None = None) -> None:
        """``store`` is a ``Database`` (a ``Store`` is accepted for tests and embedding and is served inline)."""
        super().__init__(parent)
        self._db = as_database(store)
        self._gone = [False]  # set when the widget is destroyed: a late reply must not touch it
        self.destroyed.connect(lambda *_: self._gone.__setitem__(0, True))
        self._refresh_generation = 0  # the newest refresh wins; an older reply is dropped
        self._older_generation = 0
        self._entries: list[ActivityEntry] = []
        self._more_available = False
        self._kind = self.LOADING
        self._unrecorded = 0

        self._banner = InfoBar(BANNER, "neutral")
        self._notice = InfoBar("", "warning")  # a problem that does not make the log empty
        self._notice.setVisible(False)
        self._unrecorded_notice = InfoBar("", "warning")
        self._unrecorded_notice.setVisible(False)
        self._placeholder = EmptyState(icon="activity")
        self._placeholder_card = Card()
        self._placeholder_card.body.addWidget(self._placeholder, 1)

        self._count_label = QLabel()
        self._count_label.setProperty("role", "secondary")
        self._count_label.setAccessibleName("Entries shown")
        self._refresh_button = QPushButton("Refresh Activity")
        self._refresh_button.setToolTip("Reads the activity log again. It never changes anything.")
        self._refresh_button.clicked.connect(self.refresh)
        bind_icon(self._refresh_button, "refresh-cw", "text", 16)
        self._older_button = QPushButton("Load Older Entries")
        self._older_button.clicked.connect(self.load_older)
        self._toolbar = QWidget()
        toolbar = QHBoxLayout(self._toolbar)
        toolbar.setContentsMargins(0, 0, 0, 0)
        toolbar.setSpacing(8)
        toolbar.addWidget(self._count_label, 1)
        toolbar.addWidget(self._refresh_button)
        toolbar.addWidget(self._older_button)

        self._table = _read_only_table(HEADERS, {4: STATUS})
        self._table.setMinimumHeight(110)
        header = self._table.horizontalHeader()
        self._file_width = self._table.fontMetrics().averageCharWidth() * 22
        header.setStretchLastSection(False)
        header.setSectionResizeMode(2, QHeaderView.ResizeMode.Stretch)  # the description takes what the others leave
        header.setSectionResizeMode(3, QHeaderView.ResizeMode.Interactive)
        header.resizeSection(3, self._file_width)
        self._table.itemSelectionChanged.connect(self._on_selected)
        table_card = Card(padding=(0, 0, 0, 6))
        table_card.body.setSpacing(0)
        table_card.body.addWidget(self._table, 1)
        self._table_card = table_card

        # The selected entry: the whole message, when, what and which file, and (for a run) the way to its history.
        self._title = QLabel()
        self._title.setProperty("role", "h2")
        self._title.setAccessibleName("Event")
        self._chip = StatusChip()
        self._when = QLabel()
        self._when.setProperty("role", "secondary")
        self._when.setAccessibleName("When")
        self._message = QLabel()
        self._message.setWordWrap(True)
        self._message.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._message.setAccessibleName("Message")
        self._path = WrapText("", min_lines=1)
        self._path.setAccessibleName("Path")
        self._path_caption = QLabel("Path")
        self._path_caption.setProperty("role", "hint")
        self._extra = QLabel()
        self._extra.setWordWrap(True)
        self._extra.setProperty("role", "secondary")
        self._extra.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._extra.setAccessibleName("Detail")
        self._open_run = QPushButton("Open run in Verification History")
        self._open_run.setToolTip("Shows this run, with each file's recorded result, in the Verification history.")
        self._open_run.clicked.connect(self._on_open_run)
        bind_icon(self._open_run, "rotate-ccw-clock", "text", 16)
        self._pick = EmptyState("Select an entry to see it in full.", icon="activity", compact=True)
        title_row = QHBoxLayout()
        title_row.setSpacing(10)
        title_row.addWidget(self._title)
        title_row.addWidget(self._chip)
        title_row.addStretch(1)
        self._detail_box = QWidget()
        detail = QVBoxLayout(self._detail_box)
        detail.setContentsMargins(16, 12, 16, 12)
        detail.setSpacing(6)
        detail.addLayout(title_row)
        detail.addWidget(self._when)
        detail.addWidget(self._message)
        detail.addWidget(self._path_caption)
        detail.addWidget(self._path)
        detail.addWidget(self._extra)
        detail.addWidget(self._open_run, 0, Qt.AlignmentFlag.AlignLeft)
        self._detail_card = Card(padding=(0, 0, 0, 0))
        self._detail_card.body.setSpacing(0)
        self._detail_card.body.addWidget(self._detail_box)
        self._detail_card.body.addWidget(self._pick)

        self._content = QWidget()
        content = QVBoxLayout(self._content)
        content.setContentsMargins(0, 0, 0, 0)
        content.setSpacing(10)
        content.addWidget(self._toolbar)
        content.addWidget(self._table_card, 1)
        content.addWidget(self._detail_card)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        layout.addWidget(self._banner)
        layout.addWidget(self._unrecorded_notice)
        layout.addWidget(self._notice)
        layout.addWidget(self._placeholder_card, 1)
        layout.addWidget(self._content, 1)
        if self._db is None:
            self._show_state(self.STORAGE, NO_STORAGE)
        else:
            self._show_state(self.LOADING, "Reading the activity log…")

    # -- public ---------------------------------------------------------------------------------------------------------

    def kind(self) -> str:
        return self._kind

    def entries(self) -> list[ActivityEntry]:
        return list(self._entries)

    def selected_entry(self) -> ActivityEntry | None:
        rows = self._table.selectionModel().selectedRows() if self._table.selectionModel() else []
        row = rows[0].row() if rows else None
        return self._entries[row] if row is not None and row < len(self._entries) else None

    def cell_text(self, row: int, column: int) -> str:
        item = self._table.item(row, column)
        return item.text() if item else ""

    def set_unrecorded(self, count: int) -> None:
        """How many events of this session could not be recorded (a best-effort entry that failed to be written)."""
        self._unrecorded = count
        self._unrecorded_notice.setVisible(count > 0)
        if count:
            self._unrecorded_notice.setText(
                f"{count} event{'s' if count != 1 else ''} from this session could not be written to the activity log "
                "(the operations themselves were not affected). The log is incomplete for them."
            )

    def _usable(self, reply: Reply) -> bool:
        if self._gone[0]:
            return False
        return reply.ok or reply.error.kind is not ErrorKind.SHUTDOWN

    def refresh(self) -> None:
        """Read the newest entries again (as many as are already shown), keeping the selection."""
        if self._db is None:
            self._show_state(self.STORAGE, NO_STORAGE)
            return
        selected = self.selected_entry().id if self.selected_entry() else None
        wanted = max(PAGE_SIZE, len(self._entries))
        self._refresh_generation += 1
        generation = self._refresh_generation
        if not self._entries and self._kind != self.CONTENT:
            self._show_state(self.LOADING, "Reading the activity log…")
        self._db.submit(ListActivity(wanted), lambda reply: self._on_refreshed(generation, selected, wanted, reply))

    def _on_refreshed(self, generation: int, selected: int | None, wanted: int, reply: Reply) -> None:
        if generation != self._refresh_generation or not self._usable(reply):
            return
        if not reply.ok:  # a failure is never shown as an empty log
            self._show_state(self.FAILED, f"Reading the log failed: {reply.error.message}")
            return
        self._notice.setVisible(False)
        self._entries = list(reply.value)
        self._more_available = len(self._entries) == wanted  # a full page: there may be older entries
        self._render(select=selected)

    def load_older(self) -> None:
        if self._db is None or not self._entries:
            return
        self._older_generation += 1
        generation = self._older_generation
        before = len(self._entries)
        self._db.submit(
            ListActivity(PAGE_SIZE, before_id=self._entries[-1].id),
            lambda reply: self._on_older(generation, before, reply),
        )

    def _on_older(self, generation: int, before: int, reply: Reply) -> None:
        if generation != self._older_generation or not self._usable(reply):
            return
        if not reply.ok:
            self._notice.setText(f"The older entries could not be loaded: {reply.error.message}")
            self._notice.setVisible(True)
            return
        if len(self._entries) != before:  # refreshed meanwhile: these "older" entries may already be in the list
            return
        self._notice.setVisible(False)
        selected = self.selected_entry().id if self.selected_entry() else None
        self._entries = self._entries + list(reply.value)
        self._more_available = len(reply.value) == PAGE_SIZE
        self._render(select=selected)

    def refresh_ages(self) -> None:
        """Let the relative ages move on with the clock (nothing is fetched again)."""
        for row, entry in enumerate(self._entries[: self._table.rowCount()]):
            item = self._table.item(row, 0)
            if item is not None:
                item.setText(timefmt.age_text(entry.occurred_at))
        entry = self.selected_entry()
        if entry is not None:
            self._when.setText(f"{timefmt.age_text(entry.occurred_at)} · {timefmt.exact_local(entry.occurred_at)}")

    # -- rendering ------------------------------------------------------------------------------------------------------

    def _show_state(self, kind: str, message: str = "") -> None:
        """Nothing to list. Each reason looks different: loading, empty, storage (no database) and failed (never an empty log)."""
        self._kind = kind
        self._entries = []
        self._more_available = False
        if kind == self.CONTENT:
            self._placeholder_card.setVisible(False)
            self._content.setVisible(True)
            return
        icon, title = {
            self.LOADING: ("activity", "Loading…"),
            self.EMPTY: ("activity", "Nothing recorded yet"),
            self.STORAGE: ("triangle-exclamation-point", "The activity log is unavailable"),
            self.FAILED: ("circle-x", "The activity log could not be loaded"),
        }[kind]
        self._placeholder.set_icon(icon)
        self._placeholder.set_title(title)
        self._placeholder.setText(message)
        self._placeholder_card.setVisible(True)
        self._content.setVisible(False)
        self._table.setRowCount(0)
        self._update_buttons()

    def _render(self, select: int | None = None) -> None:
        if not self._entries:
            self._show_state(self.EMPTY, NO_ACTIVITY)
            return
        self._kind = self.CONTENT
        self._placeholder_card.setVisible(False)
        self._content.setVisible(True)
        table = self._table
        table.blockSignals(True)
        table.setRowCount(len(self._entries))
        for row, entry in enumerate(self._entries):
            word = outcome_text(entry.outcome)
            values = (
                (timefmt.age_text(entry.occurred_at), None, timefmt.exact_tooltip(entry.occurred_at)),
                (event_text(entry.event), None, None),
                (entry.message, None, entry.message),
                (file_text(entry), None, entry.path),
                (word, OUTCOME_STATUS.get(entry.outcome), None),
            )
            for column, (text, key, tip) in enumerate(values):
                table.setItem(row, column, _item(text, key, tip))
        table.blockSignals(False)
        if select is not None:
            for row, entry in enumerate(self._entries):
                if entry.id == select:
                    table.selectRow(row)
                    break
        self._on_selected()
        self._update_buttons()
        self.fit_columns()

    DESCRIPTION_ROOM = 300  # the description is the entry: the file, then the event, give way to keep this much of it

    def hidden_columns(self) -> set[int]:
        header = self._table.horizontalHeader()
        return {c for c in (1, 3) if header.isSectionHidden(c)}

    def fit_columns(self) -> None:
        """Keep room for the description: when the table is narrow the File column, then the Event column, are left out.
        Nothing is lost: the detail shows the event, the file and its path, and the description's tooltip has the sentence."""
        table, header = self._table, self._table.horizontalHeader()
        room = table.viewport().width()
        if room <= 0:
            return
        natural = {c: max(table.sizeHintForColumn(c), header.sectionSizeHint(c)) for c in (0, 1, 4)}
        natural[3] = self._file_width
        used = natural[0] + natural[4]
        show_event = room - used - natural[1] >= self.DESCRIPTION_ROOM
        show_file = show_event and room - used - natural[1] - natural[3] >= self.DESCRIPTION_ROOM
        for column, show in ((1, show_event), (3, show_file)):
            if show == header.isSectionHidden(column):
                header.setSectionHidden(column, not show)

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        super().resizeEvent(event)
        self.fit_columns()

    def _on_selected(self) -> None:
        entry = self.selected_entry()
        self._pick.setVisible(entry is None)
        self._detail_box.setVisible(entry is not None)
        if entry is None:
            return
        self._title.setText(event_text(entry.event))
        self._chip.set_status(OUTCOME_STATUS.get(entry.outcome), outcome_text(entry.outcome))
        self._when.setText(f"{timefmt.age_text(entry.occurred_at)} · {timefmt.exact_local(entry.occurred_at)}")
        self._message.setText(entry.message)
        self._path.setPlainText(entry.path or "")
        self._path.setVisible(bool(entry.path))
        self._path_caption.setVisible(bool(entry.path))
        self._extra.setText(entry.detail or "")
        self._extra.setVisible(bool(entry.detail))
        self._open_run.setVisible(entry.run_id is not None)

    def _on_open_run(self) -> None:
        entry = self.selected_entry()
        if entry is not None and entry.run_id is not None:
            self.openRunRequested.emit(entry.run_id)

    def _update_buttons(self) -> None:
        self._refresh_button.setEnabled(self._db is not None)
        self._older_button.setEnabled(self._db is not None and self._more_available)
        shown = len(self._entries)
        self._count_label.setText(f"Showing {shown:,} entr{'y' if shown == 1 else 'ies'}" if shown else "")
