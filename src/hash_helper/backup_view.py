"""The Backup page: where backups are made, the backups and safety copies that exist, and a way to validate each.

* Two kinds are listed, clearly apart: ordinary backups in the configured destination, and the safety copies made before a
  database upgrade, which live in a dedicated local folder beside the database. An unavailable destination never hides the
  safety copies (they do not depend on it).
* Discovery and validation only READ. They run on background threads (a network folder may be slow) and never modify a
  backup file or a manifest. Entries that are not recognised backups (unfinished files, orphaned or malformed manifests) are
  shown separately and inertly, with the reason, never as backups.
* Making a backup is done by the window (through the database thread); this page asks for it and shows the result.
"""

from __future__ import annotations

import os
import threading
from pathlib import Path

from PySide6.QtCore import QObject, Qt, Signal
from PySide6.QtWidgets import (
    QFileDialog,
    QFrame,
    QHBoxLayout,
    QHeaderView,
    QLabel,
    QPushButton,
    QScrollArea,
    QVBoxLayout,
    QWidget,
)

from . import autobackup, backup, restore, timefmt
from .file_list import format_size_compact
from .history_view import _item, _read_only_table
from .settings import SettingsStore
from .ui import tokens as tk
from .ui.delegates import STATUS
from .ui.icons import bind_icon
from .ui.widgets import Card, CardHeading, EmptyState, InfoBar, StatusChip, WrapText

BANNER = (
    "A backup is a copy of the Hash-Helper database (records, baselines and history), never of your files. Validation "
    "shows that a backup is intact and consistent; it is not proof that it is authentic."
)
LOC_DESTINATION = "destination"
LOC_SAFETY = "safety"
LOC_PRE_RESTORE = "prerestore"
TYPE_WORDS = {LOC_DESTINATION: "Backup", LOC_SAFETY: "Safety copy before upgrade", LOC_PRE_RESTORE: "Pre-restore backup"}
AUTOMATIC_WORD = "Automatic backup"
KIND_OF = {LOC_DESTINATION: backup.DESTINATION_KINDS, LOC_SAFETY: backup.KIND_PRE_MIGRATION, LOC_PRE_RESTORE: backup.KIND_PRE_RESTORE}

def type_word(location: str, entry) -> str:
    """What the Type column and the details say a backup is: an automatic one is named as such."""
    if location == LOC_DESTINATION and getattr(entry, "kind", None) == backup.KIND_AUTOMATIC:
        return AUTOMATIC_WORD
    return TYPE_WORDS[location]


NOT_VALIDATED = "Not validated"
VALIDATING = "Validating…"
STATUS_KEYS = {
    NOT_VALIDATED: tk.NEVER,
    VALIDATING: tk.UNFINISHED,
    "Valid": tk.MATCHED,
    "Valid · older schema": tk.MATCHED,
    "Invalid": tk.WARNING,
    "Cancelled": tk.UNFINISHED,
}
OTHER_WORDS = {
    backup.STATE_INCOMPLETE: "Incomplete",
    backup.STATE_ORPHAN_MANIFEST: "Orphaned manifest",
    backup.STATE_UNRECOGNISED: "Unrecognised",
}
RECOGNISED_HEADERS = ("Type", "Created", "Schema", "Size", "Status")
OTHER_HEADERS = ("File", "State", "Details")


def validation_label(result: backup.ValidationResult | None) -> str:
    if result is None:
        return NOT_VALIDATED
    if not result.valid:
        return "Invalid"
    return "Valid · older schema" if result.compatibility == backup.COMPAT_OLDER else "Valid"


def restore_notice(read: restore.MarkerRead | None, outcome: restore.RestoreOutcome | None):
    """What the restore card says, from the marker and what this start found. Returns ``None`` (no card) or
    ``(level, title, text, buttons)``; ``buttons`` is a subset of {"cancel", "dismiss", "retry"}. Fixed sentences only."""
    if read is None or read.status == "none":
        return None
    if read.status == "invalid":
        return ("warning", "A pending-restore file is damaged",
                f"It is {read.reason}. Hash-Helper does not apply it and does not remove it. Your database was not changed.", ())
    marker = read.marker
    name = marker.backup_file
    deferred = outcome is not None and outcome.kind == restore.OUT_DEFERRED
    if marker.state in restore.APPLICABLE:
        text = (f"The restore from {name} is applied the next time Hash-Helper starts, before anything else, if no other "
                "Hash-Helper window is running. Nothing has changed yet.")
        if deferred:
            text = (f"A restore from {name} was pending at this start, but other Hash-Helper windows are running, so it was "
                    "not applied. Close them all and start Hash-Helper again. Nothing has changed.")
        return ("info", "A restore is pending", text, ("cancel",))
    reason = restore.REASONS.get(marker.outcome_code or "", "")
    pre = f" The database it replaced is kept in the pre-restore backup {marker.safety_file}." if marker.safety_file else ""
    if marker.state == restore.APPLIED:
        found = outcome is not None and outcome.kind == restore.OUT_ALREADY_APPLIED
        title = "Restore found already applied" if found else "Restore applied"
        lead = "An earlier start completed this restore before it was interrupted." if found else "The database was restored."
        return ("info", title, f"{lead} It was restored from {name}.{pre} No file on disk was changed.", ("dismiss",))
    if marker.state == restore.NOT_APPLIED:
        return ("warning", "Restore not applied",
                f"The restore from {name} was not applied, and your database is unchanged: {reason}.{pre}", ("dismiss", "retry"))
    return ("error", "Restore uncertain: the database was not opened",
            f"It could not be established whether the restore from {name} was applied: {reason}.{pre} Hash-Helper has not "
            "opened the database. Inspect it and the pre-restore backup, then acknowledge this to continue.", ("dismiss",))


def compatibility_sentence(result: backup.ValidationResult) -> str:
    """What a result means for THIS version, apart from whether the backup itself is sound."""
    if result.compatibility == backup.COMPAT_CURRENT:
        return "Its schema is the current one, so it is usable as it is."
    if result.compatibility == backup.COMPAT_OLDER:
        return (
            f"It is sound for its own older schema (version {result.schema_version}). It is not the current schema "
            "version: the normal upgrade would be applied when it is used."
        )
    if result.compatibility == backup.COMPAT_NEWER:
        return "It was made by a newer version of Hash-Helper and is rejected."
    if result.compatibility == backup.COMPAT_UNSUPPORTED:
        return "Its schema version is not supported and it is rejected."
    return ""


class _Signals(QObject):
    scanned = Signal(int, str, object)  # generation, location, ScanResult
    validated = Signal(int, str, str, object)  # token, location, name, ValidationResult | None (cancelled)


class _Section(QWidget):
    """One kind of backup: its folder, a notice about the folder, the recognised backups, and what is not recognised."""

    def __init__(self, title: str, note: str, location: str) -> None:
        super().__init__()
        self.location = location
        self.heading = CardHeading(title, "")
        self.notice = InfoBar("", "warning")
        self.notice.setVisible(False)
        self.table = _read_only_table(RECOGNISED_HEADERS, {4: STATUS})
        self.table.horizontalHeader().setStretchLastSection(True)
        self.empty = EmptyState(note, icon="archive", compact=True)
        self.others_heading = QLabel("Incomplete or unrecognised")
        self.others_heading.setProperty("role", "hint")
        self.others = _read_only_table(OTHER_HEADERS, {1: STATUS})
        others_header = self.others.horizontalHeader()
        others_header.setStretchLastSection(True)
        others_header.setSectionResizeMode(0, QHeaderView.ResizeMode.Interactive)  # a long file name is elided, not allowed to
        others_header.resizeSection(0, self.others.fontMetrics().averageCharWidth() * 34)  # push the reason off the page
        self.others_heading.setVisible(False)
        self.others.setVisible(False)
        self.card = Card(padding=(0, 14, 0, 6))
        self.card.body.setSpacing(6)
        head = QWidget()
        head_layout = QVBoxLayout(head)
        head_layout.setContentsMargins(16, 0, 16, 0)
        head_layout.setSpacing(6)
        head_layout.addWidget(self.heading)
        head_layout.addWidget(self.notice)
        self.card.body.addWidget(head)
        self.card.body.addWidget(self.empty)
        self.card.body.addWidget(self.table)
        others_box = QWidget()
        others_layout = QVBoxLayout(others_box)
        others_layout.setContentsMargins(16, 4, 16, 0)
        others_layout.setSpacing(4)
        others_layout.addWidget(self.others_heading)
        self.card.body.addWidget(others_box)
        self.card.body.addWidget(self.others)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.addWidget(self.card)
        self.recognised: list[backup.BackupEntry] = []


class BackupView(QWidget):
    """Read-only discovery and validation, plus the destination setting. ``backUpRequested`` asks the window to make a backup."""

    backUpRequested = Signal()
    cleanupRequested = Signal()  # the user asked to review a cleanup of old backups (nothing is deleted by asking)
    validated = Signal(object, object, str)  # BackupEntry, ValidationResult, location
    busyChanged = Signal()
    validationCancelled = Signal()
    restoreRequested = Signal(str, object)  # location, BackupEntry: the user asked to restore from it
    cancelRequestRequested = Signal()
    dismissRequested = Signal()
    retryRequested = Signal()

    def __init__(self, settings: SettingsStore, safety_folder: Path | None, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._settings = settings
        self._safety_folder = Path(safety_folder) if safety_folder is not None else None
        self._pre_restore_folder = (
            self._safety_folder.parent / backup.PRE_RESTORE_FOLDER_NAME if self._safety_folder is not None else None)
        self._restore_blocked = False  # a restore request or an unacknowledged outcome exists
        self._signals = _Signals()
        self._signals.scanned.connect(self._on_scanned)
        self._signals.validated.connect(self._on_validated)
        self._generation = 0
        self._pending_scans = 0
        self._validation_token = 0
        self._validating: tuple[str, str] | None = None
        self._cancel: threading.Event | None = None
        self._results: dict[tuple, backup.ValidationResult] = {}
        self._window_busy = False
        self._backup_running = False
        self._has_db = True
        self._gone = False
        self.destroyed.connect(lambda *_: setattr(self, "_gone", True))

        self._banner = InfoBar(BANNER, "neutral")

        # The destination.
        self._destination_text = WrapText("", min_lines=1)
        self._destination_text.setAccessibleName("Backup destination")
        self._destination_note = QLabel()
        self._destination_note.setWordWrap(True)
        self._destination_note.setProperty("role", "secondary")
        self._same_drive = InfoBar(
            "The destination is on the same drive as the database. A backup there protects against a damaged database "
            "but not against losing the drive.", "warning")
        self._same_drive.setVisible(False)
        self._save_problem = InfoBar("", "warning")
        self._save_problem.setVisible(False)
        self._choose_button = QPushButton("Choose Folder…")
        self._choose_button.setToolTip("The one folder backups are made in: a local, removable or network folder.")
        self._choose_button.clicked.connect(self.choose_destination)
        bind_icon(self._choose_button, "folder", "text", 16)
        self._backup_button = QPushButton("Back up now")
        self._backup_button.setProperty("role", "primary")
        self._backup_button.setToolTip("Copies the database into the destination, validates the copy, then publishes it.")
        self._backup_button.clicked.connect(self.backUpRequested.emit)
        bind_icon(self._backup_button, "archive", "accent_text", 16)
        self._refresh_button = QPushButton("Refresh")
        self._refresh_button.setToolTip("Looks at the folders again. It never changes anything.")
        self._refresh_button.clicked.connect(self.refresh)
        bind_icon(self._refresh_button, "refresh-cw", "text", 16)
        self._cleanup_button = QPushButton("Review cleanup…")
        self._cleanup_button.setToolTip(
            "Shows which old backups a cleanup would delete and which it keeps. Nothing is deleted until you confirm.")
        self._cleanup_button.clicked.connect(self.cleanupRequested.emit)
        destination = Card()
        destination.body.setSpacing(8)
        destination.body.addWidget(CardHeading("Destination"))
        destination.body.addWidget(self._destination_text)
        destination.body.addWidget(self._destination_note)
        destination.body.addWidget(self._same_drive)
        destination.body.addWidget(self._save_problem)
        buttons = QHBoxLayout()
        buttons.setSpacing(8)
        buttons.addWidget(self._backup_button)
        buttons.addWidget(self._choose_button)
        buttons.addWidget(self._refresh_button)
        buttons.addWidget(self._cleanup_button)
        buttons.addStretch(1)
        destination.body.addLayout(buttons)

        # Automatic backups: what the start-up check found, and what this session's attempt did.
        self._auto_lines = QLabel()
        self._auto_lines.setWordWrap(True)
        self._auto_lines.setProperty("role", "secondary")
        self._auto_lines.setAccessibleName("Automatic backup status")
        self._auto_lines.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._auto_notice = InfoBar("", "info")
        self._auto_notice.setVisible(False)
        self._auto_card = Card()
        self._auto_card.body.setSpacing(8)
        self._auto_card.body.addWidget(CardHeading("Automatic backups"))
        self._auto_card.body.addWidget(self._auto_lines)
        self._auto_card.body.addWidget(self._auto_notice)
        self._auto_status = autobackup.Status()

        # The two kinds.
        self._backups = _Section("Backups", "No backups have been made in this destination yet.", LOC_DESTINATION)
        self._safety = _Section(
            "Safety copies before upgrades",
            "No safety copy has been made yet. One is made automatically before the database is upgraded.", LOC_SAFETY)
        self._prerestore = _Section(
            "Pre-restore backups",
            "None yet. One is made automatically, and validated, before a restore replaces the database.", LOC_PRE_RESTORE)
        self._sections = (self._backups, self._safety, self._prerestore)
        for section in self._sections:
            section.table.itemSelectionChanged.connect(lambda s=section: self._on_selected(s))
            section.others.itemSelectionChanged.connect(lambda s=section: self._on_other_selected(s))

        # The selected entry.
        self._title = QLabel("Select a backup")
        self._title.setProperty("role", "h2")
        self._title.setAccessibleName("Selected backup")
        self._title.setWordWrap(True)  # a long file name wraps at its hyphens instead of pushing the button out of the card
        self._title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._chip = StatusChip()
        self._facts = QLabel()
        self._facts.setWordWrap(True)
        self._facts.setProperty("role", "secondary")
        self._facts.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._outcome = QLabel()
        self._outcome.setWordWrap(True)
        self._outcome.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._outcome.setAccessibleName("Validation result")
        self._validate_button = QPushButton("Validate")
        self._validate_button.setToolTip("Checks the backup against its own schema. It never changes the backup or its manifest.")
        self._validate_button.clicked.connect(self.validate_selected)
        bind_icon(self._validate_button, "shield-check", "text", 16)
        title_row = QHBoxLayout()
        title_row.setSpacing(10)
        title_row.addWidget(self._title, 1)
        title_row.addWidget(self._chip, 0, Qt.AlignmentFlag.AlignTop)
        self._restore_button = QPushButton("Restore…")
        self._restore_button.setToolTip(
            "Shows what restoring this backup would replace, and asks you to confirm. Nothing changes until the next start.")
        self._restore_button.clicked.connect(self._on_restore_clicked)
        bind_icon(self._restore_button, "rotate-ccw-clock", "text", 16)
        title_row.addWidget(self._validate_button, 0, Qt.AlignmentFlag.AlignTop)
        title_row.addWidget(self._restore_button, 0, Qt.AlignmentFlag.AlignTop)
        self._detail = Card()
        self._detail.body.setSpacing(6)
        self._detail.body.addLayout(title_row)
        self._detail.body.addWidget(self._facts)
        self._detail.body.addWidget(self._outcome)

        # The restore card: a pending request, or what the last start found (applied, not applied, uncertain).
        self._restore_title = QLabel()
        self._restore_title.setProperty("role", "h2")
        self._restore_title.setAccessibleName("Restore status")
        self._restore_text = InfoBar("", "info")  # the level (info, warning, error) says how serious the result is
        self._cancel_request_button = QPushButton("Cancel restore request")
        self._cancel_request_button.clicked.connect(self.cancelRequestRequested.emit)
        self._dismiss_button = QPushButton("Dismiss")
        self._dismiss_button.setToolTip("Acknowledges this result and removes the note that records it.")
        self._dismiss_button.clicked.connect(self.dismissRequested.emit)
        self._retry_button = QPushButton("Try again…")
        self._retry_button.setToolTip("Starts a new restore request (with a new preview and confirmation).")
        self._retry_button.clicked.connect(self.retryRequested.emit)
        self._restore_card = Card()
        self._restore_card.body.setSpacing(8)
        self._restore_card.body.addWidget(self._restore_title)
        self._restore_card.body.addWidget(self._restore_text)
        restore_buttons = QHBoxLayout()
        restore_buttons.setSpacing(8)
        for button in (self._cancel_request_button, self._dismiss_button, self._retry_button):
            restore_buttons.addWidget(button)
        restore_buttons.addStretch(1)
        self._restore_card.body.addLayout(restore_buttons)
        self._restore_card.setVisible(False)

        # What the last cleanup did (shown after it, until dismissed).
        self._cleanup_title = QLabel()
        self._cleanup_title.setProperty("role", "h2")
        self._cleanup_title.setAccessibleName("Cleanup result")
        self._cleanup_text = InfoBar("", "neutral")
        self._cleanup_dismiss = QPushButton("Dismiss")
        self._cleanup_dismiss.clicked.connect(self.hide_cleanup_result)
        self._cleanup_card = Card()
        self._cleanup_card.body.setSpacing(8)
        self._cleanup_card.body.addWidget(self._cleanup_title)
        self._cleanup_card.body.addWidget(self._cleanup_text)
        cleanup_buttons = QHBoxLayout()
        cleanup_buttons.addWidget(self._cleanup_dismiss)
        cleanup_buttons.addStretch(1)
        self._cleanup_card.body.addLayout(cleanup_buttons)
        self._cleanup_card.setVisible(False)

        content = QWidget()
        content_layout = QVBoxLayout(content)
        content_layout.setContentsMargins(0, 0, 0, 12)
        content_layout.setSpacing(12)
        content_layout.addWidget(self._restore_card)
        content_layout.addWidget(self._cleanup_card)
        content_layout.addWidget(destination)
        content_layout.addWidget(self._auto_card)
        content_layout.addWidget(self._backups)
        content_layout.addWidget(self._safety)
        content_layout.addWidget(self._prerestore)
        content_layout.addWidget(self._detail)
        content_layout.addStretch(1)
        scroll = QScrollArea()
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QFrame.Shape.NoFrame)
        scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        scroll.viewport().setAutoFillBackground(False)
        scroll.setWidget(content)
        content.setAutoFillBackground(False)
        self._scroll = scroll
        outer = QVBoxLayout(self)
        outer.setContentsMargins(0, 0, 0, 0)
        outer.setSpacing(10)
        outer.addWidget(self._banner)
        outer.addWidget(scroll, 1)
        self._show_destination()
        self._show_selection(None, None)
        self._update_buttons()

    # -- the window's view of this page ---------------------------------------------------------------------------------------

    def destination(self) -> str | None:
        return self._settings.settings.backup_destination

    def is_busy(self) -> bool:
        """A scan or a validation is running (the window treats it as an operation: nothing conflicting starts)."""
        return self._pending_scans > 0 or self._validating is not None

    def is_validating(self) -> bool:
        return self._validating is not None

    def request_cancel(self) -> None:
        """Cancel a running validation (thread-safe; the validation stops at its next step)."""
        if self._cancel is not None:
            self._cancel.set()

    def shutdown(self) -> None:
        """The window is closing: cancel, and ignore anything that arrives later. Never waits for a thread."""
        self._gone = True
        self.request_cancel()

    def set_restore_status(self, read: restore.MarkerRead | None, outcome: restore.RestoreOutcome | None) -> None:
        """Show the restore card for this marker (and what this start found); hide it when there is nothing to say."""
        notice = restore_notice(read, outcome)
        self._restore_blocked = notice is not None
        self._restore_card.setVisible(notice is not None)
        if notice is not None:
            level, title, text, buttons = notice
            self._restore_text.set_level("neutral" if level == "info" else level)
            self._restore_title.setText(title)
            self._restore_text.setText(text)
            self._cancel_request_button.setVisible("cancel" in buttons)
            self._dismiss_button.setVisible("dismiss" in buttons)
            self._retry_button.setVisible("retry" in buttons)
        self._update_buttons()

    def restore_card_title(self) -> str:
        return self._restore_title.text() if self._restore_card.isVisibleTo(self) else ""

    def _on_restore_clicked(self) -> None:
        picked = self.selected()
        if picked is not None:
            self.restoreRequested.emit(*picked)

    def set_window_state(self, *, busy: bool, has_db: bool, backup_running: bool) -> None:
        self._window_busy, self._has_db, self._backup_running = busy, has_db, backup_running
        self._update_buttons()

    # -- the destination -------------------------------------------------------------------------------------------------------

    def choose_destination(self) -> None:
        start = self.destination() or str(self._safety_folder.parent if self._safety_folder else Path.home())
        folder = QFileDialog.getExistingDirectory(self, "Choose the backup destination", start)
        if folder:
            self.set_destination(folder)

    def set_destination(self, folder: str) -> None:
        folder = os.path.normpath(folder)
        if self._safety_folder is not None and os.path.normcase(os.path.abspath(folder)) == os.path.normcase(
                os.path.abspath(self._safety_folder)):
            self._save_problem.setText(
                "That is the folder for safety copies made before upgrades. Choose a different folder for backups.")
            self._save_problem.setVisible(True)
            return
        saved = self._settings.update(backup_destination=folder)
        self._save_problem.setVisible(not saved)
        if not saved:
            self._save_problem.setText(self._settings.save_problem or "")
        self._show_destination()
        self.refresh()

    def _show_destination(self) -> None:
        destination = self.destination()
        self._destination_text.setPlainText(destination or "")
        self._destination_text.setVisible(bool(destination))
        self._destination_note.setText(
            "Backups are made in this folder. It is checked whenever a backup is made."
            if destination else "No destination is chosen yet. Choose a folder to make backups in.")
        same = None
        if destination and self._safety_folder is not None and os.path.isdir(destination):
            same = backup.same_volume(destination, self._safety_folder.parent)
        self._same_drive.setVisible(bool(same))
        self._update_buttons()

    # -- discovery -------------------------------------------------------------------------------------------------------------

    def refresh(self) -> None:
        """Look at both folders again (read-only; in the background). Does nothing while another operation is running."""
        if self._gone or self._validating is not None:
            return
        self._generation += 1
        generation = self._generation
        self._pending_scans = 0
        jobs = []
        destination = self.destination()
        if destination:
            jobs.append((LOC_DESTINATION, Path(destination), backup.DESTINATION_KINDS))
        else:
            self._apply_scan(LOC_DESTINATION, None)
        if self._safety_folder is not None:
            jobs.append((LOC_SAFETY, self._safety_folder, backup.KIND_PRE_MIGRATION))
        else:
            self._apply_scan(LOC_SAFETY, None)
        if self._pre_restore_folder is not None:
            jobs.append((LOC_PRE_RESTORE, self._pre_restore_folder, backup.KIND_PRE_RESTORE))
        else:
            self._apply_scan(LOC_PRE_RESTORE, None)
        self._pending_scans = len(jobs)
        for location, folder, kind in jobs:
            threading.Thread(
                target=lambda l=location, f=folder, k=kind: self._signals.scanned.emit(generation, l, backup.scan_folder(f, k)),
                daemon=True,
            ).start()
        self.busyChanged.emit()
        self._update_buttons()

    def _on_scanned(self, generation: int, location: str, result) -> None:
        if self._gone or generation != self._generation:
            return
        self._pending_scans = max(0, self._pending_scans - 1)
        self._apply_scan(location, result)
        self.busyChanged.emit()
        self._update_buttons()

    def _section(self, location: str) -> _Section:
        return {LOC_DESTINATION: self._backups, LOC_SAFETY: self._safety, LOC_PRE_RESTORE: self._prerestore}[location]

    def folder_of(self, location: str) -> Path | None:
        if location == LOC_DESTINATION:
            return Path(self.destination()) if self.destination() else None
        return self._safety_folder if location == LOC_SAFETY else self._pre_restore_folder

    def _apply_scan(self, location: str, result: backup.ScanResult | None) -> None:
        section = self._section(location)
        section.recognised = []
        section.table.blockSignals(True)
        section.table.setRowCount(0)
        section.others.setRowCount(0)
        section.notice.setVisible(False)
        if result is None:
            if location == LOC_DESTINATION:
                section.empty.setText("Choose a destination above to see its backups.")
            section.empty.setVisible(True)
            section.table.setVisible(False)
            section.others_heading.setVisible(False)
            section.others.setVisible(False)
            section.table.blockSignals(False)
            return
        if result.status != backup.FOLDER_OK:
            section.notice.setText(
                ("The destination is not available: " if location == LOC_DESTINATION else "This folder is not available: ")
                + (result.message or "") + "." + (
                    " Safety copies below are still shown." if location == LOC_DESTINATION else ""))
            section.notice.setVisible(True)
        elif location == LOC_SAFETY and not result.entries:
            section.empty.setText("No safety copy has been made yet. One is made automatically before the database is upgraded.")
        elif location == LOC_PRE_RESTORE and not result.entries:
            section.empty.setText("None yet. One is made automatically, and validated, before a restore replaces the database.")
        elif location == LOC_DESTINATION and not result.entries:
            section.empty.setText("No backups have been made in this destination yet.")
        section.recognised = result.backups
        section.heading.note.setText(
            f"{len(result.backups):,} found" if result.status == backup.FOLDER_OK else "")
        section.heading.note.setVisible(result.status == backup.FOLDER_OK)
        has_rows = bool(result.backups)
        section.empty.setVisible(not has_rows and not (result.status != backup.FOLDER_OK))
        section.table.setVisible(has_rows)
        section.table.setRowCount(len(result.backups))
        for row, entry in enumerate(result.backups):
            label = self._status_for(location, entry)
            values = (
                (type_word(location, entry), None, None),
                (timefmt.age_text(entry.created_at), None, timefmt.exact_tooltip(entry.created_at)),
                (str(entry.schema_version), None, f"Schema version {entry.schema_version}"),
                (format_size_compact(entry.size or 0), None, f"{entry.size:,} bytes"),
                (label, STATUS_KEYS.get(label), self._status_tip(location, entry)),
            )
            for column, (text, key, tip) in enumerate(values):
                section.table.setItem(row, column, _item(text, key, tip))
        others = result.others
        section.others_heading.setVisible(bool(others))
        section.others.setVisible(bool(others))
        section.others.setRowCount(len(others))
        for row, entry in enumerate(others):
            word = OTHER_WORDS[entry.state]
            for column, (text, key, tip) in enumerate((
                (entry.name, None, entry.name), (word, tk.WARNING, None), (entry.reason or "", None, entry.reason))):
                section.others.setItem(row, column, _item(text, key, tip))
        section.others_entries = others
        section.table.blockSignals(False)
        for table in (section.table, section.others):
            self._fit_height(table)
        self._on_selected(section)

    @staticmethod
    def _fit_height(table) -> None:
        """A list is exactly as tall as its rows, so a short list leaves no empty space (the page scrolls instead)."""
        rows = sum(table.rowHeight(r) for r in range(table.rowCount()))
        table.setFixedHeight(table.horizontalHeader().height() + rows + 4)
        table.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)

    # -- validation ------------------------------------------------------------------------------------------------------------

    def _result_key(self, location: str, entry: backup.BackupEntry) -> tuple:
        return (location, entry.name, entry.size, entry.created_at)

    def _status_for(self, location: str, entry: backup.BackupEntry) -> str:
        if self._validating == (location, entry.name):
            return VALIDATING
        return validation_label(self._results.get(self._result_key(location, entry)))

    def _status_tip(self, location: str, entry: backup.BackupEntry) -> str | None:
        result = self._results.get(self._result_key(location, entry))
        if result is None:
            return "Not checked yet. Select it and choose Validate."
        return result.reason if not result.valid else "Intact and consistent when it was last validated."

    def selected(self) -> tuple[str, backup.BackupEntry] | None:
        for section in self._sections:
            rows = section.table.selectionModel().selectedRows() if section.table.selectionModel() else []
            if rows and rows[0].row() < len(section.recognised):
                return section.location, section.recognised[rows[0].row()]
        return None

    def _on_selected(self, section: _Section) -> None:
        if section.table.selectionModel() and section.table.selectionModel().selectedRows():
            for other in self._sections:
                tables = (other.table, other.others) if other is not section else (section.others,)
                for table in tables:
                    table.blockSignals(True)
                    table.clearSelection()
                    table.blockSignals(False)
        picked = self.selected()
        if picked is None:
            self._show_selection(None, None)
        else:
            self._show_selection(*picked)
        self._update_buttons()

    def _on_other_selected(self, section: _Section) -> None:
        rows = section.others.selectionModel().selectedRows() if section.others.selectionModel() else []
        if not rows:
            return
        for other in self._sections:
            for table in ((other.table,) if other is section else (other.table, other.others)):
                table.blockSignals(True)
                table.clearSelection()
                table.blockSignals(False)
        entries = getattr(section, "others_entries", [])
        entry = entries[rows[0].row()] if rows[0].row() < len(entries) else None
        self._title.setText(entry.name if entry else "Select a backup")
        self._chip.set_status(tk.WARNING, OTHER_WORDS[entry.state]) if entry else self._chip.set_status(None, "")
        self._facts.setText("Not a valid backup, and nothing can be done with it here.")
        self._outcome.setText(entry.reason if entry and entry.reason else "")
        self._update_buttons()

    def _show_selection(self, location: str | None, entry: backup.BackupEntry | None) -> None:
        if entry is None:
            self._title.setText("Select a backup")
            self._chip.set_status(None, "")
            self._facts.setText("Select a backup or a safety copy to see its details and validate it.")
            self._outcome.setText("")
            return
        result = self._results.get(self._result_key(location, entry))
        label = self._status_for(location, entry)
        self._title.setText(entry.name)
        self._chip.set_status(STATUS_KEYS.get(label), label)
        self._facts.setText(
            f"{type_word(location, entry)} · created {timefmt.exact_local(entry.created_at)} · schema version "
            f"{entry.schema_version} · {entry.size:,} bytes · made by Hash-Helper {entry.app_version}")
        if result is None:
            self._outcome.setText("Not validated yet.")
        elif result.valid:
            self._outcome.setText("Intact and consistent: its SHA-256, structure and records match its manifest. "
                                  + compatibility_sentence(result))
        else:
            self._outcome.setText(f"Invalid: {result.reason}." + (" " + compatibility_sentence(result) if compatibility_sentence(result) else ""))

    def validate_selected(self) -> None:
        picked = self.selected()
        if picked is None or self._validating is not None or self._window_busy:
            return
        location, entry = picked
        folder = self.folder_of(location)
        if folder is None:
            return
        self._validation_token += 1
        token = self._validation_token
        cancel = self._cancel = threading.Event()
        self._validating = (location, entry.name)
        kind = entry.kind  # the kind this file's own name and manifest say (the destination holds two)
        path = folder / entry.name

        def run():
            try:
                result = backup.validate_backup(path, kind, cancel)
            except backup.BackupCancelled:
                result = None
            except Exception as exc:  # noqa: BLE001 - never leave the page waiting
                result = backup.ValidationResult(False, f"validation could not be completed ({exc})")
            self._signals.validated.emit(token, location, entry.name, result)

        self._refresh_rows()
        self.busyChanged.emit()
        self._update_buttons()
        threading.Thread(target=run, daemon=True).start()

    def _on_validated(self, token: int, location: str, name: str, result) -> None:
        if self._gone or token != self._validation_token:
            return
        entry = next((e for e in self._section(location).recognised if e.name == name), None)
        self._validating = None
        self._cancel = None
        if entry is not None and result is not None:
            self._results[self._result_key(location, entry)] = result
        self._refresh_rows()
        picked = self.selected()
        self._show_selection(*picked) if picked else self._show_selection(None, None)
        if result is not None and picked is not None:
            self._scroll.ensureWidgetVisible(self._detail)  # the result is what the user asked for: bring it into view
        if entry is not None and result is not None:
            self.validated.emit(entry, result, location)
        elif result is None:
            self.validationCancelled.emit()
        self.busyChanged.emit()
        self._update_buttons()

    def _refresh_rows(self) -> None:
        for section in self._sections:
            for row, entry in enumerate(section.recognised):
                label = self._status_for(section.location, entry)
                item = section.table.item(row, 4)
                if item is not None:
                    from .ui.delegates import STATUS_KEY_ROLE

                    item.setText(label)
                    item.setData(STATUS_KEY_ROLE, STATUS_KEYS.get(label))
                    item.setToolTip(self._status_tip(section.location, entry) or "")
        section = self._backups
        picked = self.selected()
        if picked:
            self._show_selection(*picked)

    def show_cleanup_result(self, level: str, title: str, lines: list[str]) -> None:
        """Show what a cleanup did (fixed sentences and counts). It stays until dismissed."""
        self._cleanup_title.setText(title)
        self._cleanup_text.set_level("neutral" if level == "info" else level)
        self._cleanup_text.setText(chr(10).join(lines))
        self._cleanup_card.setVisible(True)

    def hide_cleanup_result(self) -> None:
        self._cleanup_card.setVisible(False)

    def cleanup_result_title(self) -> str:
        return self._cleanup_title.text() if self._cleanup_card.isVisibleTo(self) else ""

    def set_auto_status(self, status: autobackup.Status) -> None:
        """Show the automatic-backup status (a plain value; the window computes it)."""
        self._auto_status = status
        self._auto_lines.setText("\n".join(autobackup.summary_lines(status, when=timefmt.exact_local)))
        self._auto_notice.setVisible(bool(status.notice))
        if status.notice:
            self._auto_notice.set_level(status.notice_level)
            self._auto_notice.setText(status.notice)

    def auto_status(self) -> autobackup.Status:
        return self._auto_status

    def refresh_ages(self) -> None:
        for section in self._sections:
            for row, entry in enumerate(section.recognised):
                item = section.table.item(row, 1)
                if item is not None:
                    item.setText(timefmt.age_text(entry.created_at))

    # -- buttons ---------------------------------------------------------------------------------------------------------------

    def _update_buttons(self) -> None:
        idle = not self._window_busy
        self._backup_button.setEnabled(idle and self._has_db and bool(self.destination()))
        self._choose_button.setEnabled(idle)
        self._refresh_button.setEnabled(idle)
        self._cleanup_button.setEnabled(idle and bool(self.destination()))
        self._validate_button.setEnabled(idle and self.selected() is not None)
        self._restore_button.setEnabled(idle and self.selected() is not None and not self._restore_blocked)
