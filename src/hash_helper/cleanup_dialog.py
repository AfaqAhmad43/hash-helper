"""The retention preview: what a cleanup would delete and what it keeps, the warning that deletion is permanent, and the explicit
confirmation.

Nothing is changed by this dialog: it only READS the backup destination (on a worker thread, with progress and Cancel), and
accepting it only means the user confirmed. The caller then runs the cleanup, which plans again from scratch under the application
locks and deletes only the confirmed backups that are still eligible. The list shown here is advisory.
"""

from __future__ import annotations

import threading

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QAbstractItemView,
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QLabel,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QStackedWidget,
    QToolButton,
    QVBoxLayout,
    QWidget,
)

from . import backup, retention, timefmt
from .file_list import format_size_compact
from .history_view import _item, _read_only_table
from .ui import tokens as tk
from .ui.widgets import InfoBar

WARNING = "Deletion is permanent and cannot be undone. Deleted backups are not moved to the Recycle Bin."
ADVISORY = (
    "This list is checked again, from scratch, right before anything is deleted. Only backups listed here that still qualify "
    "are deleted, one at a time, and the cleanup stops at the first problem."
)
KIND_WORDS = {backup.KIND_MANUAL: "Backup", backup.KIND_AUTOMATIC: "Automatic backup"}

STATE_PLANNING, STATE_READY, STATE_NOTHING, STATE_REFUSED, STATE_CANCELLED, STATE_FAILED = (
    "planning", "ready", "nothing", "refused", "cancelled", "failed")


def rule_sentence(keep_count: int, keep_days: int) -> str:
    unit = "day" if keep_days == 1 else "days"
    count = "backup" if keep_count == 1 else "backups"
    return (
        f"A backup is deleted only if it is valid, older than {keep_days:,} {unit}, and not one of the newest {keep_count:,} valid "
        f"{count}. Backups younger than {keep_days:,} {unit}, and the newest valid backup, are always kept."
    )


def nothing_sentence(plan: retention.Plan) -> str:
    valid = plan.valid_count
    return (
        f"Nothing to delete. {valid:,} valid {'backup is' if valid == 1 else 'backups are'} kept under the current limits"
        + (f", and {sum(1 for k in plan.kept if k.reason == retention.KEPT_INVALID):,} invalid are left alone" if any(
            k.reason == retention.KEPT_INVALID for k in plan.kept) else "")
        + "."
    )


class _Signals(QObject):
    progress = Signal(str, int, int)
    planned = Signal(object)  # a retention.Plan, an exception text (str), or None when cancelled


class CleanupPreviewDialog(QDialog):
    CONFIRM_TEXT = "I understand that these backups are deleted permanently and cannot be recovered."

    def __init__(self, destination: str, keep_count: int, keep_days: int, data_dir, parent=None, *, planner=None) -> None:
        super().__init__(parent)
        self.setWindowTitle("Review cleanup")
        self.setModal(True)
        self.setMinimumSize(760, 520)
        self.resize(860, 680)
        self.state = STATE_PLANNING
        self.plan: retention.Plan | None = None
        self._destination = destination
        self._keep_count, self._keep_days = keep_count, keep_days
        self._cancel = threading.Event()
        self._gone = False
        self._signals = _Signals()
        self._signals.progress.connect(self._on_progress)
        self._signals.planned.connect(self._on_planned)

        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        title = QLabel("Review cleanup")
        title.setProperty("role", "h2")
        self._rule = QLabel(rule_sentence(keep_count, keep_days))
        self._rule.setWordWrap(True)
        self._rule.setProperty("role", "secondary")
        self._where = QLabel(f"In {destination}")
        self._where.setWordWrap(True)
        self._where.setProperty("role", "secondary")
        self._where.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout.addWidget(title)
        layout.addWidget(self._rule)
        layout.addWidget(self._where)

        # Page 0: planning (progress and Cancel). Page 1: the outcome.
        self._stack = QStackedWidget()
        planning = QWidget()
        planning_layout = QVBoxLayout(planning)
        planning_layout.setContentsMargins(0, 12, 0, 12)
        self._stage = QLabel("Checking the backups…")
        self._stage.setAccessibleName("Cleanup preview progress")
        self._bar = QProgressBar()
        self._bar.setRange(0, 0)
        self._bar.setTextVisible(False)
        planning_layout.addWidget(self._stage)
        planning_layout.addWidget(self._bar)
        planning_layout.addStretch(1)
        outcome = QWidget()
        self._outcome_layout = QVBoxLayout(outcome)
        self._outcome_layout.setContentsMargins(0, 0, 0, 0)
        self._outcome_layout.setSpacing(8)
        self._message = InfoBar("", "warning")
        self._message.setSizePolicy(QSizePolicy.Policy.Preferred, QSizePolicy.Policy.Maximum)
        self._delete_heading = QLabel()
        self._delete_heading.setProperty("role", "h3")
        self._delete_table = _read_only_table(("Backup", "Type", "Created", "Size", "Age"))
        self._style_table(self._delete_table, fitted=(2, 3, 4))
        self._kept_toggle = QToolButton()
        self._kept_toggle.setCheckable(True)
        self._kept_toggle.setToolButtonStyle(Qt.ToolButtonStyle.ToolButtonTextOnly)
        self._kept_toggle.toggled.connect(self._toggle_kept)
        self._kept_table = _read_only_table(("Backup", "Created", "Why it is kept"))
        self._style_table(self._kept_table, fitted=(1,))
        self._kept_table.setVisible(False)
        self._advisory = QLabel(ADVISORY)
        self._advisory.setWordWrap(True)
        self._advisory.setProperty("role", "hint")
        self._confirm = QCheckBox(self.CONFIRM_TEXT)
        for widget, stretch in ((self._message, 0), (self._delete_heading, 0), (self._delete_table, 3), (self._kept_toggle, 0),
                                (self._kept_table, 2), (self._advisory, 0), (self._confirm, 0)):
            self._outcome_layout.addWidget(widget, stretch)
        self._outcome_layout.addStretch(0)
        self._stack.addWidget(planning)
        self._stack.addWidget(outcome)
        layout.addWidget(self._stack, 1)

        buttons = QDialogButtonBox()
        self.delete_button = QPushButton("Delete permanently…")
        self.delete_button.setEnabled(False)
        self.delete_button.setAutoDefault(False)  # never the default: confirming is a deliberate act
        self.delete_button.setVisible(False)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setDefault(True)
        buttons.addButton(self.delete_button, QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton(self.cancel_button, QDialogButtonBox.ButtonRole.RejectRole)
        layout.addWidget(buttons)
        self._confirm.toggled.connect(self.delete_button.setEnabled)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        self.destroyed.connect(lambda *_: setattr(self, "_gone", True))

        plan = planner or retention.preview
        signals, cancel = self._signals, self._cancel

        def run() -> None:
            try:
                result = plan(
                    destination, keep_count, keep_days, data_dir=data_dir, cancel=cancel,
                    progress=lambda stage, done, total: signals.progress.emit(stage, done, total))
            except backup.BackupCancelled:
                result = None
            except Exception as exc:  # noqa: BLE001 - never leave the dialog waiting
                result = f"{type(exc).__name__}"
            try:
                signals.planned.emit(result)
            except RuntimeError:
                pass  # the dialog is gone

        self._thread = threading.Thread(target=run, daemon=True)
        self._thread.start()

    # -- the planning thread's results ------------------------------------------------------------------------------------------

    def _on_progress(self, stage: str, done: int, total: int) -> None:
        if self._gone or self.state != STATE_PLANNING:
            return
        self._stage.setText(f"{stage}… {done:,} of {total:,}" if total else f"{stage}…")
        self._bar.setRange(0, max(total, 1))
        self._bar.setValue(done)

    def _on_planned(self, result) -> None:
        if self._gone or self.state != STATE_PLANNING:
            return
        if result is None:
            self.state = STATE_CANCELLED
            self.reject()
            return
        if isinstance(result, str):
            self._finish(STATE_FAILED, "warning", "The backups could not be checked. Nothing was changed.")
            return
        self.plan = result
        if result.refusal:
            self._finish(STATE_REFUSED, "warning", f"A cleanup cannot run now: {retention.refusal_text(result.refusal)}.")
        elif not result.eligible:
            self._fill_kept(result)
            self._finish(STATE_NOTHING, "info", nothing_sentence(result))
        else:
            self._fill(result)
            self._finish(STATE_READY, "warning", WARNING)

    def _finish(self, state: str, level: str, text: str) -> None:
        self.state = state
        self._message.set_level("neutral" if level == "info" else level)
        self._message.setText(text)
        ready = state == STATE_READY
        self._delete_heading.setVisible(ready)
        self._delete_table.setVisible(ready)
        self._advisory.setVisible(ready)
        self._confirm.setVisible(ready)
        self.delete_button.setVisible(ready)
        has_kept = self.plan is not None and bool(self.plan.kept)
        self._kept_toggle.setVisible(has_kept and state in (STATE_READY, STATE_NOTHING))
        self._kept_table.setVisible(has_kept and self._kept_toggle.isChecked() and state in (STATE_READY, STATE_NOTHING))
        self.cancel_button.setText("Cancel" if ready else "Close")
        self._stack.setCurrentIndex(1)

    # -- filling the lists ---------------------------------------------------------------------------------------------------------

    def _fill(self, plan: retention.Plan) -> None:
        count = len(plan.eligible)
        noun = "backup" if count == 1 else "backups"
        self._delete_heading.setText(f"Will be deleted permanently: {count:,} {noun}, {format_size_compact(plan.eligible_bytes)}")
        self.delete_button.setText(f"Delete {count:,} {noun} permanently…")
        table = self._delete_table
        table.setRowCount(count)
        for row, item in enumerate(plan.eligible):
            values = (
                (item.name, None, item.name), (KIND_WORDS.get(item.kind, item.kind), None, None),
                (timefmt.exact_local(item.created_at), None, item.created_at),
                (format_size_compact(item.size), None, f"{item.size:,} bytes"), (f"{item.age_days:,} days", None, None))
            for column, (text, key, tip) in enumerate(values):
                table.setItem(row, column, _item(text, key, tip))
        self._fill_kept(plan)

    def _fill_kept(self, plan: retention.Plan) -> None:
        kept = plan.kept
        noun = "backup" if len(kept) == 1 else "backups"
        self._kept_toggle.setText(f"{'Hide' if self._kept_toggle.isChecked() else 'Show'} the {len(kept):,} {noun} that will be kept")
        table = self._kept_table
        table.setRowCount(len(kept))
        for row, item in enumerate(kept):
            reason = retention.KEPT_REASONS[item.reason]
            if item.detail:
                reason = f"{reason} ({item.detail})"
            values = (
                (item.name, tk.WARNING if item.reason == retention.KEPT_INVALID else None, item.name),
                (timefmt.exact_local(item.created_at) if item.created_at else "—", None, item.created_at),
                (reason, None, reason))
            for column, (text, key, tip) in enumerate(values):
                table.setItem(row, column, _item(text, key, tip))

    @staticmethod
    def _style_table(table, fitted) -> None:
        """Dates, sizes and ages take the width they need; the rest share what is left (no sideways scrolling)."""
        from PySide6.QtWidgets import QHeaderView
        table.setMinimumHeight(110)
        table.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        table.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        table.setWordWrap(False)
        table.setTextElideMode(Qt.TextElideMode.ElideMiddle)
        header = table.horizontalHeader()
        header.setStretchLastSection(False)
        for column in range(table.columnCount()):
            header.setSectionResizeMode(
                column, QHeaderView.ResizeMode.ResizeToContents if column in fitted else QHeaderView.ResizeMode.Stretch)
        header.setMinimumSectionSize(60)

    def _toggle_kept(self, shown: bool) -> None:
        if self.plan is not None:
            self._fill_kept(self.plan)
        self._kept_table.setVisible(shown and self.state in (STATE_READY, STATE_NOTHING))

    # -- the answer --------------------------------------------------------------------------------------------------------------------

    def confirmed_names(self) -> list[str]:
        """The backups the user confirmed (oldest first): what the preview listed, nothing more."""
        return [item.name for item in self.plan.eligible] if self.plan is not None and self.state == STATE_READY else []

    def reject(self) -> None:
        self._cancel.set()  # stops a planning that is still running
        super().reject()

    def done(self, result: int) -> None:
        self._cancel.set()
        super().done(result)
