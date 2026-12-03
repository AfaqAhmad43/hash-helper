"""Qt Widgets interface: hash a file, register it with a baseline, or verify it.

* "Calculate SHA-256" is informational only: nothing is registered or stored.
* "Register and Create Baseline…" asks for explicit authorization, then hashes
  the file and records it together with its trusted baseline in one atomic
  step. A baseline is never created without that authorization.
* "Register Without Baseline…" asks for explicit authorization, then records
  the file WITHOUT reading its contents and without creating any baseline. The
  file stays UNVERIFIED and cannot be verified until a trusted baseline is
  explicitly authorized. This is an intentional mode, not an error.
* "Discover Folder…" lists the ordinary files under a folder (recursively, never
  following links, junctions or reparse points) in a preview table. Discovery
  only lists files: nothing is read, hashed, registered or stored. A discovered
  file can then be registered, one at a time, with the same authorized workflows
  as any other file.
* "Create Baseline…" (in the registered-file list) is the only way to add a
  baseline to a registration that has none. It needs explicit authorization,
  hashes the file, and only after a successful hash adds the baseline to the
  existing registration. An existing baseline is never replaced.
* "Verify Against Baseline" hashes a registered file and compares the digest
  with its stored baseline. The attempt is recorded in the insert-only
  verification history: a run and its target are saved BEFORE the file is read,
  and the result afterwards. A result that could not be saved is never reported
  as saved. A stored result is a historical record of that moment, not proof of
  the file's current state. Verification never changes a baseline.
* The registered-file list shows every registered file with its stored history:
  the latest attempt and the last definitive verification, each with its time.
  "Verify This File" verifies the chosen row through the same path.
* "Verify Selected" and "Verify All Registered Files" verify several registered
  files in ONE multi-file run (the same implementation for both). Only files with
  a trusted baseline are eligible; the others are skipped with their reason, and a
  baseline is never created. The run and every eligible target are recorded (with
  each registration and baseline re-read) before any file is read; the files are
  then hashed one after another, and each result is saved on its own, so saved
  results survive a cancellation or a later failure.

Selected files are only ever opened read-only.
"""

from __future__ import annotations

import os
import stat
import threading
from datetime import datetime
from pathlib import Path

from PySide6.QtCore import QEvent, QObject, QSize, Qt, QThread, QTimer, Signal, Slot
from PySide6.QtGui import QAction, QActionGroup, QGuiApplication, QKeySequence, QShortcut
from PySide6.QtWidgets import (
    QComboBox,
    QFileDialog,
    QGridLayout,
    QHBoxLayout,
    QLabel,
    QLineEdit,
    QMainWindow,
    QMessageBox,
    QProgressBar,
    QPushButton,
    QStackedWidget,
    QVBoxLayout,
    QWidget,
)

from . import __version__
from . import autobackup, backup, restore, retention
from .activity import (
    CATEGORY_BACKUP,
    CATEGORY_RETENTION,
    EV_BACKUP_DELETED,
    EV_CLEANUP_FINISHED,
    EV_AUTOMATIC_SKIPPED,
    CATEGORY_BASELINE,
    CATEGORY_ERROR,
    CATEGORY_REGISTRATION,
    EV_BACKUP_CANCELLED,
    EV_BACKUP_CREATED,
    EV_BACKUP_FAILED,
    EV_BACKUP_INVALID,
    EV_BACKUP_VALIDATED,
    EV_BASELINE_FAILED,
    EV_BATCH_FINISHED,
    EV_FILE_UNREADABLE,
    EV_REGISTRATION_FAILED,
    OUTCOME_CANCELLED,
    OUTCOME_COMPLETED,
    OUTCOME_FAILED,
    OUTCOME_NOT_CONFIRMED,
    NewActivity,
)
from .activity_view import ActivityView
from .backup_view import BackupView
from .cleanup_dialog import CleanupPreviewDialog
from .restore_dialog import RestorePreviewDialog
from .batch import FAILED_OUTCOMES, BatchRegistrar, BatchSummary, FileOutcome
from .dbcommands import (
    AddInitialBaseline,
    AddRegistration,
    AddRegistrationWithoutBaseline,
    BeginMultiVerification,
    BeginVerification,
    CreateBackup,
    EndVerification,
    ErrorKind,
    GetByPath,
    ListRegistered,
    ListRuns,
    GetRecordSummary,
    LoadList,
    RecordActivity,
    RecordActivityOnce,
    RecordResult,
    Reply,
    Settle,
    without_nothing_recorded,
)
from .dashboard import DashboardView
from .dbthread import DbState, as_database
from .discovery import DiscoveryResult
from .discovery_view import NOT_REGISTERED, DiscoveredFileTable, DiscoveryWorker
from .file_list import STATUS_FILTERS, RegisteredFileTable, format_utc
from .history_view import VerificationHistoryView
from .settings import START_FILES, SettingsStore
from .settings_view import SettingsView
from .hashing import HashingCancelled, HashingError, HashResult, hash_file
from .multi_verify import RunSummary, VerificationRunner
from .ui.icons import bind_icon
from .ui.icons import pixmap as icon_pixmap
from .ui.theme import ThemeManager, ThemeMode
from .ui import tokens as ui_tokens
from .details_panel import MODE_REVIEW, MODE_SELECTED, FileFacts, FilePanel
from .ui.widgets import (
    AdaptiveRow,
    Card,
    CheckBox,
    DigestBox,
    EmptyState,
    FlowLayout,
    IconLabel,
    InfoBar,
    NavRail,
    OperationBar,
    PageHeader,
    SelectionBar,
    WrapText,
    repolish,
)
from .storage import (
    END_ABORTED,
    END_CANCELLED,
    OUTCOME_INCOMPLETE,
    REASON_RESULT_NOT_SAVED,
    RegisteredFile,
    SCHEMA_VERSION,
    SKIP_NO_BASELINE,
    SKIP_NOT_REGISTERED,
    SkippedTarget,
    StoredResult,
    VerificationRun,
    path_key,
)
from .verification import CHANGED, can_verify, compare_with_baseline, failure_result

AGE_REFRESH_MS = 60_000  # relative ages ("3 minutes ago") are re-read from the clock this often
_DOCK_BELOW = 1000  # page width (px) under which the file panel moves from beside the list to below it
_PANEL_WIDTH = 340

_INFO_ROWS = (
    "File name",
    "Location",
    "Size",
    "Last modified",
    "Registration",
    "Baseline SHA-256",
    "Integrity status",
)

_MODE_HASH, _MODE_REGISTER, _MODE_VERIFY, _MODE_BASELINE = "hash", "register", "verify", "baseline"
_MODE_SCAN = "scan"
_MODE_BACKUP = "backup"
_MODE_BATCH = "batch"


def _now() -> str:
    return datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def _sentence(message: str) -> str:
    """Make sure a message ends with a full stop, so another sentence can follow it."""
    message = message.rstrip()
    return message if message.endswith((".", "!", "?")) else message + "."


def _plural(count: int, singular: str, plural: str | None = None) -> str:
    return f"{count:,} {singular if count == 1 else (plural or singular + 's')}"


def _scan_summary(result: DiscoveryResult) -> str:
    """One clear, honest sentence-set about what a scan found (and did not)."""
    if result.error:
        return f"Discovery could not start: {_sentence(result.error)}"
    files = _plural(len(result.files), "file")
    folders = _plural(result.folders_scanned, "folder")
    if result.cancelled:
        text = f"Scan cancelled, so the results are incomplete: {files} found in {folders} before it stopped."
    elif result.files:
        text = f"Found {files} in {folders}."
    else:
        text = f"No files were found in this folder ({folders} scanned)."
    if result.skipped:
        text += (
            f" {_plural(len(result.skipped), 'entry', 'entries')} skipped; each is listed with its reason."
        )
    if result.hidden_skipped:
        text += (
            f" {_plural(result.hidden_skipped, 'hidden entry', 'hidden entries')} not included "
            "(tick “Include hidden files” and scan again to see them)."
        )
    return text


def format_size(size: int) -> str:
    """Return a human-readable size, e.g. ``1.5 MiB (1,572,864 bytes)``."""
    if size < 1024:
        return f"{size:,} bytes"
    value = float(size)
    for unit in ("KiB", "MiB", "GiB", "TiB"):
        value /= 1024
        if value < 1024 or unit == "TiB":
            return f"{value:.2f} {unit} ({size:,} bytes)"
    raise AssertionError("unreachable")


class PageStack(QStackedWidget):
    """The page area. It keeps the small part of the QTabWidget interface the window and the tests use."""

    def __init__(self) -> None:
        super().__init__()
        self._titles: list[str] = []

    def addTab(self, page: QWidget, title: str) -> int:  # noqa: N802 (Qt naming)
        self._titles.append(title)
        return self.addWidget(page)

    def tabText(self, index: int) -> str:  # noqa: N802 (Qt naming)
        return self._titles[index]


# What each page says about itself in the page header (the breadcrumb is always "Library").
PAGE_DASHBOARD, PAGE_FILES, PAGE_DISCOVERY, PAGE_HISTORY, PAGE_ACTIVITY, PAGE_BACKUP, PAGE_SETTINGS = range(7)  # the position of each page, in the rail and the stack
_PAGES = (
    ("Dashboard", "layout-dashboard",
     "What is recorded about your registered files. A summary of the past, not a check made now."),
    ("Registered files", "files",
     "Every file Hash-Helper has registered, with what was last recorded about it."),
    ("Folder discovery", "folder-plus",
     "List the files in a folder, then choose which to register. Nothing is read or stored until you authorize it."),
    ("Verification history", "rotate-ccw-clock",
     "A read-only record of every verification run, as it was recorded at the time."),
    ("Activity", "activity",
     "A record of significant operations and how they ended. Viewing it changes nothing."),
    ("Backup", "archive",
     "Copies of the Hash-Helper database, and the safety copies made before upgrades. Backups never touch your files."),
    ("Settings", "settings",
     "Everyday preferences. Changes apply immediately and never touch your files or what is recorded about them."),
)


class HashWorker(QObject):
    """Hashes one file on a background thread so the window stays responsive."""

    progress = Signal(int, int)  # bytes_read, total_bytes
    succeeded = Signal(object)  # HashResult
    failed = Signal(str, str)  # user-readable message, HashingError.reason
    cancelled = Signal()

    def __init__(self, path: str) -> None:
        super().__init__()
        self._path = path
        self._cancel_requested = False

    def request_cancel(self) -> None:
        # A plain bool write is safe: the worker thread only ever reads it.
        self._cancel_requested = True

    @property
    def cancel_requested(self) -> bool:
        return self._cancel_requested

    @Slot()
    def run(self) -> None:
        try:
            result = hash_file(
                self._path,
                progress_callback=self.progress.emit,
                cancel_check=lambda: self._cancel_requested,
            )
        except HashingCancelled:
            self.cancelled.emit()
        except HashingError as exc:
            self.failed.emit(str(exc), exc.reason)
        except Exception as exc:  # never let a worker error crash the app
            self.failed.emit(f"Unexpected error: {exc}", "unexpected")
        else:
            self.succeeded.emit(result)


class MainWindow(QMainWindow):
    _backupProgress = Signal(int, int)  # (done, total) pages; emitted from the database thread, delivered on the UI thread
    _autoAssessed = Signal(object)  # autobackup.Assessment; emitted from the start-up check's thread
    _cleanupProgress = Signal(str, int, int)  # a running cleanup's stage, done, total (emitted from its thread)
    _cleanupDeleted = Signal(object)  # retention.DeletedBackup: one backup is gone
    _cleanupDone = Signal(object)  # retention.CleanupResult

    def __init__(
        self,
        store=None,
        storage_problem: str | None = None,
        theme: ThemeManager | None = None,
        *,
        database=None,
        settings_store: SettingsStore | None = None,
        startup_outcome: restore.RestoreOutcome | None = None,
        startup_locks=None,
    ) -> None:
        """``database`` is the application's ``Database`` (the database thread). ``store`` is for tests and embedding:
        a ``Store`` given here is served inline, with the same commands and the same replies."""
        super().__init__()
        self._theme = theme
        # Preferences: read once by the caller. A window built without a store keeps defaults for the session and writes nothing.
        self._settings_store = settings_store if settings_store is not None else SettingsStore()
        self._has_settings_file = settings_store is not None
        self.setWindowTitle(f"Hash-Helper {__version__}")
        self.setMinimumWidth(820)
        self.resize(1280, 820)  # the navigation rail takes 224 px of it

        self._db = as_database(database if database is not None else store, parent=self)
        self._db_ops = 0  # window-level database operations whose replies have not arrived: the window is busy
        self._list_generation = 0  # the newest list refresh wins; an older reply is dropped
        self._list_loaded = False
        self._close_pending = False  # the window is waiting for the database thread before it closes
        self._db_stopped = self._db is None or self._db.state is DbState.STOPPED
        if self._db is not None:
            self._db.stopped.connect(self._on_db_stopped)
            self._db.shutdownWarning.connect(self._on_db_warning)
            self._db.failed.connect(self._on_db_failed)
        self._storage_problem = storage_problem
        self._selected_path: str | None = None
        self._mode = _MODE_HASH
        self._verify_record: RegisteredFile | None = None
        self._verify_run: VerificationRun | None = None  # started and recorded; not yet ended
        self._baseline_record: RegisteredFile | None = None
        self._closing = False
        self._thread: QThread | None = None
        self._worker: HashWorker | DiscoveryWorker | None = None
        self._batch: BatchRegistrar | None = None
        self._verifier: VerificationRunner | None = None  # a running multi-file verification
        self._multi_skipped = ""

        self._select_button = QPushButton("Select File…")
        self._select_button.clicked.connect(self.choose_file)
        self._discover_button = QPushButton("Discover Folder…")
        self._discover_button.clicked.connect(self.choose_folder)
        self._hash_button = QPushButton("Calculate SHA-256")
        self._hash_button.clicked.connect(self.calculate_hash)
        self._register_button = QPushButton("Register and Create Baseline…")
        self._register_button.clicked.connect(self.register_selected)
        self._register_nobaseline_button = QPushButton("Register Without Baseline…")
        self._register_nobaseline_button.clicked.connect(self.register_without_baseline)
        self._verify_button = QPushButton("Verify Against Baseline")
        self._verify_button.clicked.connect(self.verify_selected)
        self._cancel_button = QPushButton("Cancel")
        self._cancel_button.clicked.connect(self._cancel_hashing)

        buttons = FlowLayout()  # the review actions; Cancel is in the operation bar, which every page shows
        for button in (self._hash_button, self._verify_button, self._register_button, self._register_nobaseline_button):
            buttons.addWidget(button)

        self._values: dict[str, WrapText] = {}
        info = QGridLayout()
        info.setContentsMargins(0, 0, 0, 0)
        info.setHorizontalSpacing(12)
        info.setVerticalSpacing(5)
        for row, name in enumerate(_INFO_ROWS):
            caption = QLabel(f"{name}:")
            caption.setProperty("role", "hint")
            value = WrapText("—")  # wraps anywhere: a path or a hash has no spaces to break at
            value.setProperty("plain", True)
            value.setAccessibleName(name)
            info.addWidget(caption, row, 0, Qt.AlignmentFlag.AlignTop)
            info.addWidget(value, row, 1)
            self._values[name] = value
        info.setColumnStretch(1, 1)

        self._progress = QProgressBar()
        self._progress.setRange(0, 100)
        self._progress.setTextVisible(False)  # the status line says which file; the bar shows how far
        self._progress.setVisible(False)

        self._status = QLabel(self._startup_message())
        self._status.setWordWrap(True)
        self._status.setProperty("role", "secondary")

        self._digest = DigestBox()  # monospaced, and wrapped so all 64 characters are readable
        self._digest.setPlaceholderText("SHA-256 digest will appear here")
        self._digest.setAccessibleName("SHA-256 digest")
        self._copy_button = QPushButton("Copy Hash")
        self._copy_button.clicked.connect(self.copy_hash)

        note = QLabel(
            "Files are only ever read, never modified. Calculating a hash stores nothing. "
            "Registering a file records it, with its initial SHA-256 baseline, only after "
            "you explicitly authorize it."
        )
        note.setWordWrap(True)
        note.setProperty("role", "hint")
        repolish(note)

        self._list = RegisteredFileTable()
        self._list.setMinimumHeight(150)
        self._list.itemSelectionChanged.connect(self._on_list_selection_changed)
        self._list_note = EmptyState(compact=True, icon="folder-plus")  # empty library, no match, history problem
        self._list_history_problem = False
        self._list_search = QLineEdit()
        self._list_search.setPlaceholderText("Search file name or path…")
        self._list_search.setClearButtonEnabled(True)
        self._search_action = QAction(self)
        bind_icon(self._search_action, "search", "text_muted", 16)
        self._list_search.addAction(self._search_action, QLineEdit.ActionPosition.LeadingPosition)
        self._list_search.setAccessibleName("Search registered files")
        self._list_search.setToolTip(
            "Shows only files whose name or path contains every word you type (Ctrl+F to jump here, "
            "Esc to clear). Searching only changes what the list shows: Verify All still covers every "
            "registered file."
        )
        self._list_status_filter = QComboBox()
        self._list_status_filter.setAccessibleName("Filter registered files by stored status")
        for label, mask in STATUS_FILTERS:
            self._list_status_filter.addItem(label, mask)
        self._list_status_filter.setToolTip(
            "Filters by what is STORED about each file (its last definitive result or its latest attempt), "
            "not by its current state. It never changes which files Verify All covers."
        )
        self._list_count = QLabel()
        self._list_filter_timer = QTimer(self)
        self._list_filter_timer.setSingleShot(True)
        self._list_filter_timer.setInterval(150)  # wait for a pause in typing before filtering a large list
        self._list_filter_timer.timeout.connect(self._apply_list_filter)
        self._list_search.textChanged.connect(lambda _text: self._list_filter_timer.start())
        self._list_status_filter.currentIndexChanged.connect(lambda _index: self._apply_list_filter())
        filter_row = QHBoxLayout()
        filter_row.addWidget(self._list_search, 1)
        filter_row.addWidget(self._list_status_filter)
        filter_row.addWidget(self._list_count)
        self._list_filter_bar = QWidget()
        self._list_filter_bar.setLayout(filter_row)
        filter_row.setContentsMargins(0, 0, 0, 0)
        self.setTabOrder(self._list_search, self._list_status_filter)
        self.setTabOrder(self._list_status_filter, self._list)
        QShortcut(QKeySequence(QKeySequence.StandardKey.Find), self, activated=self._focus_list_search)
        clear_search = QShortcut(QKeySequence(Qt.Key.Key_Escape), self._list_search, activated=self._clear_list_search)
        clear_search.setContext(Qt.ShortcutContext.WidgetShortcut)
        self._list_verify_button = QPushButton("Verify This File")
        self._list_verify_button.setToolTip("Verifies the one selected file.")
        self._list_verify_button.clicked.connect(self.verify_list_selection)
        self._list_verify_selected_button = QPushButton("Verify Selected")
        self._list_verify_selected_button.setToolTip(
            "Verifies every selected file that has a trusted baseline, one after another, as one run."
        )
        self._list_verify_selected_button.clicked.connect(self.verify_selected_files)
        self._list_verify_all_button = QPushButton("Verify All Registered Files")
        self._list_verify_all_button.setToolTip(
            "Verifies every registered file that has a trusted baseline, one after another, as one run. "
            "Files without a baseline are skipped; none is ever created."
        )
        self._list_verify_all_button.clicked.connect(self.verify_all_registered)
        self._list_baseline_button = QPushButton("Create Baseline…")
        self._list_baseline_button.setToolTip(
            "Available for a selected file that was registered without a baseline."
        )
        self._list_baseline_button.clicked.connect(self.create_baseline_selected)
        self._list_refresh_button = QPushButton("Refresh List")
        self._list_refresh_button.setProperty("role", "ghost")
        self._list_refresh_button.clicked.connect(self.refresh_list)
        filter_row.addWidget(self._list_refresh_button)
        # The selection bar: it appears while rows are selected and holds the actions on the selection.
        self._list_selection_label = QLabel()
        self._list_clear_button = QPushButton("Clear")
        self._list_clear_button.setProperty("role", "ghost")
        self._list_clear_button.setToolTip("Unselects every row.")
        self._list_clear_button.clicked.connect(self._list.clearSelection)
        self._list_selection_bar = SelectionBar()
        self._list_selection_bar.row.addWidget(self._list_selection_label)
        self._list_selection_bar.row.addWidget(self._list_verify_selected_button)
        self._list_selection_bar.row.addWidget(self._list_baseline_button)
        self._list_selection_bar.row.addStretch(1)
        self._list_selection_bar.row.addWidget(self._list_clear_button)
        self._list_selection_bar.setVisible(False)
        list_hint = QLabel(
            "Every verification attempt is saved to the history. A stored result is a historical record of "
            "that moment, not proof of the file's current state: verify again to check it now."
        )
        list_hint.setWordWrap(True)
        list_hint.setProperty("role", "hint")
        repolish(list_hint)
        list_card = Card(padding=(0, 0, 0, 6))
        list_card.body.setSpacing(0)
        list_card.body.addWidget(self._list_note)
        list_card.body.addWidget(self._list, 1)
        main_column = QWidget()
        list_layout = QVBoxLayout(main_column)
        list_layout.setContentsMargins(0, 0, 0, 0)
        list_layout.setSpacing(10)
        list_layout.addWidget(self._list_filter_bar)
        list_layout.addWidget(self._list_selection_bar)
        list_layout.addWidget(list_card, 1)
        list_layout.addWidget(list_hint)

        # What is stored about the selected file, or the single-file review, beside the list (below it in a narrow window).
        review = QWidget()
        review_layout = QVBoxLayout(review)
        review_layout.setContentsMargins(0, 0, 0, 0)
        review_layout.setSpacing(10)
        review_layout.addLayout(info)
        review_layout.addWidget(self._digest)
        copy_row = QHBoxLayout()
        copy_row.setContentsMargins(0, 0, 0, 0)
        copy_row.addWidget(self._copy_button)
        copy_row.addStretch(1)
        review_layout.addLayout(copy_row)
        review_layout.addLayout(buttons)
        review_layout.addStretch(1)
        self._panel = FilePanel(review)
        self._panel.selected_view.actions.addWidget(self._list_verify_button)
        self._panel.modeChanged.connect(lambda _mode: self._refresh_details())
        list_box = AdaptiveRow(main_column, self._panel, threshold=_DOCK_BELOW, side_width=_PANEL_WIDTH)
        list_box.compactChanged.connect(self._on_dock_changed)
        self._list_row = list_box
        self._details_timer = QTimer(self)
        self._details_timer.setSingleShot(True)
        self._details_timer.setInterval(40)  # a run saves a result per file: refresh the panel once per burst
        self._details_timer.timeout.connect(self._refresh_details)
        self._last_selected_ids: tuple[int, ...] = ()
        self._age_timer = QTimer(self)
        self._age_timer.setInterval(AGE_REFRESH_MS)
        self._age_timer.timeout.connect(self.refresh_ages)
        self._age_timer.start()
        for signal in (self._list.model().dataChanged, self._list.model().modelReset, self._list.model().layoutChanged):
            signal.connect(lambda *_a: self._details_timer.start())

        self._discovery_table = DiscoveredFileTable()
        self._discovery_table.setMinimumHeight(150)
        self._discovery_table.itemSelectionChanged.connect(self._update_buttons)

        # The scan area: which folder, how the scan went (one concise line), and the one scan option.
        folder_icon = IconLabel(18)
        bind_icon(folder_icon, "folder", "text_muted", 18)
        self._discovery_path = WrapText("", min_lines=1)  # wraps anywhere: a long path is never cut off
        self._discovery_path.setProperty("plain", True)
        self._discovery_path.setAccessibleName("Folder")
        self._discovery_summary = QLabel()
        self._discovery_summary.setWordWrap(True)
        self._discovery_summary.setProperty("role", "secondary")
        self._discovery_summary.setAccessibleName("Scan status")
        self._hidden_checkbox = CheckBox("Include hidden files")
        self._hidden_checkbox.setToolTip("Applies to the next scan. Hidden files are left out by default.")
        self._hidden_checkbox.setChecked(self._settings_store.settings.include_hidden)  # a per-scan override, never saved from here
        scan_card = Card(padding=(16, 12, 16, 12))
        scan_card.body.setSpacing(6)
        path_row = QHBoxLayout()
        path_row.setSpacing(8)
        path_row.addWidget(folder_icon, 0, Qt.AlignmentFlag.AlignTop)
        path_row.addWidget(self._discovery_path, 1)
        status_row = QHBoxLayout()
        status_row.setSpacing(16)
        status_row.addWidget(self._discovery_summary, 1)
        status_row.addWidget(self._hidden_checkbox, 0, Qt.AlignmentFlag.AlignTop)
        scan_card.body.addLayout(path_row)
        scan_card.body.addLayout(status_row)
        self._discovery_note = InfoBar(
            "Discovery only lists files: nothing is read, hashed, registered, or stored until you authorize it.",
            "info",
        )

        # The unified registration bar: the selection and the two ways to register it. One selected file goes through the
        # single-file review and authorization; two or more go through the batch authorization. Nothing registers on its own.
        self._select_all_button = QPushButton("Select all eligible")
        self._select_all_button.setToolTip("Selects every file that is not skipped and not already registered.")
        self._select_all_button.clicked.connect(self.select_all_discovered)
        self._clear_selection_button = QPushButton("Clear")
        self._clear_selection_button.clicked.connect(self.clear_discovery_selection)
        self._selection_label = QLabel()
        self._selection_label.setAccessibleName("Selection")
        self._register_without_baseline_button = QPushButton("Register without baselines…")
        self._register_without_baseline_button.clicked.connect(lambda: self.register_from_selection(False))
        self._register_with_baseline_button = QPushButton("Register with baselines…")
        self._register_with_baseline_button.clicked.connect(lambda: self.register_from_selection(True))
        self._registration_bar = SelectionBar()
        self._registration_bar.setAccessibleName("Registration")
        self._registration_bar.row.addWidget(self._selection_label)
        self._registration_bar.row.addWidget(self._select_all_button)
        self._registration_bar.row.addWidget(self._clear_selection_button)
        self._registration_bar.row.addStretch(1)
        self._registration_bar.row.addWidget(self._register_without_baseline_button)
        self._registration_bar.row.addWidget(self._register_with_baseline_button)
        discovery_card = Card(padding=(0, 0, 0, 6))
        discovery_card.body.setSpacing(0)
        discovery_card.body.addWidget(self._discovery_table, 1)
        results = QWidget()
        results_layout = QVBoxLayout(results)
        results_layout.setContentsMargins(0, 0, 0, 0)
        results_layout.setSpacing(10)
        results_layout.addWidget(self._registration_bar)
        results_layout.addWidget(discovery_card, 1)

        # What the page shows instead of the table before a scan, while scanning, and when there is nothing to list.
        self._discovery_state = EmptyState()
        self._discovery_state.actionClicked.connect(self.choose_folder)
        state_card = Card()
        state_card.body.addWidget(self._discovery_state, 1)
        self._discovery_pages = QStackedWidget()
        self._discovery_pages.addWidget(state_card)
        self._discovery_pages.addWidget(results)

        discovery_box = QWidget()
        discovery_layout = QVBoxLayout(discovery_box)
        discovery_layout.setContentsMargins(0, 0, 0, 0)
        discovery_layout.setSpacing(10)
        discovery_layout.addWidget(scan_card)
        discovery_layout.addWidget(self._discovery_note)
        discovery_layout.addWidget(self._discovery_pages, 1)
        self._discovery_box = discovery_box
        self._discovery_kind = ""
        self._show_discovery_state("initial")

        self._history_view = VerificationHistoryView(self._db)  # read-only: it never writes to the database
        self._dashboard = DashboardView()  # read-only: it shows what is recorded and starts nothing
        self._dashboard.showFiles.connect(self._show_files_page)
        self._dashboard.showHistory.connect(lambda: self._tabs.setCurrentIndex(PAGE_HISTORY))
        self._dashboard.discoverRequested.connect(self.choose_folder)
        self._latest_run_generation = 0
        if self._db is None:
            self._dashboard.set_unavailable()
        self._tabs = PageStack()
        self._tabs.addTab(self._dashboard, _PAGES[PAGE_DASHBOARD][0])
        self._tabs.addTab(list_box, _PAGES[PAGE_FILES][0])
        self._tabs.addTab(discovery_box, _PAGES[PAGE_DISCOVERY][0])
        self._tabs.addTab(self._history_view, _PAGES[PAGE_HISTORY][0])
        self._activity_view = ActivityView(self._db)  # read-only: it only reads the activity log
        self._activity_view.openRunRequested.connect(self._open_run_in_history)
        self._activity_unrecorded = 0  # best-effort entries of this session that could not be written
        self._tabs.addTab(self._activity_view, _PAGES[PAGE_ACTIVITY][0])
        database_path = self._settings_store.database_path
        self._backup_cancel: threading.Event | None = None  # set to cancel a running backup (also on shutdown)
        self._backup_view = BackupView(
            self._settings_store, Path(database_path).parent / backup.SAFETY_FOLDER_NAME if database_path else None
        )  # discovery and validation only read; making a backup goes through the database thread
        self._backup_view.backUpRequested.connect(self.back_up_now)
        self._backup_view.validated.connect(self._on_backup_validated)
        self._backup_view.busyChanged.connect(self._update_buttons)
        self._backup_view.validationCancelled.connect(
            lambda: self._status.setText("Validation cancelled. The backup was not changed.")
        )
        self._backupProgress.connect(self._on_backup_progress)
        # Retention: a previewed, confirmed, permanent cleanup of old backups, run on its own thread as the only instance.
        self._startup_locks = startup_locks  # this instance's presence lock (retention needs it to be the only instance)
        self._cleanup_thread: threading.Thread | None = None
        self._cleanup_cancel = threading.Event()
        self._cleanup_destination = ""
        self._close_after_cleanup = False
        self._cleanupProgress.connect(self._on_cleanup_progress)
        self._cleanupDeleted.connect(self._on_cleanup_deleted)
        self._cleanupDone.connect(self._on_cleanup_done)
        self._backup_view.cleanupRequested.connect(self._on_cleanup_requested)
        self._backup_automatic = False  # the backup now running (or last run) was made by the application, not asked for
        self._auto_cancel = threading.Event()  # stops the start-up check when the window closes
        self._auto_started = False  # the check is made once per start
        self._auto_assessment: autobackup.Assessment | None = None
        self._auto_destination: str | None = None  # the destination the assessment was about
        self._auto_notice: tuple[str, str] | None = None  # (level, text): what this session's attempt did
        self._autoAssessed.connect(self._on_auto_assessed)
        # Restore: requested here, applied at the NEXT start (before any window). What this start found is shown on the page.
        self._data_dir = Path(database_path).parent if database_path else None
        self._restore_outcome = startup_outcome
        self._backup_view.restoreRequested.connect(self._on_restore_requested)
        self._backup_view.cancelRequestRequested.connect(self._on_cancel_restore_request)
        self._backup_view.dismissRequested.connect(self._on_dismiss_restore)
        self._backup_view.retryRequested.connect(self._on_retry_restore)
        self._tabs.addTab(self._backup_view, _PAGES[PAGE_BACKUP][0])
        self._settings_view = SettingsView(self._settings_store)  # never issues a database command
        self._settings_view.changed.connect(self._on_settings_changed)
        self._tabs.addTab(self._settings_view, _PAGES[PAGE_SETTINGS][0])
        self._tabs.currentChanged.connect(self._on_tab_changed)

        self._rail = NavRail()
        for title, icon, _subtitle in _PAGES:
            self._rail.add_page(title, icon)
        self._rail.pageSelected.connect(self._tabs.setCurrentIndex)
        self._header = PageHeader()
        self._header.add_action(self._select_button)
        self._header.add_action(self._discover_button)
        self._header.add_action(self._list_verify_all_button)  # the Registered files page's one primary action
        self._opbar = OperationBar(self._status, self._progress, self._cancel_button)

        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(24, 16, 19, 12)
        layout.setSpacing(10)
        layout.addWidget(self._header)
        layout.addWidget(self._opbar)
        if storage_problem:
            layout.addWidget(InfoBar(f"Registration is unavailable: {storage_problem}", "error"))
        layout.addWidget(self._tabs, 1)
        layout.addWidget(note)

        central = QWidget()
        root = QHBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(0)
        root.addWidget(self._rail)
        root.addWidget(content, 1)
        self.setCentralWidget(central)
        # Re-state the list's keyboard order now that every widget has its final parent (re-parenting rewrites the chain).
        self.setTabOrder(self._list_search, self._list_status_filter)
        self.setTabOrder(self._list_status_filter, self._list)
        self._decorate()
        start = PAGE_FILES if self._settings_store.settings.start_page == START_FILES else PAGE_DASHBOARD  # never Settings
        if self._theme is not None and self._has_settings_file:  # a window without a store leaves the theme as the caller set it
            saved_mode = ThemeMode(self._settings_store.settings.theme)
            if self._theme.mode is not saved_mode:
                self._theme.set_mode(saved_mode)
            self._sync_theme_menu()
        self._tabs.setCurrentIndex(start)
        self._on_tab_changed(start)
        self._update_buttons()
        self.refresh_list()
        self._show_restore_status()
        self._record_restore_outcome()
        self._refresh_auto_status()
        QTimer.singleShot(0, self._begin_auto_backup)  # once the window is up; never part of building it

    def _decorate(self) -> None:
        """Button roles and icons, the tab icons, and (when a theme engine is present) the View > Theme menu."""
        primary = (self._list_verify_all_button, self._register_with_baseline_button)
        for button in primary:
            button.setProperty("role", "primary")  # at most one primary action per tab
            repolish(button)
        icons = (
            (self._select_button, "files"),
            (self._discover_button, "folder-plus"),
            (self._verify_button, "play"),
            (self._register_button, "shield-check"),
            (self._cancel_button, "x"),
            (self._copy_button, "copy"),
            (self._list_verify_button, "play"),
            (self._list_verify_selected_button, "play"),
            (self._list_verify_all_button, "play"),
            (self._list_baseline_button, "shield-check"),
            (self._list_refresh_button, "refresh-cw"),
            (self._register_with_baseline_button, "shield-check"),
        )
        for button, name in icons:
            bind_icon(button, name, "accent_text" if button in primary else "text", 16)
            button.setIconSize(QSize(16, 16))
        if self._theme is not None:
            self._build_menus()

    def _build_menus(self) -> None:
        view = self.menuBar().addMenu("&View")
        theme_menu = view.addMenu("&Theme")
        group = QActionGroup(self)
        group.setExclusive(True)
        for label, mode in (("&System", ThemeMode.SYSTEM), ("&Light", ThemeMode.LIGHT), ("&Dark", ThemeMode.DARK)):
            action = theme_menu.addAction(label)
            action.setCheckable(True)
            action.setChecked(self._theme.mode is mode)
            action.setData(mode.value)
            action.triggered.connect(lambda _checked=False, m=mode: self._choose_theme(m))
            group.addAction(action)
        theme_menu.setToolTipsVisible(True)
        self._theme_actions = group

    def _choose_theme(self, mode: ThemeMode) -> None:
        """The View > Theme menu goes through the same preference as the Settings page."""
        self._theme.set_mode(mode)
        self._settings_store.update(theme=mode.value)
        self._settings_view.refresh()

    def _sync_theme_menu(self) -> None:
        for action in self._theme_actions.actions():
            action.setChecked(action.data() == self._theme.mode.value)

    def _on_settings_changed(self, settings) -> None:
        """A preference was changed on the Settings page: apply it now. (The start page applies at the next start.)"""
        if self._theme is not None and self._theme.mode.value != settings.theme:
            self._theme.set_mode(ThemeMode(settings.theme))
            self._sync_theme_menu()
        if self._hidden_checkbox.isEnabled() and self._hidden_checkbox.isChecked() != settings.include_hidden:
            self._hidden_checkbox.setChecked(settings.include_hidden)  # the new default is the box's state until a scan overrides it
        self._refresh_auto_status()  # a new interval or switch is shown now; it is acted on at the next start

    @Slot(int, int, str)
    def _on_scan_progress(self, files: int, folders: int, current: str) -> None:
        self._discovery_state.setText(f"Looking in: {current}")  # the panel says where; the card says how much
        self._discovery_summary.setText(f"Scanning… {files:,} file(s) in {folders:,} folder(s) so far.")

    def _show_discovery_state(self, kind: str, *, text: str = "") -> None:
        """Show what the page has to say when there is no table: ``initial``, ``scanning``, ``empty``, ``cancelled`` or
        ``failed``. (``results`` shows the table.) Every state says only what is true: a scan that did not finish is never
        presented as a completed one, and none of them has registered or stored anything."""
        self._discovery_kind = kind
        states = {
            "initial": ("folder-search", "Choose a folder to discover",
                        "Hash-Helper lists the files in a folder and its subfolders so you can choose which to register. "
                        "Nothing is read, hashed, or stored.", "Discover Folder…"),
            "scanning": ("folder-search", "Scanning…", text or "Listing files…", None),
            "empty": ("folder", "Nothing to register here", text, "Choose another folder…"),
            "cancelled": ("x", "Scan cancelled", text, "Choose another folder…"),
            "failed": ("triangle-exclamation-point", "The scan could not finish", text, "Choose another folder…"),
        }
        icon, title, body, action = states[kind]
        self._discovery_state.set_icon(icon)
        self._discovery_state.set_title(title)
        self._discovery_state.setText(body)
        self._discovery_state.set_action(action, "folder-plus" if action else None)
        self._discovery_pages.setCurrentIndex(0)
        if kind == "initial":
            self._discovery_path.setText("No folder chosen yet")
            self._discovery_summary.setText("Nothing has been scanned.")

    @Slot(object)
    def _on_scan_done(self, result: DiscoveryResult) -> None:
        self._finish_worker()
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        if self._closing:
            return
        if self._db is not None:
            self._db_call(ListRegistered(), lambda reply: self._show_scan(result, reply))
        else:
            self._show_scan(result, None)

    def _show_scan(self, result: DiscoveryResult, reply: Reply | None) -> None:
        registered = {}
        if reply is not None and reply.ok:  # if it could not be read the preview still works; files show as not registered
            registered = {path_key(r.path): r for r in reply.value}
        self._discovery_table.show_result(result, registered)
        # Three places, three jobs. The scan card gives the FACTS of the scan (counts, what was skipped, the error), the global
        # line says what state the application is in and what to do next, and a state panel explains what it means.
        self._discovery_summary.setText(_scan_summary(result))
        if result.error:
            self._status.setText("Scan failed. Nothing was read or stored.")
            self._show_discovery_state("failed", text="Check the folder and try again, or choose a different one.")
        elif not result.files and not result.skipped:
            if result.cancelled:
                self._status.setText("Scan cancelled. Nothing was registered or stored.")
                self._show_discovery_state("cancelled", text="It was stopped before any file was found. Choose a folder to scan again.")
            else:
                self._status.setText("Scan finished. There are no files to list.")
                hidden = (
                    " Hidden entries were left out: tick “Include hidden files” and scan again to see them."
                    if result.hidden_skipped else ""
                )
                self._show_discovery_state("empty", text="This folder has no ordinary files to register." + hidden)
        else:  # a (possibly partial or all-skipped) list: the table, with the card saying how complete it is
            self._status.setText(
                "Scan cancelled. Nothing was registered or stored; the list is incomplete." if result.cancelled
                else "Scan finished. Select the files to register; nothing is registered until you authorize it."
            )
            self._discovery_kind = "results"
            self._discovery_pages.setCurrentIndex(1)
        self._update_buttons()

    @Slot(str)
    def _on_scan_failed(self, message: str) -> None:
        self._finish_worker()
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        if self._closing:
            return
        self._discovery_summary.setText(f"Discovery failed: {_sentence(message)}")
        self._status.setText("Scan failed. Nothing was read or stored.")
        self._show_discovery_state("failed", text="Check the folder and try again, or choose a different one.")
        self._update_buttons()

    def _note_registered(self, record: RegisteredFile) -> None:
        """Keep the discovery preview in step with a registration or baseline change."""
        self._discovery_table.mark_registered(record.path, record)
        self._update_buttons()

    def _busy(self) -> bool:
        """True while any operation (hashing, a scan, or a batch) is running."""
        view = getattr(self, "_backup_view", None)
        return (
            self._thread is not None or self._batch is not None or self._verifier is not None or self._db_ops > 0
            or getattr(self, "_cleanup_thread", None) is not None or (view is not None and view.is_busy())
        )

    @property
    def _has_db(self) -> bool:
        """Is there a usable database? (None when storage could not be opened; unusable once the thread has failed.)"""
        return self._db is not None and self._db.state is not DbState.FAILED

    def _db_call(self, command, handler, *, must_run: bool = False, when_closing=None) -> None:
        """Submit a command; ``handler(reply)`` runs on the UI thread. The window counts as busy until the reply.

        The count drops BEFORE the handler runs, so a handler can start the next step (or the next command) at once;
        replies that arrive after the window began closing are discarded, except for ``must_run`` ones. A command that
        CREATES something which must be finished (a verification run) passes ``when_closing(reply)``, which then runs
        instead, so that it can be wound up.
        """
        self._db_ops += 1

        def done(reply: Reply) -> None:
            self._db_ops -= 1
            try:
                if not self._closing or must_run:
                    handler(reply)
                elif when_closing is not None:
                    when_closing(reply)
            finally:
                if not self._closing:
                    self._update_buttons()

        self._db.submit(command, done, must_run=must_run)
        if self._db_ops:
            self._update_buttons()  # disabled from the moment the command is queued, not when it is answered

    def _startup_message(self) -> str:
        message = "Select a file to review it."
        if self._db is not None and self._db.migrated_from is not None:
            message = (
                f"The local database was upgraded from schema version {self._db.migrated_from} "
                f"to {SCHEMA_VERSION}. No registrations or baselines were changed. " + message
            )
        return message

    # -- actions -----------------------------------------------------------

    def choose_file(self) -> None:
        """Show the native file dialog and select (review) the chosen file."""
        path, _ = QFileDialog.getOpenFileName(self, "Select a file")
        if path:  # empty string means the user cancelled
            self._tabs.setCurrentIndex(PAGE_FILES)  # the single-file card lives on the Registered files page
            self.select_path(path)

    def choose_folder(self) -> None:
        """Show the native folder dialog, then scan the chosen folder (read-only)."""
        path = QFileDialog.getExistingDirectory(self, "Select a folder to discover")
        if path:  # empty string means the user cancelled
            self.discover_folder(path)

    def discover_folder(self, path: str) -> None:
        """Start listing the files under ``path`` in the background. Nothing is read or stored."""
        if self._busy():
            return  # one operation at a time
        self._discovery_table.clear_result()
        self._discovery_path.setText(path)
        self._discovery_path.setToolTip(path)
        self._show_discovery_state("scanning")
        self._tabs.setCurrentWidget(self._discovery_box)
        self._mode = _MODE_SCAN
        self._worker = DiscoveryWorker(path, self._hidden_checkbox.isChecked())
        self._thread = QThread(self)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.progress.connect(self._on_scan_progress)
        self._worker.finished_scan.connect(self._on_scan_done)
        self._worker.failed.connect(self._on_scan_failed)
        self._discovery_summary.setText("Scanning…")
        self._status.setText("Scanning the folder. Use Cancel to stop; files are only listed, never read.")
        self._progress.setRange(0, 0)  # busy indicator: the total is unknown
        self._progress.setVisible(True)
        self._thread.start()
        self._update_buttons()

    def select_all_discovered(self) -> None:
        """Select every eligible discovered file (never skipped or already-registered ones)."""
        if self._busy():
            return
        self._discovery_table.select_all_eligible()
        self._update_buttons()

    def clear_discovery_selection(self) -> None:
        if self._busy():
            return
        self._discovery_table.clear_selection()
        self._update_buttons()

    def register_batch(self, with_baseline: bool) -> None:
        """Register all selected, eligible discovered files after ONE explicit authorization.

        Every file is re-checked, hashed (if requested) and saved on its own, so a
        problem with one file never affects the others.
        """
        if self._busy() or self._db is None:
            return
        files = self._discovery_table.selected_eligible_files()
        if not files:
            self._status.setText("Select at least one eligible file in the discovery list first.")
            return
        if not self._confirm_batch(with_baseline, len(files)):
            self._status.setText("Batch registration cancelled. Nothing was recorded.")
            return
        self._start_batch(files, with_baseline)

    def _confirm_batch(self, with_baseline: bool, count: int) -> bool:
        """Explicit authorization for a batch. The default (and Escape/close) answer is Cancel."""
        files = f"{count} file" if count == 1 else f"{count} files"
        common = (
            "Each file is checked again just before it is processed and is saved on its own. A file "
            "that is already registered, missing, unreadable, or that changes while being read is "
            "skipped or reported, and files saved earlier stay registered. Existing registrations and "
            "baselines are never changed or replaced, and the files themselves are never modified.\n\n"
            "You can cancel at any time: no new files will start, the file being read stops at its next "
            "read boundary (at most 1 MiB later) and is not registered, and files already registered "
            "stay registered."
        )
        if with_baseline:
            return self._ask_authorization(
                "Authorize batch registration with baselines",
                f"Register {files} and create their initial SHA-256 baselines?\n\n"
                "Mode: registration WITH baselines.",
                "Each file will be read in full to calculate its SHA-256, and that hash will be recorded "
                "as its trusted baseline, the reference for all future verification.\n\n" + common,
                "Register with Baselines",
            )
        return self._ask_authorization(
            "Authorize batch registration without baselines",
            f"Register {files} WITHOUT baselines?\n\nMode: registration WITHOUT baselines.",
            "File contents will not be read and no trusted baselines will be created. The files will show "
            "as UNVERIFIED and cannot be verified until a trusted baseline is explicitly authorized.\n\n"
            + common,
            "Register Without Baselines",
        )

    def _start_batch(self, files, with_baseline: bool) -> None:
        paths = [f.path for f in files]
        for path in paths:
            self._discovery_table.set_batch_outcome(path, "Queued")
        self._mode = _MODE_BATCH
        self._batch = BatchRegistrar(
            self._db, paths, with_baseline, make_worker=lambda path: HashWorker(path), parent=self
        )
        self._batch.progress.connect(self._on_batch_progress)
        self._batch.file_finished.connect(self._on_batch_file)
        self._batch.finished.connect(self._on_batch_done)
        self._progress.setRange(0, len(paths))
        self._progress.setValue(0)
        self._progress.setVisible(True)
        mode = "with baselines" if with_baseline else "without baselines"
        self._discovery_summary.setText(f"Registering {len(paths)} files {mode}…")
        self._status.setText(f"Batch registration started ({mode}). Each file is saved on its own.")
        self._batch.start()
        self._update_buttons()

    @Slot(int, int, str, int, int, int)
    def _on_batch_progress(self, done: int, total: int, current: str, registered: int, skipped: int, failed: int) -> None:
        if self._closing:
            return
        self._progress.setMaximum(total)
        self._progress.setValue(done)
        where = f"Now processing: {current}." if current else "Last file finished."
        self._discovery_summary.setText(
            f"Completed {done} of {total} files. {where} "
            f"{registered} registered, {skipped} skipped, {failed} failed."
        )

    @Slot(object)
    def _on_batch_file(self, outcome: FileOutcome) -> None:
        if self._closing:
            return
        self._discovery_table.set_batch_outcome(outcome.path, outcome.outcome, outcome.detail)
        if outcome.record is not None:
            self._discovery_table.mark_registered(outcome.path, outcome.record)
        if outcome.outcome in FAILED_OUTCOMES:  # a registration that did not happen (successes are logged with their save)
            unconfirmed = "could not be confirmed" in outcome.detail
            self._record_activity(
                CATEGORY_REGISTRATION, EV_REGISTRATION_FAILED, OUTCOME_NOT_CONFIRMED if unconfirmed else OUTCOME_FAILED,
                f"{os.path.basename(outcome.path)}: {outcome.outcome}. {outcome.detail}".strip(), path=outcome.path,
            )

    @Slot(object)
    def _on_batch_done(self, summary: BatchSummary) -> None:
        batch, self._batch = self._batch, None
        if batch is not None:
            batch.deleteLater()
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        if self._closing:
            return
        for outcome in summary.outcomes:  # includes files that were never started
            self._discovery_table.set_batch_outcome(outcome.path, outcome.outcome, outcome.detail)
        self.refresh_list()
        text = summary.text()
        self._record_activity(
            CATEGORY_REGISTRATION, EV_BATCH_FINISHED, OUTCOME_CANCELLED if summary.cancelled else OUTCOME_COMPLETED, text,
        )
        if summary.cancelled:
            text += " Files already registered stay registered; the rest were left untouched."
        self._discovery_summary.setText(text)
        self._status.setText(text)
        self._update_buttons()

    def register_from_selection(self, with_baseline: bool) -> None:
        """The registration bar's two actions. One eligible file selected: the single-file review and authorization. Two or
        more: the batch authorization. Nothing is registered here; both flows ask first."""
        if self._busy() or self._db is None:
            return
        files = self._discovery_table.selected_eligible_files()
        if len(files) == 1:
            self.register_discovered(with_baseline)
        else:
            self.register_batch(with_baseline)

    def register_discovered(self, with_baseline: bool) -> None:
        """Register the one selected discovered file through the existing authorized single-file workflows."""
        if self._busy() or self._db is None:
            return
        files = self._discovery_table.selected_eligible_files()
        if len(files) > 1:
            self._status.setText("Select one file for this action, or use the registration bar to register several.")
            return
        if not files:
            if self._discovery_table.selected_file() is None:
                self._status.setText("Select a discovered file in the list first.")
            else:
                self._status.setText("This file is already registered. Nothing was changed.")
            return
        entry = files[0]
        if not self.select_path(entry.path):  # e.g. the file vanished since the scan; explains why
            return
        if with_baseline:
            self.register_selected()
        else:
            self.register_without_baseline()

    def select_path(self, path: str, *, allow_unavailable: bool = False) -> bool:
        """Show the file's details for review. Nothing is hashed or stored.

        ``allow_unavailable`` keeps the path selected even if it cannot be read
        right now, so a registered file that has gone missing can still be
        verified (and reported as MISSING).
        """
        if self._busy():
            return False  # one operation at a time
        self._clear_result()
        self._selected_path = None
        ok = self._show_file_info(path)
        if ok or allow_unavailable:
            self._selected_path = path
            self._panel.set_review_available(True)
            self._panel.set_mode(MODE_REVIEW)  # the file is shown in the panel's review page
            if self._panel.is_compact():
                self._panel.set_folded(False)
        if ok:
            self._status.setText("Review the file, then calculate its hash, register it, or verify it.")
        self._update_buttons()
        return ok

    def calculate_hash(self) -> None:
        """Informational hash only; nothing is registered or stored."""
        self._start(_MODE_HASH)

    def verify_selected(self) -> None:
        """Hash a registered file and compare it with its trusted baseline (read-only)."""
        if self._busy() or self._selected_path is None:
            return
        if self._db is None:
            self._status.setText("Verification is unavailable: local storage could not be opened.")
            return
        self._db_call(GetByPath(self._selected_path), self._verify_after_lookup)

    def _verify_after_lookup(self, reply: Reply) -> None:
        if not reply.ok:
            self._status.setText(f"Verification failed: {reply.error.message}")
            return
        record = reply.value
        if record is None:
            self._status.setText(
                "This file is not registered, so it cannot be verified. Registering it, and "
                "creating its trusted baseline, is a separate step that needs your authorization."
            )
            return
        if not can_verify(record):
            self._values["Registration"].setText(f"Registered on {record.registered_at} (UTC)")
            self._values["Integrity status"].setText(record.status)
            self._status.setText(
                "This file has no trusted baseline, so it cannot be verified. Verification requires "
                "an explicitly authorized trusted baseline; none has been created, and verifying "
                "never creates one. To authorize one, select the file in the registered-file list "
                "and choose “Create Baseline…”."
            )
            return
        self._db_call(
            BeginVerification(record.id, record.baseline_sha256 or ""),
            lambda reply: self._verify_after_begin(record, reply),
            when_closing=lambda reply: self._end_begun_run(reply.value if reply.ok else None),
        )

    def _verify_after_begin(self, record: RegisteredFile, reply: Reply) -> None:
        if not reply.ok:
            self.refresh_list()
            self._status.setText(
                f"Verification did not start: {_sentence(reply.error.message)} "
                "The file was not read, and no result was produced."
            )
            return
        self._verify_record = record
        self._verify_run = reply.value
        self._start(_MODE_VERIFY)

    def verify_list_selection(self) -> None:
        """Verify the file selected in the registered-file list (same path as the button above)."""
        if self._busy() or self._db is None:
            return
        record = self._list.selected_record()
        if record is None:
            self._status.setText("Select a registered file in the list first.")
            return
        self.select_path(record.path, allow_unavailable=True)
        self.verify_selected()

    # -- multi-file verification --------------------------------------------------------------------------

    def verify_selected_files(self) -> None:
        """Verify every selected registered file that has a trusted baseline, as one multi-file run."""
        if self._busy() or self._db is None:
            return
        records = self._list.selected_records()
        if not records:
            self._status.setText("Select one or more registered files in the list first.")
            return
        self._start_multi_verification([r.id for r in records])

    def verify_all_registered(self) -> None:
        """Verify every registered file that has a trusted baseline, as one multi-file run.

        The files are read from the database NOW, not taken from what the list shows, which may be stale.
        """
        if self._busy() or self._db is None:
            return
        self._db_call(ListRegistered(), self._verify_all_listed)

    def _verify_all_listed(self, reply: Reply) -> None:
        if not reply.ok:
            self._status.setText(f"Verification did not start: {_sentence(reply.error.message)} No file was read.")
            return
        ids = [r.id for r in reply.value]
        if not ids:
            self.refresh_list()
            self._status.setText("No files are registered, so there is nothing to verify.")
            return
        self._start_multi_verification(ids)

    @staticmethod
    def _skipped_text(skipped: tuple[SkippedTarget, ...]) -> str:
        """Why files were left out, with counts and (some of) their names."""
        if not skipped:
            return ""
        parts = []
        for reason, label in (
            (SKIP_NO_BASELINE, "with no trusted baseline (use “Create Baseline…” to authorize one)"),
            (SKIP_NOT_REGISTERED, "no longer registered"),
        ):
            group = [s for s in skipped if s.reason == reason]
            if group:
                names = [os.path.basename(s.path) if s.path else f"file #{s.file_id}" for s in group]
                shown = ", ".join(names[:5]) + (f" and {len(names) - 5} more" if len(names) > 5 else "")
                parts.append(f"{_plural(len(group), 'file')} {label}: {shown}")
        return "Skipped " + "; ".join(parts) + "."

    def _start_multi_verification(self, ids: list[int]) -> None:
        """Preflight and start. Registrations and baselines are re-read inside the start transaction."""
        self._db_call(
            BeginMultiVerification(tuple(ids)),
            lambda reply: self._multi_started(ids, reply),
            when_closing=lambda reply: self._end_begun_run(
                reply.value.targets[0].run if reply.ok and reply.value.run_id is not None else None
            ),
        )

    def _end_begun_run(self, run: VerificationRun | None) -> None:
        """The window began closing before a run's start was answered: that run exists in the database, nobody is going to
        verify it, so it is ended as cancelled (a must-run command: accepted, and waited for, during shutdown). A start that
        failed or created no run has nothing to end."""
        if run is not None and self._db is not None:
            self._db.submit(EndVerification(run, END_CANCELLED), None, must_run=True)

    def _multi_started(self, ids: list[int], reply: Reply) -> None:
        if not reply.ok:
            self.refresh_list()
            self._status.setText(
                f"Verification did not start: {_sentence(reply.error.message)} "
                "No file was read, and no result was produced."
            )
            return
        started = reply.value
        skipped = self._skipped_text(started.skipped)
        if started.run_id is None:
            self.refresh_list()
            self._status.setText(
                f"Verification did not start: none of the {_plural(len(ids), 'file')} can be verified. "
                f"{skipped} Nothing was read or recorded."
            )
            return
        self._multi_skipped = skipped
        self._list.set_pending(t.record.id for t in started.targets)  # shown as "in progress" until saved
        self._digest.clear()
        self._progress.setValue(0)
        self._values["Integrity status"].setText(f"Verifying {_plural(len(started.targets), 'file')}…")
        self._verifier = VerificationRunner(self._db, started, lambda path: HashWorker(path), parent=self)
        self._verifier.progress.connect(self._on_multi_progress)
        self._verifier.row_changed.connect(self._on_multi_row)
        self._verifier.finished.connect(self._on_multi_finished)
        self._status.setText(
            f"Verifying {_plural(len(started.targets), 'eligible file')} one after another"
            + (f"; {_plural(len(started.skipped), 'file')} skipped" if started.skipped else "")
            + f". {skipped} A trusted baseline is never created or changed."
        )
        self._progress.setVisible(True)
        self._update_buttons()
        self._verifier.start()

    @Slot(int, int, str)
    def _on_multi_progress(self, done: int, total: int, name: str) -> None:
        self._progress.setValue(100 if total == 0 else int(done * 100 / total))
        if name:
            self._status.setText(f"Verifying file {done + 1} of {total}: {name} …")

    @Slot(int, object)
    def _on_multi_row(self, file_id: int, history) -> None:
        """A result was committed: show that file's row from the DATABASE (read right after the commit, never from
        what was calculated). If the row could not be read the full refresh when the run finishes shows the stored state."""
        if self._closing:
            return
        self._list.update_history(file_id, history)

    @Slot(object)
    def _on_multi_finished(self, summary: RunSummary) -> None:
        verifier, self._verifier = self._verifier, None
        if verifier is not None:
            verifier.deleteLater()
        if self._closing:
            return
        self._list.set_pending(())
        self.refresh_list()  # the table is rebuilt from the database
        self._values["Integrity status"].setText(
            f"Run {summary.state}: {len(summary.saved)} of {summary.total} results saved"
        )
        text = summary.text()
        if self._multi_skipped:
            text += " " + self._multi_skipped
        self._status.setText(
            text + " Saved results are historical records of those moments, not proof of the files' current state."
        )
        self._multi_skipped = ""
        self._update_buttons()

    def create_baseline_selected(self) -> None:
        """Create the initial baseline for the selected registration that has none.

        Needs explicit authorization first. The file is then hashed with the
        existing hashing code, and only a successful hash is recorded.
        """
        if self._busy() or self._db is None:
            return
        listed = self._list.selected_record()
        if listed is None:
            self._status.setText("Select a registered file in the list first.")
            return
        self._db_call(GetByPath(listed.path), self._baseline_after_lookup)  # the list may be out of date

    def _baseline_after_lookup(self, reply: Reply) -> None:
        if not reply.ok:
            self._status.setText(f"Baseline creation failed: {reply.error.message}")
            return
        record = reply.value
        if record is None:
            self.refresh_list()
            self._status.setText("This file is no longer registered. Nothing was recorded.")
            return
        if record.baseline_sha256 is not None:
            self.refresh_list()
            self._status.setText(
                "This registration already has a baseline. It was not changed, and baselines "
                "cannot be replaced in this version."
            )
            return
        self.select_path(record.path, allow_unavailable=True)
        if not self._confirm_baseline_creation(record.path):
            self._status.setText("Baseline creation cancelled. Nothing was recorded.")
            return
        self._baseline_record = record
        self._start(_MODE_BASELINE)

    def _confirm_baseline_creation(self, path: str) -> bool:
        """Explicit authorization to read the file and create its initial baseline."""
        return self._ask_authorization(
            "Authorize baseline creation",
            f"Create a trusted baseline for this registered file?\n\n{path}",
            "The file will be read now to calculate its SHA-256, and that hash will be recorded "
            "as its trusted baseline, the reference for all future verification. The file "
            "itself will not be modified, and its registration is kept. Baselines cannot be "
            "replaced in this version.",
            "Create Baseline",
        )

    def refresh_list(self) -> None:
        """Reload the registered files from the database (read-only)."""
        if self._db is None:
            self._rail.set_footer("Storage unavailable", "Registration is turned off.", ok=False)
            self._list.setVisible(False)
            self._list_filter_bar.setVisible(False)
            self._list_note.set_compact(False)
            self._list_note.set_title("Local storage is unavailable")
            self._list_note.set_icon("triangle-exclamation-point")
            self._list_note.setText(
                "The registered-file list is unavailable because local storage could not be opened."
            )
            self._list_note.setVisible(True)
            return
        if not self._list_loaded:  # until the first answer arrives, say so instead of "No files registered yet"
            self._list.setVisible(False)
            self._list_filter_bar.setVisible(False)
            self._list_note.set_compact(False)
            self._list_note.set_title("Loading registered files…")
            self._list_note.set_icon("refresh-cw")
            self._list_note.setText("Reading the local database.")
            self._list_note.setVisible(True)
        self._list_generation += 1
        generation = self._list_generation
        self._db.submit(LoadList(), lambda reply: self._on_list_loaded(generation, reply))

    def _on_list_loaded(self, generation: int, reply: Reply) -> None:
        if generation != self._list_generation or self._closing:
            return  # a newer refresh is on its way, or the window is closing
        if not reply.ok:
            if reply.error.kind in (ErrorKind.SHUTDOWN,):
                return
            self._dashboard.set_failed(reply.error.message)
            self._rail.set_footer("Database problem", "The list could not be loaded.", ok=False)
            self._list_note.set_compact(False)
            self._list_note.set_title("The list could not be loaded")
            self._list_note.set_icon("triangle-exclamation-point")
            self._list_note.setText(f"The registered-file list could not be loaded: {reply.error.message}")
            self._list_note.setVisible(True)
            return
        self._list_loaded = True
        records, history, history_problem = reply.value.records, reply.value.history, reply.value.history_problem
        self._list.load(records, history)
        self._dashboard.set_library(records, history, history_problem)
        self._refresh_latest_run()
        self._rail.set_footer("Database ready", f"{len(records):,} registered file{'s' if len(records) != 1 else ''}")
        self._list.setVisible(bool(records))
        self._list_filter_bar.setVisible(bool(records))
        self._list_history_problem = history_problem is not None and bool(records)
        if history_problem is not None and records:
            self._list_note.set_compact(True)
            self._list_note.set_title("")
            self._list_note.set_icon("triangle-exclamation-point")
            self._list_note.setText(f"The stored verification history could not be loaded: {history_problem}")
            self._list_note.setVisible(True)
        else:
            self._list_note.set_compact(False)  # an empty library fills the space with a centred message
            self._list_note.set_title("No files registered yet")
            self._list_note.set_icon("folder-plus")
            self._list_note.setText(
                "No files are registered yet. Choose “Select File…” (or “Discover Folder…”), then “Register and "
                "Create Baseline…” or “Register Without Baseline…” to add one."
            )
            self._list_note.setVisible(not records)
        self._update_list_feedback()
        self._update_buttons()
        self._refresh_history_if_visible()
        self._refresh_activity_if_visible()

    def _apply_list_filter(self) -> None:
        """Apply the search and status choice. This only changes what the list shows, never what is verified."""
        self._list_filter_timer.stop()
        self._list.set_filter(self._list_search.text(), self._list_status_filter.currentData() or 0)
        self._update_list_feedback()
        self._update_buttons()

    def _update_list_feedback(self) -> None:
        total, shown = self._list.total_count(), self._list.rowCount()
        filtered = bool(self._list_search.text().split()) or bool(self._list_status_filter.currentData())
        if total == 0:
            self._list_count.setText("")
            return
        self._list_count.setText(
            f"Showing {shown:,} of {total:,} registered files" if filtered else f"{total:,} registered files"
        )
        if shown == 0 and not self._list_history_problem:
            self._list_note.set_compact(True)
            self._list_note.set_title("")
            self._list_note.set_icon("search")
            self._list_note.setText(
                "No registered files match the current search and status filter. "
                "The files are still registered, and Verify All still covers all of them."
            )
            self._list_note.setVisible(True)
        elif not self._list_history_problem:
            self._list_note.setVisible(False)

    def _focus_list_search(self) -> None:
        self._tabs.setCurrentIndex(PAGE_FILES)
        if self._list_filter_bar.isVisibleTo(self):
            self._list_search.setFocus()
            self._list_search.selectAll()

    def _clear_list_search(self) -> None:
        self._list_search.clear()
        self._apply_list_filter()
        self._list.setFocus()

    def _on_tab_changed(self, index: int) -> None:
        self._rail.set_current(index)
        title, _icon, subtitle = _PAGES[index]
        self._header.set_page("Library", title, subtitle)
        self._list_verify_all_button.setVisible(index in (PAGE_DASHBOARD, PAGE_FILES))  # the existing primary action
        self._refresh_history_if_visible()
        self._refresh_activity_if_visible()
        if index == PAGE_BACKUP and getattr(self, "_backup_view", None) is not None and not self._closing:
            self._backup_view.refresh()  # looks at the two folders (read-only, in the background)
            self._refresh_auto_status()
        if index == PAGE_DASHBOARD:
            self._refresh_latest_run()  # a read of the newest run; opening the page starts nothing else

    def _show_files_page(self, ids) -> None:
        """Look at these files in the Registered files page: clear its filters and select them. Nothing else happens."""
        self._list_search.clear()
        self._list_status_filter.setCurrentIndex(0)
        self._apply_list_filter()
        self._tabs.setCurrentIndex(PAGE_FILES)
        self._list.select_ids(list(ids))
        self._list.setFocus()

    def _refresh_latest_run(self) -> None:
        """The Dashboard's one extra read: the newest run (the existing ``ListRuns`` command)."""
        if self._db is None or self._closing:
            return
        self._latest_run_generation += 1
        generation = self._latest_run_generation

        def done(reply: Reply) -> None:
            if generation != self._latest_run_generation or self._closing:
                return
            if not reply.ok:
                if reply.error.kind is not ErrorKind.SHUTDOWN:
                    self._dashboard.set_latest_run(None, reply.error.message)
                return
            self._dashboard.set_latest_run(reply.value[0] if reply.value else None)

        self._db.submit(ListRuns(1), done)

    def refresh_ages(self) -> None:
        """Let the relative ages move on with the clock. Only what is on screen is updated: the list re-reads the rows it
        shows (nothing is reloaded, re-sorted or re-filtered), the History re-reads its small tables from the rows it
        already holds, and the file panel re-reads its one file."""
        if self._closing or self.isMinimized():
            return
        self._list.refresh_ages()
        self._history_view.refresh_ages()
        self._activity_view.refresh_ages()
        self._backup_view.refresh_ages()
        self._refresh_details()

    def changeEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        super().changeEvent(event)
        if event.type() == QEvent.Type.ActivationChange and self.isActiveWindow():
            self.refresh_ages()  # the window may have been hidden for a long while: bring the ages up to date

    def _on_list_selection_changed(self) -> None:
        """A different set of rows was selected: show it in the panel (unless this is only the same selection restored)."""
        ids = tuple(self._list.selected_ids())
        changed = ids != self._last_selected_ids
        self._last_selected_ids = ids
        if changed and ids:
            self._panel.set_mode(MODE_SELECTED)
        self._update_buttons()

    def _refresh_details(self, records: list[RegisteredFile] | None = None) -> None:
        """Bring the 'Selected file' page and the dock's one-line summary up to date with the list's selection."""
        self._details_timer.stop()
        if records is None:
            records = self._list.selected_records()
        record = records[0] if len(records) == 1 else None
        facts = None
        if record is not None:
            known = self._list.facts_for(record.id)
            facts = FileFacts(*known) if known is not None else None
        self._panel.selected_view.show_selection(len(records), record, facts, library_empty=self._list.total_count() == 0)
        if self._panel.mode() == MODE_REVIEW and self._selected_path is not None:
            self._panel.set_summary(f"Reviewing {Path(self._selected_path).name}")
        elif record is not None:
            self._panel.set_summary(record.file_name)
        else:
            self._panel.set_summary(f"{len(records):,} selected" if records else "Nothing selected")

    def _on_dock_changed(self, compact: bool) -> None:
        """The panel moved below the list (or back beside it). Below it, it starts folded unless a review is open."""
        self._panel.set_compact(compact)
        if compact:
            self._panel.set_folded(self._panel.mode() != MODE_REVIEW)

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        super().resizeEvent(event)
        self._rail.set_compact(self.width() < ui_tokens.RAIL_COLLAPSE_BELOW)

    def _refresh_history_if_visible(self) -> None:
        """The history tab reads the database when it is shown and when a run or registration changed it."""
        view = getattr(self, "_history_view", None)
        if view is not None and self._tabs.currentWidget() is view:
            view.refresh()

    # -- backups ---------------------------------------------------------------------------------------------------

    def back_up_now(self) -> None:
        """Back the database up into the configured destination: one operation, through the database thread."""
        self._start_backup(automatic=False)

    def _start_backup(self, *, automatic: bool) -> bool:
        """The one backup procedure, manual or automatic (the same command, the same validation; only the kind differs)."""
        if self._busy() or not self._has_db:
            return False
        destination = self._backup_view.destination()
        if not destination:
            if not automatic:
                self._status.setText("Choose a backup destination first.")
            return False
        cancel = self._backup_cancel = threading.Event()
        self._backup_automatic = automatic
        self._mode = _MODE_BACKUP
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        self._status.setText(
            ("Backing up the database automatically, because one is due. " if automatic else "Backing up the database. ")
            + "The copy is validated before it is published; Cancel stops it and keeps nothing."
        )
        emit = self._backupProgress.emit  # thread-safe: the database thread only emits a signal
        self._db_call(
            CreateBackup(
                destination, cancel, lambda done, total: emit(done, total),
                backup.KIND_AUTOMATIC if automatic else backup.KIND_MANUAL),
            self._backup_done,
            when_closing=self._backup_done_closing,
        )
        self._update_buttons()
        return True

    @Slot(int, int)
    def _on_backup_progress(self, done: int, total: int) -> None:
        if self._backup_cancel is None or self._closing:
            return
        self._progress.setMaximum(max(total, 1))
        self._progress.setValue(done)

    def _backup_result(self, reply: Reply):
        if reply.ok:
            return reply.value
        return backup.BackupResult(backup.STATE_FAILED, reason=reply.error.message)

    def _backup_entry(self, result) -> NewActivity:
        auto = self._backup_automatic
        if result.state == backup.STATE_CREATED:
            name = Path(result.path).name
            return NewActivity(
                CATEGORY_BACKUP, EV_BACKUP_CREATED, OUTCOME_COMPLETED,
                f"Created {'an automatic backup' if auto else 'a backup'}, validated it and published it: {name} "
                f"({result.size:,} bytes, schema version {result.schema_version}).", path=result.path, detail=name)
        if result.state == backup.STATE_CANCELLED:
            return NewActivity(
                CATEGORY_BACKUP, EV_BACKUP_CANCELLED, OUTCOME_CANCELLED,
                f"{'An automatic backup' if auto else 'A backup'} was cancelled before it was published; no backup file was kept.")
        return NewActivity(
            CATEGORY_BACKUP, EV_BACKUP_FAILED, OUTCOME_FAILED,
            f"{'An automatic backup' if auto else 'A backup'} could not be created: "
            f"{_sentence(result.reason or 'unknown problem')} Nothing was published.")

    def _backup_done(self, reply: Reply) -> None:
        self._backup_cancel = None
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        result = self._backup_result(reply)
        entry = self._backup_entry(result)
        auto = self._backup_automatic
        self._backup_automatic = False
        if result.state == backup.STATE_CREATED:
            self._status.setText(
                f"{'Automatic backup' if auto else 'Backup'} created: {Path(result.path).name}. It was validated, and its "
                "manifest was published last."
            )
        elif result.state == backup.STATE_CANCELLED:
            self._status.setText(f"{'Automatic backup' if auto else 'Backup'} cancelled. Nothing was published.")
        else:
            self._status.setText(
                f"The {'automatic ' if auto else ''}backup could not be created: "
                f"{_sentence(result.reason or 'unknown problem')} Nothing was published.")
        if auto:
            self._note_auto_result(result)
        # Recording is best effort: whatever happens to the entry, the backup above stays what it was.
        self._record_activity(
            entry.category, entry.event, entry.outcome, entry.message, path=entry.path, detail=entry.detail
        )
        self._update_buttons()
        if not self._backup_view.is_busy():
            self._backup_view.refresh()

    def _backup_done_closing(self, reply: Reply) -> None:
        """The backup ended because the application is closing. Its entry is still written, best effort, as ending a run
        is: the shutdown path runs it before the database thread stops, and a failure to write it changes nothing."""
        self._backup_cancel = None
        entry = self._backup_entry(self._backup_result(reply))
        self._backup_automatic = False
        if self._db is not None:
            self._db.submit(RecordActivity(entry), None, must_run=True)

    # -- automatic backups (considered once per start; see autobackup.py) ----------------------------------------------

    def _restore_blocks_auto_backup(self) -> bool:
        """A restore that is pending, deferred or uncertain (or a marker that cannot be read, so cannot be ruled out)."""
        outcome = self._restore_outcome
        if outcome is not None and outcome.kind in (restore.OUT_DEFERRED, restore.OUT_UNCERTAIN):
            return True
        if self._data_dir is None:
            return False
        read = restore.read_marker(self._data_dir)
        if read.status == "invalid":
            return True
        return read.status == "ok" and read.marker.state in (*restore.APPLICABLE, restore.UNCERTAIN)

    def _begin_auto_backup(self) -> None:
        """Start-up: if automatic backups are on and nothing stands in the way, find out (off the UI thread) whether one is due."""
        if self._auto_started or self._closing:
            return
        self._auto_started = True
        settings = self._settings_store.settings
        if not settings.auto_backup_enabled or not self._has_db:
            self._refresh_auto_status()
            return
        if self._restore_blocks_auto_backup():  # the database may be about to be replaced: no entry, no backup
            self._set_auto_notice("warning", f"Automatic backup did not run: {autobackup.SKIP_REASONS[autobackup.SKIP_RESTORE]}.")
            return
        self._auto_destination = settings.backup_destination
        cancel, emit = self._auto_cancel, self._autoAssessed.emit

        def run() -> None:
            try:
                assessment = autobackup.assess(settings, cancel=cancel)
            except backup.BackupCancelled:
                return
            except Exception:  # noqa: BLE001 - never let the check break the start
                assessment = autobackup.Assessment(autobackup.ACTION_SKIP, autobackup.SKIP_UNCHECKABLE)
            try:
                emit(assessment)
            except RuntimeError:
                pass  # the window is gone

        threading.Thread(target=run, daemon=True).start()

    @Slot(object)
    def _on_auto_assessed(self, assessment) -> None:
        if self._closing:
            return
        self._auto_assessment = assessment
        settings = self._settings_store.settings
        if assessment.action == autobackup.ACTION_RUN and settings.auto_backup_enabled:
            if self._restore_blocks_auto_backup():
                self._set_auto_notice(
                    "warning", f"Automatic backup did not run: {autobackup.SKIP_REASONS[autobackup.SKIP_RESTORE]}.")
            elif self._busy() or not self._has_db:  # never queued behind another operation
                self._auto_skipped(autobackup.SKIP_BUSY)
            else:
                self._set_auto_notice("info", "Automatic backup started: one was due.")  # (a served-inline test database may finish at once)
                if not self._start_backup(automatic=True):
                    self._auto_skipped(autobackup.SKIP_BUSY)
        elif assessment.action == autobackup.ACTION_SKIP:
            self._auto_skipped(assessment.reason or autobackup.SKIP_UNCHECKABLE)
        self._refresh_auto_status()

    def _auto_skipped(self, reason: str) -> None:
        """An automatic backup was due but did not start. Nothing was made, so the interval is not reset."""
        text = autobackup.SKIP_REASONS.get(reason, autobackup.SKIP_REASONS[autobackup.SKIP_UNCHECKABLE])
        self._set_auto_notice(
            "warning", f"Automatic backup skipped: {text}. Nothing was made, and the next start will consider it again.")
        self._status.setText(f"Automatic backup skipped: {text}.")
        self._record_activity(
            CATEGORY_BACKUP, EV_AUTOMATIC_SKIPPED, OUTCOME_FAILED,
            f"An automatic backup was due but was skipped: {text}. Nothing was made; the next start will consider it again.",
            detail=reason)

    def _note_auto_result(self, result) -> None:
        interval = self._settings_store.settings.auto_backup_interval_days
        if result.state == backup.STATE_CREATED:
            name = Path(result.path).name
            self._auto_assessment = autobackup.Assessment(
                autobackup.ACTION_NOT_DUE, None, result.created_at, autobackup.due_at(result.created_at, interval))
            self._set_auto_notice("info", f"Automatic backup created: {name}.")
        elif result.state == backup.STATE_CANCELLED:
            self._set_auto_notice("warning", "Automatic backup cancelled. Nothing was published, and the interval was not reset.")
        else:
            self._set_auto_notice(
                "error", f"Automatic backup failed: {_sentence(result.reason or 'unknown problem')} Nothing was published, the "
                "interval was not reset, and the next start will try again.")

    def _set_auto_notice(self, level: str, text: str) -> None:
        self._auto_notice = (level, text)
        self._refresh_auto_status()

    def _refresh_auto_status(self) -> None:
        """Tell the Backup page what automatic backups are set to do and what this session's attempt did."""
        view = getattr(self, "_backup_view", None)
        if view is None or self._closing:
            return
        settings = self._settings_store.settings
        assessment = self._auto_assessment
        known = (
            assessment is not None and assessment.action in (autobackup.ACTION_RUN, autobackup.ACTION_NOT_DUE)
            and self._auto_destination == settings.backup_destination)
        last = assessment.last_created_at if known else None
        level, text = self._auto_notice if self._auto_notice else ("info", None)
        view.set_auto_status(autobackup.Status(
            enabled=settings.auto_backup_enabled, interval_days=settings.auto_backup_interval_days,
            has_destination=bool(settings.backup_destination), checked=known,
            last_created_at=last, due_at=autobackup.due_at(last, settings.auto_backup_interval_days),
            notice=text, notice_level=level))

    def _on_backup_validated(self, entry, result, location: str) -> None:
        name = entry.name
        if result.valid:
            self._record_activity(
                CATEGORY_BACKUP, EV_BACKUP_VALIDATED, OUTCOME_COMPLETED,
                f"Validated {name}: intact and consistent (schema version {result.schema_version}).", detail=name)
            self._status.setText(f"{name} is intact and consistent.")
        else:
            self._record_activity(
                CATEGORY_BACKUP, EV_BACKUP_INVALID, OUTCOME_FAILED,
                f"Validation of {name} found a problem: {_sentence(result.reason or 'unknown problem')}", detail=name)
            self._status.setText(f"Validation of {name} found a problem: {_sentence(result.reason or 'unknown problem')}")

    # -- retention (a previewed, confirmed, permanent cleanup; see retention.py) -------------------------------------------

    def _run_cleanup_dialog(self, dialog: CleanupPreviewDialog) -> bool:
        return dialog.exec() == CleanupPreviewDialog.DialogCode.Accepted

    def _on_cleanup_requested(self) -> None:
        """Review a cleanup: plan it read-only, show the preview, and only after the explicit confirmation run it."""
        if self._busy() or self._closing:
            return
        settings = self._settings_store.settings
        destination = settings.backup_destination
        if not destination:
            self._status.setText("Choose a backup destination first.")
            return
        dialog = CleanupPreviewDialog(
            destination, settings.retention_keep_count, settings.retention_keep_days, self._data_dir, parent=self)
        if not self._run_cleanup_dialog(dialog):
            self._status.setText("Cleanup reviewed. Nothing was deleted.")
            return
        confirmed = dialog.confirmed_names()
        if confirmed:
            self._start_cleanup(destination, settings.retention_keep_count, settings.retention_keep_days, confirmed)

    def _start_cleanup(self, destination: str, keep_count: int, keep_days: int, confirmed: list[str]) -> None:
        if self._busy() or self._cleanup_thread is not None:
            return
        cancel = self._cleanup_cancel = threading.Event()
        self._cleanup_destination = destination
        self._backup_view.hide_cleanup_result()
        self._progress.setRange(0, max(len(confirmed), 1))
        self._progress.setValue(0)
        self._status.setText(
            f"Deleting {_plural(len(confirmed), 'old backup')} permanently. Cancel stops after the backup being deleted.")
        data_dir, locks = self._data_dir, self._startup_locks
        emit_progress, emit_deleted, emit_done = self._cleanupProgress.emit, self._cleanupDeleted.emit, self._cleanupDone.emit

        def run() -> None:
            try:
                result = retention.run_cleanup(
                    destination, keep_count, keep_days, confirmed, data_dir=data_dir, locks=locks, cancel=cancel,
                    progress=lambda stage, done, total: emit_progress(stage, done, total),
                    on_deleted=lambda deleted: emit_deleted(deleted))
            except BaseException:  # noqa: BLE001 - the worker must always report: the window is waiting for it
                result = retention.CleanupResult(retention.OUT_STOPPED, "unexpected_error", not_deleted=list(confirmed))
            try:
                emit_done(result)
            except RuntimeError:
                pass  # the window is gone

        self._cleanup_thread = threading.Thread(target=run, daemon=True)
        self._update_buttons()
        self._cleanup_thread.start()

    @Slot(str, int, int)
    def _on_cleanup_progress(self, stage: str, done: int, total: int) -> None:
        if self._cleanup_thread is None:
            return
        if stage == "Deleting backups":
            self._progress.setRange(0, max(total, 1))
            self._progress.setValue(done)
        else:
            self._progress.setRange(0, 0)  # planning under the locks: no meaningful percentage
            self._status.setText(f"{stage}… {done:,} of {total:,}. Nothing has been deleted yet.")

    @Slot(object)
    def _on_cleanup_deleted(self, deleted) -> None:
        """One backup is gone: it is recorded now (best effort), so a crash later still leaves the record of what was deleted."""
        words = "automatic backup" if deleted.kind == backup.KIND_AUTOMATIC else "backup"
        self._record_activity(
            CATEGORY_RETENTION, EV_BACKUP_DELETED, OUTCOME_COMPLETED,
            f"Permanently deleted the {words} {deleted.name} ({deleted.size:,} bytes) in a confirmed cleanup.",
            path=str(Path(self._cleanup_destination) / deleted.name), detail=deleted.name)

    @Slot(object)
    def _on_cleanup_done(self, result) -> None:
        thread, self._cleanup_thread = self._cleanup_thread, None
        self._progress.setRange(0, 100)
        self._progress.setValue(0)
        lines = retention.result_lines(result)
        if result.outcome == retention.OUT_COMPLETED:
            outcome, level, title = OUTCOME_COMPLETED, "info", "Cleanup finished"
        elif result.outcome == retention.OUT_CANCELLED:
            outcome, level, title = OUTCOME_CANCELLED, "warning", "Cleanup cancelled"
        elif result.outcome == retention.OUT_REFUSED:
            outcome, level, title = OUTCOME_FAILED, "warning", "Cleanup did not run"
        else:
            outcome, level, title = OUTCOME_FAILED, "error", "Cleanup stopped"
        # The summary is recorded even while the window is closing: it is what says what a cleanup did.
        entry = NewActivity(CATEGORY_RETENTION, EV_CLEANUP_FINISHED, outcome, " ".join(lines), detail=result.code)
        if self._closing:
            if self._db is not None:
                self._db.submit(RecordActivity(entry), None, must_run=True)
        else:
            self._record_activity(entry.category, entry.event, entry.outcome, entry.message, detail=entry.detail)
            self._backup_view.show_cleanup_result(level, title, lines)
            self._status.setText(f"{title}. {lines[0]}")
            self._auto_assessment = None  # the newest automatic backup may be gone: the next start looks again
            self._refresh_auto_status()
            self._update_buttons()
            if not self._backup_view.is_busy():
                self._backup_view.refresh()
        if thread is not None:
            thread.join(timeout=5)
        if self._close_after_cleanup:
            self._close_after_cleanup = False
            QTimer.singleShot(0, self.close)

    # -- restore (the request; applying happens at the next start, see restore.py) --------------------------------------

    def _show_restore_status(self) -> None:
        read = restore.read_marker(self._data_dir) if self._data_dir is not None else None
        self._backup_view.set_restore_status(read, self._restore_outcome)
        if read is not None and read.status != "none":
            self._status.setText(self._backup_view.restore_card_title() or self._status.text())

    def _record_restore_outcome(self) -> None:
        """What this start found (applied, not applied, uncertain) is recorded, at most once per request: the database
        refuses a repeat, so a crash before the notice is dismissed cannot duplicate it. Best effort."""
        if self._data_dir is None or self._db is None:
            return
        read = restore.read_marker(self._data_dir)
        outcome = self._restore_outcome
        if outcome is None or outcome.kind == restore.OUT_NONE:
            outcome = restore.classify_without_applying(read)
        entry = restore.outcome_entry(outcome)
        if entry is not None:
            self._record_once(entry)

    def _record_once(self, entry: NewActivity) -> None:
        if self._db is None or self._closing:
            return

        def done(reply: Reply) -> None:
            if self._closing:
                return
            if not reply.ok:
                self._activity_unrecorded += 1
                self._activity_view.set_unrecorded(self._activity_unrecorded)
            else:
                self._refresh_activity_if_visible()

        self._db.submit(RecordActivityOnce(entry), done)

    def _on_restore_requested(self, location: str, entry) -> None:
        """Restore from the selected backup: validate it now, show the preview, ask for the explicit confirmation."""
        if self._busy() or self._data_dir is None:
            return
        folder = self._backup_view.folder_of(location)
        if folder is None:
            return
        self._start_restore_flow(Path(folder) / entry.name, entry.kind)

    def _start_restore_flow(self, path: Path, kind: str) -> None:
        try:
            result = backup.validate_backup(path, kind)
            if not result.valid:
                self._status.setText(f"That backup cannot be restored: {_sentence(result.reason or 'it is not valid')}")
                return
            summary = backup.summarize_backup(path)
            manifest = backup.read_manifest(path.with_name(backup.manifest_name(path.name)))
        except (backup.BackupFailed, OSError) as exc:
            self._status.setText(f"That backup cannot be restored: {_sentence(getattr(exc, 'reason', str(exc)))}")
            return
        facts = (path, kind, manifest, summary)
        if self._db is not None and self._has_db:
            self._db_call(GetRecordSummary(), lambda reply: self._show_restore_preview(*facts, reply.value if reply.ok else None))
        else:
            self._show_restore_preview(*facts, None)

    def _confirm_restore_dialog(self, dialog: RestorePreviewDialog) -> bool:
        return dialog.exec() == RestorePreviewDialog.DialogCode.Accepted

    def _show_restore_preview(self, path: Path, kind: str, manifest, summary: dict, current: dict | None) -> None:
        labels = {backup.KIND_MANUAL: "Backup", backup.KIND_AUTOMATIC: "Automatic backup", backup.KIND_PRE_MIGRATION: "Safety copy", backup.KIND_PRE_RESTORE: "Pre-restore backup"}
        dialog = RestorePreviewDialog(
            backup_name=path.name, kind_label=labels[kind], created_at=manifest.created_at, backup_schema=manifest.schema_version,
            current_schema=backup.storage.SCHEMA_VERSION, app_version=manifest.app_version, size=manifest.size, backup=summary,
            current=current, parent=self)
        if not self._confirm_restore_dialog(dialog):
            self._status.setText("Restore cancelled. Nothing was changed.")
            return
        try:
            marker = restore.request_restore(self._data_dir, path, kind)
        except restore.RestoreError as exc:
            self._status.setText(f"The restore was not requested: {_sentence(exc.reason)}")
            return
        self._record_once(restore.request_entry(marker))
        self._restore_outcome = None
        self._show_restore_status()
        self._status.setText(
            f"Restore requested from {path.name}. It is applied the next time Hash-Helper starts; nothing has changed yet.")
        if self._confirm_close_for_restore():
            self.close()

    def _confirm_close_for_restore(self) -> bool:
        answer = QMessageBox.question(
            self, "Restore requested",
            "The restore is applied the next time Hash-Helper starts, before anything else.\n\nClose Hash-Helper now?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        return answer == QMessageBox.StandardButton.Yes

    def _on_cancel_restore_request(self) -> None:
        try:
            marker = restore.cancel_request(self._data_dir)
        except restore.RestoreError as exc:
            self._status.setText(_sentence(exc.reason))
            self._show_restore_status()
            return
        self._record_once(restore.cancelled_entry(marker))
        self._restore_outcome = None
        self._show_restore_status()
        self._status.setText("The restore request was withdrawn. Nothing was changed.")

    def _confirm_uncertain_acknowledgement(self) -> bool:
        answer = QMessageBox.warning(
            self, "Acknowledge an uncertain restore",
            "It could not be established whether the restore was applied, so Hash-Helper has not opened the database. "
            "Continue only after you have inspected the database and the pre-restore backup.\n\nAcknowledge and continue?",
            QMessageBox.StandardButton.Yes | QMessageBox.StandardButton.No, QMessageBox.StandardButton.No)
        return answer == QMessageBox.StandardButton.Yes

    def _on_dismiss_restore(self) -> None:
        read = restore.read_marker(self._data_dir)
        uncertain = read.status == "ok" and read.marker.state == restore.UNCERTAIN
        if uncertain and not self._confirm_uncertain_acknowledgement():
            return
        try:
            restore.acknowledge(self._data_dir, confirmed_uncertain=uncertain)
        except restore.RestoreError as exc:
            self._status.setText(_sentence(exc.reason))
            return
        self._restore_outcome = None
        self._show_restore_status()
        self._status.setText(
            "Acknowledged. Restart Hash-Helper to open the database." if uncertain else "Acknowledged.")

    def _on_retry_restore(self) -> None:
        """Try again after a restore that was not applied: a NEW request (fresh id, new preview and confirmation)."""
        read = restore.read_marker(self._data_dir)
        if read.status != "ok" or read.marker.state != restore.NOT_APPLIED or self._busy():
            return
        marker = read.marker
        self._start_restore_flow(Path(marker.backup_dir) / marker.backup_file, marker.kind)

    def _refresh_activity_if_visible(self) -> None:
        """The Activity page reads the log when it is shown and when something was recorded while it is."""
        view = getattr(self, "_activity_view", None)
        if view is not None and not self._closing and self._tabs.currentWidget() is view:
            view.refresh()

    def _open_run_in_history(self, run_id: int) -> None:
        """Show this run in the Verification history (the Activity page's "Open run"). It only reads."""
        self._tabs.setCurrentIndex(PAGE_HISTORY)
        self._history_view.show_run(run_id)

    def _record_activity(
        self, category: str, event: str, outcome: str, message: str, *,
        file_id: int | None = None, run_id: int | None = None, path: str | None = None, detail: str | None = None,
    ) -> None:
        """Record an event that has no committed fact behind it (best effort).

        It never makes the window busy and never changes what is reported about the operation. If the entry cannot be
        written, the Activity page says how many events of this session are missing from the log.
        """
        if self._db is None or self._closing:
            return
        entry = NewActivity(category, event, outcome, message, file_id=file_id, run_id=run_id, path=path, detail=detail)

        def done(reply: Reply) -> None:
            if self._closing:
                return
            if reply.ok:
                self._refresh_activity_if_visible()
            else:
                self._activity_unrecorded += 1
                self._activity_view.set_unrecorded(self._activity_unrecorded)

        self._db.submit(RecordActivity(entry), done)

    def _log_failed_write(self, event: str, category: str, state: Settle, text: str, path: str | None) -> None:
        """A registration or baseline that is not confirmed saved: failed when the database confirms it, else not confirmed."""
        outcome = OUTCOME_FAILED if state in (Settle.NOT_SAVED, Settle.DIFFERENT) else OUTCOME_NOT_CONFIRMED
        self._record_activity(category, event, outcome, text.strip(), path=path)

    def _active_run_id(self) -> int | None:
        """The verification run THIS window is running right now, if any."""
        if self._verifier is not None:
            return self._verifier.run_id
        return self._verify_run.run_id if self._verify_run is not None else None

    def register_selected(self) -> None:
        """Ask for explicit authorization, then hash and register with a baseline."""
        if self._busy() or self._selected_path is None:
            return
        if self._db is None:
            self._status.setText("Registration is unavailable: local storage could not be opened.")
            return
        path = self._selected_path
        self._check_unregistered(lambda: self._register_confirmed(path))

    def _register_confirmed(self, path: str) -> None:
        if not self._confirm_registration(path):
            self._status.setText("Registration cancelled. Nothing was recorded.")
            return
        self._start(_MODE_REGISTER)

    def register_without_baseline(self) -> None:
        """Ask for explicit authorization, then record the file with NO baseline.

        The file's contents are never read or hashed here (only its metadata is
        looked at), and no baseline is created. The file stays UNVERIFIED.
        """
        if self._busy() or self._selected_path is None:
            return
        if self._db is None:
            self._status.setText("Registration is unavailable: local storage could not be opened.")
            return
        path = self._selected_path
        self._check_unregistered(lambda: self._register_without_baseline_confirmed(path))

    def _register_without_baseline_confirmed(self, path: str) -> None:
        if not self._confirm_registration_without_baseline(path):
            self._status.setText("Registration cancelled. Nothing was recorded.")
            return
        try:
            info = os.stat(path)  # metadata only: the contents are not read
        except OSError as exc:
            self._status.setText(
                f"Registration failed: could not access the file ({exc.strerror or exc}). "
                "Nothing was recorded."
            )
            return
        if not stat.S_ISREG(info.st_mode):
            self._status.setText("Registration failed: this is not a regular file. Nothing was recorded.")
            return
        self._db_call(
            AddRegistrationWithoutBaseline(path, info.st_size), lambda reply: self._without_baseline_saved(reply, path)
        )

    def _without_baseline_saved(self, reply: Reply, path: str | None = None) -> None:
        late = ""
        if not reply.ok:
            if reply.error.kind is ErrorKind.ALREADY_REGISTERED:
                self._status.setText(reply.error.message)
                return
            state, held, text = self._failed_write_text(
                reply, "Registration", "the registration",
                "The file already has a different registration, which was not changed by this action.",
            )
            if state is not Settle.SAVED or held is None:
                if state is not Settle.NOT_SAVED:
                    self.refresh_list()
                self._status.setText(text)
                self._log_failed_write(EV_REGISTRATION_FAILED, CATEGORY_REGISTRATION, state, text, path)
                return
            reply, late = Reply(reply.request_id, value=held), text
        record = reply.value
        self._digest.clear()
        self.refresh_list()  # the new file appears in the list as UNVERIFIED
        self._list.select_id(record.id)
        self._note_registered(record)
        self._values["Registration"].setText(f"Registered on {record.registered_at} (UTC)")
        self._values["Baseline SHA-256"].setText("None (registered without a baseline)")
        self._values["Integrity status"].setText(f"{record.status} — no trusted baseline")
        self._status.setText(
            "Registered without a baseline. The file's contents were not read and no baseline "
            "was created. Its status is UNVERIFIED: meaningful integrity verification requires "
            "an explicitly authorized trusted baseline." + late
        )
        self._update_buttons()

    def _check_unregistered(self, proceed) -> None:
        """Look the selected file up NOW; explain and stop if it is already registered (or the lookup failed), else ``proceed()``."""
        self._db_call(GetByPath(self._selected_path), lambda reply: self._after_registration_check(reply, proceed))

    def _after_registration_check(self, reply: Reply, proceed) -> None:
        if not reply.ok:
            self._status.setText(f"Registration failed: {reply.error.message}")
            return
        existing = reply.value
        if existing is None:
            proceed()
            return
        self._values["Registration"].setText(f"Already registered on {existing.registered_at} (UTC)")
        self._discovery_table.mark_registered(existing.path, existing)  # keep the preview accurate
        if existing.baseline_sha256 is None:
            self._status.setText(
                "This file is already registered without a baseline. Nothing was changed. To create "
                "its baseline, select it in the registered-file list and choose “Create Baseline…”."
            )
        else:
            self._status.setText(
                "This file is already registered. Its record and baseline were not changed."
            )

    def _confirm_registration(self, path: str) -> bool:
        """Explicit authorization for registration AND initial baseline creation."""
        return self._ask_authorization(
            "Authorize registration and baseline",
            f"Register this file and create its initial SHA-256 baseline?\n\n{path}",
            "The file's current contents will be read now, and the resulting hash will be "
            "recorded as its trusted baseline, the reference for all future verification. "
            "The file itself will not be modified. Baselines cannot be replaced in this version.",
            "Register and Create Baseline",
        )

    def _confirm_registration_without_baseline(self, path: str) -> bool:
        """Explicit authorization to register WITHOUT creating a baseline."""
        return self._ask_authorization(
            "Authorize registration without a baseline",
            f"Register this file WITHOUT a baseline?\n\n{path}",
            "The file will be added to your registered files, but its contents will not be "
            "read and no trusted baseline will be created. It will show as UNVERIFIED and "
            "cannot be verified until a trusted baseline is explicitly authorized. "
            "The file itself will not be modified.",
            "Register Without Baseline",
        )

    def _ask_authorization(self, title: str, text: str, informative: str, accept_label: str) -> bool:
        """A modal question whose default (and Escape) answer is Cancel."""
        box = QMessageBox(self)
        box.setIconPixmap(icon_pixmap("shield-check", "accent", 32))
        box.setWindowTitle(title)
        box.setText(text)
        box.setInformativeText(informative)
        accept = box.addButton(accept_label, QMessageBox.ButtonRole.AcceptRole)
        accept.setProperty("role", "primary")  # emphasised, but Cancel stays the default button
        repolish(accept)
        cancel = box.addButton("Cancel", QMessageBox.ButtonRole.RejectRole)
        box.setDefaultButton(cancel)
        box.setEscapeButton(cancel)
        box.exec()
        return box.clickedButton() is accept

    def copy_hash(self) -> None:
        digest = self._digest.text()
        if digest:
            QGuiApplication.clipboard().setText(digest)
            self._status.setText("SHA-256 hash copied to the clipboard.")

    def _cancel_hashing(self) -> None:
        if self._cleanup_thread is not None:
            self._cleanup_cancel.set()  # honoured between backups: the one being deleted is finished or fails, never left half-done
            self._cancel_button.setEnabled(False)
            self._status.setText("Cancelling the cleanup: it stops after the backup being deleted. The rest are not touched.")
            return
        if self._backup_cancel is not None:
            self._backup_cancel.set()  # the backup stops at its next step; nothing is queued behind it
            self._cancel_button.setEnabled(False)
            self._status.setText("Cancelling the backup: it stops at its next step and nothing is published.")
            return
        if self._backup_view.is_validating():
            self._backup_view.request_cancel()
            self._cancel_button.setEnabled(False)
            self._status.setText("Cancelling the validation. The backup is not changed.")
            return
        if self._verifier is not None:
            self._verifier.request_cancel()
            self._cancel_button.setEnabled(False)
            self._status.setText(
                "Cancelling the run: no new files will start, the file being read stops at its next read "
                "boundary and is not recorded, and results already saved are kept."
            )
            return
        if self._batch is not None:
            self._batch.request_cancel()
            self._cancel_button.setEnabled(False)
            self._status.setText(
                "Cancelling the batch: no new files will start, the file being read stops at its next "
                "read boundary and is not registered, and files already registered stay registered."
            )
            return
        if self._worker is not None:
            self._worker.request_cancel()
            self._cancel_button.setEnabled(False)
            self._status.setText("Cancelling…")

    # -- background hashing ----------------------------------------------------

    def _start(self, mode: str) -> None:
        if self._busy() or self._selected_path is None:
            return
        self._mode = mode
        # Every operation starts from a clean slate: a result from an earlier
        # operation (e.g. MATCH) must never be shown next to a new one.
        self._digest.clear()
        self._progress.setValue(0)
        self._values["Baseline SHA-256"].setText("—")
        self._values["Integrity status"].setText("—")
        self._refresh_file_info()
        if mode == _MODE_VERIFY and self._verify_record is not None:
            record = self._verify_record
            self._values["Registration"].setText(f"Registered on {record.registered_at} (UTC)")
            self._values["Baseline SHA-256"].setText(record.baseline_sha256 or "—")
            self._values["Integrity status"].setText("Verifying…")
        self._worker = HashWorker(self._selected_path)
        self._thread = QThread(self)
        self._worker.moveToThread(self._thread)
        self._thread.started.connect(self._worker.run)
        self._worker.progress.connect(self._on_progress)
        self._worker.succeeded.connect(self._on_succeeded)
        self._worker.failed.connect(self._on_failed)
        self._worker.cancelled.connect(self._on_cancelled)
        self._status.setText(
            {
                _MODE_REGISTER: "Calculating the baseline hash…",
                _MODE_BASELINE: "Calculating the baseline hash…",
                _MODE_VERIFY: "Calculating the current hash to compare with the baseline…",
            }.get(mode, "Calculating SHA-256…")
        )
        self._progress.setVisible(True)
        self._thread.start()
        self._update_buttons()

    @Slot(int, int)
    def _on_progress(self, done: int, total: int) -> None:
        self._progress.setValue(100 if total == 0 else int(done * 100 / total))

    @Slot(object)
    def _on_succeeded(self, result: HashResult) -> None:
        mode = self._mode
        cancel_won = self._verify_cancel_requested(mode)
        self._finish_worker()
        if self._closing:  # window closed mid-operation: record nothing
            return
        if cancel_won:  # cancelled before persistence began: the unsaved result is discarded
            self._on_cancelled()
            return
        self._digest.setText(result.sha256)
        if mode == _MODE_VERIFY:
            self._finish_verification(result)
        elif mode == _MODE_REGISTER:
            self._persist_registration(result)
        elif mode == _MODE_BASELINE:
            self._persist_baseline(result)
        else:
            self._status.setText("Done. This hash was not stored or registered.")
        self._update_buttons()

    def _verify_cancel_requested(self, mode: str) -> bool:
        """Was Cancel pressed for the verification whose hash has just finished (before anything is saved)?

        The rule, the same as in multi-file verification: a cancel that arrives before persistence begins wins
        and the unsaved result is discarded; once persistence has begun (it is one synchronous transaction on
        this thread) it is allowed to finish, and a cancel can no longer reach it.
        """
        return mode == _MODE_VERIFY and getattr(self._worker, "cancel_requested", False)

    def _finish_verification(self, result: HashResult) -> None:
        record, self._verify_record = self._verify_record, None
        run, self._verify_run = self._verify_run, None
        if record is None or run is None:  # cannot happen: verification always has its record and run
            self._status.setText("Verification could not be completed. No result was produced.")
            return
        outcome = compare_with_baseline(record, result)  # the only source of MATCH / CHANGED
        detail = outcome.detail
        if outcome.status == CHANGED:
            detail += (
                f" Size when the baseline was created: {format_size(outcome.baseline_size)}; "
                f"size now: {format_size(outcome.current_size or 0)}."
            )
        self._save_and_report(
            run, outcome.status, detail, current_sha256=outcome.current_sha256, current_size=outcome.current_size
        )

    def _save_and_report(
        self,
        run: VerificationRun,
        outcome: str,
        detail: str,
        *,
        current_sha256: str | None = None,
        current_size: int | None = None,
        reason: str | None = None,
    ) -> None:
        """Save the verification result, then report what the database ACTUALLY holds.

        The status is "saved" only when the result is confirmed in the database. A failed
        write is checked by reading the database back; if that is not possible either, the
        message says the outcome could not be confirmed. A result that is not in the
        database never appears in the list.
        """
        self._db_call(
            RecordResult(
                run, outcome, current_sha256=current_sha256, current_size=current_size, reason=reason, detail=detail
            ),
            lambda reply: self._after_save(run, outcome, detail, reply),
        )

    def _after_save(self, run: VerificationRun, outcome: str, detail: str, reply: Reply) -> None:
        saved: StoredResult | None = None
        problem = ""
        if reply.ok:
            saved, confirmed = reply.value.stored, True
        else:
            problem = _sentence(reply.error.message)
            settled = reply.settled
            if settled is None:  # the command never ran (closing, or the database thread failed) or was not asked
                never_ran = reply.error.kind in (ErrorKind.SHUTDOWN, ErrorKind.UNAVAILABLE)
                state, held = (Settle.NOT_SAVED if never_ran else Settle.UNKNOWN), None
            else:
                state, held = settled.state, settled.value
            if state is Settle.SAVED and held is not None:  # an error followed the commit: the result stands
                saved, confirmed = held, True
            elif state is Settle.NOT_SAVED:
                confirmed = True
                self._end_run(run, END_ABORTED, REASON_RESULT_NOT_SAVED)  # best effort; may show as "No completion recorded"
            else:
                confirmed = False
        self.refresh_list()
        label = "Could not be completed" if outcome == OUTCOME_INCOMPLETE else outcome
        if saved is not None:
            when = f"{format_utc(saved.checked_at)} UTC"
            self._values["Integrity status"].setText(f"{label}, recorded {when} (saved to history)")
            self._status.setText(
                f"{label}: {_sentence(detail)} Saved to the verification history at {when}. "
                "This is a historical record of that moment, not proof of the file's current state."
            )
        elif confirmed:
            self._values["Integrity status"].setText(f"{label}, NOT saved to history")
            self._status.setText(
                f"{label}: {_sentence(detail)} WARNING: this result could NOT be saved to the verification "
                f"history ({problem}) It is shown here only and will be lost when the application closes."
            )
        else:
            self._values["Integrity status"].setText(f"{label}, saved to history: could not be confirmed")
            self._status.setText(
                f"{label}: {_sentence(detail)} WARNING: saving this result failed ({problem}) and the "
                "database could not be read to check whether it was saved, so it is not known whether "
                "this result is in the verification history."
            )

    def _end_run(self, run: VerificationRun, state: str, reason: str | None = None, then=None) -> None:
        """Record how a run ended without a result. ``then(problem)`` runs after the reply: a description of what went
        wrong, or None on success. A must-run command: it is accepted even while the application shuts down."""

        def done(reply: Reply) -> None:
            if then is not None:
                then(None if reply.ok else _sentence(reply.error.message))

        self._db_call(EndVerification(run, state, reason), done, must_run=True)

    def _persist_baseline(self, result: HashResult) -> None:
        record, self._baseline_record = self._baseline_record, None
        if self._db is None or record is None:  # cannot happen: the action requires both
            self._digest.clear()
            self._status.setText("Baseline creation failed. Nothing was recorded.")
            return
        self._db_call(AddInitialBaseline(record.id, result), lambda reply: self._baseline_saved(reply, result.path))

    def _failed_write_text(self, reply: Reply, action: str, what: str, different: str) -> tuple[Settle, object | None, str]:
        """What to tell the user after a write that raised, from what the database says it holds (never from the error alone).

        ``what`` names the thing in "whether <what> was saved". Only a CONFIRMED "not saved" says nothing was recorded.
        """
        state, held = reply.settle_state()
        message = reply.error.message
        if state is Settle.NOT_SAVED:
            return state, held, f"{action} failed: {_sentence(message)} Nothing was recorded."
        problem = _sentence(without_nothing_recorded(message))  # the store's own "nothing was recorded" is not confirmed here
        if state is Settle.SAVED:
            return state, held, f" An error was reported after it was saved ({problem.rstrip('.')}), but the database holds it."
        if state is Settle.DIFFERENT:
            return state, held, f"{action} reported an error: {problem} {different}"
        return state, held, (
            f"{action} failed: {problem} The database could not be read afterwards to check, so it is not known "
            f"whether {what} was saved. Refresh the list to see what it holds."
        )

    def _baseline_saved(self, reply: Reply, path: str | None = None) -> None:
        late = ""
        if not reply.ok:
            self._digest.clear()
            if reply.error.kind is ErrorKind.BASELINE_EXISTS:
                self.refresh_list()
                self._status.setText(reply.error.message)
                return
            state, held, text = self._failed_write_text(
                reply, "Baseline creation", "the baseline",
                "The file's baseline there cannot be shown to come from this action, so it is not reported as created "
                "and was not changed by it.",
            )
            if state is not Settle.SAVED or held is None:
                if state is not Settle.NOT_SAVED:
                    self.refresh_list()  # show what the database holds now
                self._status.setText(text)
                self._log_failed_write(EV_BASELINE_FAILED, CATEGORY_BASELINE, state, text, path)
                return
            reply, late = Reply(reply.request_id, value=held), text  # saved: show it as created, with the note
        updated = reply.value
        self.refresh_list()
        self._list.select_id(updated.id)
        self._note_registered(updated)
        self._values["Registration"].setText(f"Registered on {updated.registered_at} (UTC)")
        self._values["Baseline SHA-256"].setText(updated.baseline_sha256 or "—")
        self._values["Integrity status"].setText(
            f"{updated.status} — baseline created; not yet verified against it"
        )
        self._status.setText(
            "Baseline created. The file's current SHA-256 is now its trusted baseline. "
            "It has not been verified yet, so its status is UNVERIFIED; you can verify it now." + late
        )

    def _persist_registration(self, result: HashResult) -> None:
        if self._db is None:  # cannot happen: registration requires storage
            self._status.setText("Registration failed: local storage is unavailable. Nothing was recorded.")
            return
        self._db_call(AddRegistration(result), lambda reply: self._registration_saved(reply, result.path))

    def _registration_saved(self, reply: Reply, path: str | None = None) -> None:
        late = ""
        if not reply.ok:
            self._digest.clear()
            if reply.error.kind is ErrorKind.ALREADY_REGISTERED:
                self._status.setText(reply.error.message)
                return
            state, held, text = self._failed_write_text(
                reply, "Registration", "the registration",
                "The file already has a different registration, which was not changed by this action.",
            )
            if state is not Settle.SAVED or held is None:
                if state is not Settle.NOT_SAVED:
                    self.refresh_list()
                self._status.setText(text)
                self._log_failed_write(EV_REGISTRATION_FAILED, CATEGORY_REGISTRATION, state, text, path)
                return
            reply, late = Reply(reply.request_id, value=held), text
        record = reply.value
        self.refresh_list()  # show the new registration in the list
        self._list.select_id(record.id)
        self._note_registered(record)
        self._values["Registration"].setText(f"Registered on {record.registered_at} (UTC)")
        self._values["Baseline SHA-256"].setText(record.baseline_sha256 or "—")
        self._values["Integrity status"].setText(
            f"{record.status} — baseline recorded; not yet verified against it"
        )
        self._status.setText(
            "Registered. The initial SHA-256 baseline was created and saved. "
            "The file has not been verified yet, so its status is UNVERIFIED." + late
        )

    @Slot(str, str)
    def _on_failed(self, message: str, reason: str) -> None:
        mode = self._mode
        cancel_won = self._verify_cancel_requested(mode)
        record, self._verify_record = self._verify_record, None
        self._finish_worker()
        if self._closing:
            return  # closeEvent ends the run as cancelled
        if cancel_won:  # cancelled before persistence began: the unsaved finding is discarded
            self._on_cancelled()
            return
        run, self._verify_run = self._verify_run, None
        self._baseline_record = None
        if mode == _MODE_REGISTER:
            self._status.setText(f"Registration failed: {_sentence(message)} Nothing was recorded.")
            self._record_activity(
                CATEGORY_ERROR, EV_FILE_UNREADABLE, OUTCOME_FAILED,
                f"Registration failed: {_sentence(message)} Nothing was recorded.", path=self._selected_path,
            )
        elif mode == _MODE_BASELINE:
            self._status.setText(
                f"Baseline creation failed: {_sentence(message)} No baseline was created, and the "
                "registration is unchanged."
            )
            self._record_activity(
                CATEGORY_ERROR, EV_FILE_UNREADABLE, OUTCOME_FAILED,
                f"Baseline creation failed: {_sentence(message)} No baseline was created, and the registration is unchanged.",
                path=self._selected_path,
            )
        elif mode == _MODE_VERIFY:
            if run is None:  # cannot happen: verification always has its run
                self._status.setText(f"Verification could not be completed: {_sentence(message)}")
            else:
                found = failure_result(record, HashingError(message, reason)) if record else None
                if found is not None:
                    self._save_and_report(run, found.status, found.detail, reason=reason)
                else:
                    self._save_and_report(
                        run,
                        OUTCOME_INCOMPLETE,
                        f"Verification could not be completed: {_sentence(message)} No MATCH or CHANGED "
                        "result was produced, and the trusted baseline is unchanged.",
                        reason=reason,
                    )
        else:
            self._status.setText(f"Could not hash the file: {message}")
        self._update_buttons()

    @Slot()
    def _on_cancelled(self) -> None:
        mode = self._mode
        self._verify_record = None
        self._baseline_record = None
        self._finish_worker()
        if self._closing:
            return  # closeEvent ends the run as cancelled
        run, self._verify_run = self._verify_run, None
        if mode == _MODE_BASELINE:
            self._status.setText("Cancelled. No baseline was created. Nothing was recorded.")
        elif mode == _MODE_VERIFY:
            self._values["Integrity status"].setText("—")
            if run is not None:
                self._end_run(run, END_CANCELLED, then=self._after_cancel_ended)
            else:
                self._after_cancel_ended(None)
        else:
            self._status.setText(
                "Cancelled. No hash was produced."
                + (" Nothing was recorded." if mode == _MODE_REGISTER else "")
            )
        self._update_buttons()

    def _after_cancel_ended(self, problem: str | None) -> None:
        self.refresh_list()
        self._status.setText(
            "Cancelled. No verification result was produced."
            + (
                f" The cancellation could not be recorded ({problem}) The attempt shows as “No completion recorded”."
                if problem
                else " The cancelled attempt is recorded in the history."
            )
        )
        self._update_buttons()

    # -- helpers ---------------------------------------------------------------

    def _show_file_info(self, path: str) -> bool:
        p = Path(path)
        self._values["File name"].setText(p.name or str(p))
        self._values["Location"].setText(str(p.parent))
        try:
            info = os.stat(p)
        except OSError as exc:
            self._status.setText(f"Could not access the file: {exc.strerror or exc}")
            return False
        self._values["Size"].setText(format_size(info.st_size))
        modified = datetime.fromtimestamp(info.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        self._values["Last modified"].setText(modified)
        return True

    def _refresh_file_info(self) -> None:
        """Re-read size and modification time so they describe the file as it is now."""
        try:
            info = os.stat(self._selected_path) if self._selected_path else None
        except OSError:
            info = None
        if info is None:
            self._values["Size"].setText("—")
            self._values["Last modified"].setText("—")
            return
        self._values["Size"].setText(format_size(info.st_size))
        modified = datetime.fromtimestamp(info.st_mtime).strftime("%Y-%m-%d %H:%M:%S")
        self._values["Last modified"].setText(modified)

    def _clear_result(self) -> None:
        for value in self._values.values():
            value.setText("—")
        self._digest.clear()
        self._progress.setValue(0)

    def _update_buttons(self) -> None:
        view = getattr(self, "_history_view", None)
        if view is not None:
            view.set_active_run(self._active_run_id())
        dashboard = getattr(self, "_dashboard", None)
        if dashboard is not None:
            dashboard.set_active_run(self._active_run_id())
        busy = self._busy()
        has_file = self._selected_path is not None
        self._select_button.setEnabled(not busy)
        self._discover_button.setEnabled(not busy)
        self._hidden_checkbox.setEnabled(not busy)
        self._discovery_table.setEnabled(not busy)
        table = self._discovery_table
        selected_files = table.selected_count()
        eligible_selected = len(table.selected_eligible_files())
        can_register = self._has_db and not busy and eligible_selected > 0
        self._register_with_baseline_button.setEnabled(can_register)
        self._register_without_baseline_button.setEnabled(can_register)
        self._select_all_button.setEnabled(not busy and table.eligible_count() > 0)
        self._clear_selection_button.setEnabled(not busy and selected_files > 0)
        text = f"{selected_files:,} selected"
        if eligible_selected != selected_files:
            text += f" · {eligible_selected:,} can be registered"
        self._selection_label.setText(text)
        self._hash_button.setEnabled(has_file and not busy)
        self._register_button.setEnabled(has_file and not busy and self._has_db)
        self._register_nobaseline_button.setEnabled(has_file and not busy and self._has_db)
        self._verify_button.setEnabled(has_file and not busy and self._has_db)
        self._cancel_button.setEnabled(
            busy and not (getattr(self, "_backup_cancel", None) is not None and self._backup_cancel.is_set())
            and not (self._cleanup_thread is not None and self._cleanup_cancel.is_set())
        )
        backup_page = getattr(self, "_backup_view", None)
        if backup_page is not None:
            backup_page.set_window_state(busy=busy, has_db=self._has_db, backup_running=self._backup_cancel is not None)
        self._copy_button.setEnabled(bool(self._digest.text()) and not busy)
        self._opbar.set_busy(busy)  # progress and Cancel appear with the operation, on every page
        self._panel.set_review_available(has_file)
        has_store = self._has_db
        self._list.setEnabled(not busy)  # no conflicting operations while one is running
        self._list_filter_bar.setEnabled(not busy)  # rows stay where they are while a run is saving results
        selected = self._list.selected_records()
        count = len(selected)
        self._list_selection_bar.setVisible(count > 0)
        self._list_selection_label.setText(f"{count:,} selected")
        self._list_verify_button.setEnabled(has_store and not busy and count == 1)
        self._list_verify_button.setVisible(count == 1)
        self._list_verify_selected_button.setEnabled(has_store and not busy and count > 0)
        self._list_verify_all_button.setEnabled(has_store and not busy and self._list.total_count() > 0)
        # Create Baseline is offered only for exactly one selected file that was registered without a baseline.
        can_baseline = has_store and not busy and count == 1 and selected[0].baseline_sha256 is None
        self._list_baseline_button.setEnabled(can_baseline)
        self._list_baseline_button.setVisible(can_baseline)
        self._list_refresh_button.setEnabled(has_store and not busy)
        self._refresh_details(selected)

    def _finish_worker(self) -> None:
        thread, self._thread = self._thread, None
        worker, self._worker = self._worker, None
        if worker is not None:
            worker.deleteLater()
        if thread is not None:
            thread.quit()
            thread.wait()
            thread.deleteLater()

    def closeEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        if not self._closing and self._cleanup_thread is not None:
            # Never closed in the middle of a deletion: the cleanup stops after the backup it is deleting, then the window closes.
            self._cleanup_cancel.set()
            self._close_after_cleanup = True
            event.ignore()
            self._status.setText("Closing: finishing the backup being deleted. The window closes by itself.")
            return
        if not self._closing:
            self._closing = True  # results that arrive after this are discarded, never recorded
            self._age_timer.stop()
            if self._backup_cancel is not None:
                self._backup_cancel.set()  # a running backup is cancelled directly (never queued behind itself); it stops at its next step
            self._auto_cancel.set()  # the start-up check stops reading the destination
            self._backup_view.shutdown()  # cancels a validation; the page ignores anything that arrives later
            if self._batch is not None:
                self._batch.abort()  # cancel, wait for the hashing thread, and emit nothing more
                self._batch = None
            if self._verifier is not None:
                self._verifier.abort()  # stop and wait for the hashing thread, end the run as cancelled, emit nothing
                self._verifier = None
            if self._thread is not None:
                if self._worker is not None:
                    self._worker.request_cancel()
                self._thread.quit()
                self._thread.wait()
            if self._verify_run is not None and self._db is not None:
                # Whatever was hashed but not yet saved is discarded: the attempt ends as cancelled. If even that
                # cannot be written, it simply shows as "No completion recorded"; nothing is ever half-saved.
                run, self._verify_run = self._verify_run, None
                self._db.submit(EndVerification(run, END_CANCELLED), None, must_run=True)
            if self._db is not None:
                self._db.begin_shutdown()  # queued reads are answered "closing"; queued writes still run to their end
                self._db.finish_when_idle()  # the thread stops once every submitted command has been answered
        if self._db is not None and self._db.state is DbState.STOPPED:
            self._db_stopped = True
        if not self._db_stopped:
            # A write may still be running on the database thread: it is never interrupted. Stay open, say why, and
            # close from _on_db_stopped. (A warning is shown if this takes unusually long; nothing is ever forced.)
            event.ignore()
            self._close_pending = True
            self.setWindowTitle(f"Hash-Helper {__version__} — closing")
            self._status.setText("Closing: finishing the database write that is in progress. The window closes by itself.")
            return
        super().closeEvent(event)

    @Slot()
    def _on_db_stopped(self) -> None:
        self._db_stopped = True
        if self._close_pending:
            self._close_pending = False
            QTimer.singleShot(0, self.close)

    @Slot(str)
    def _on_db_warning(self, message: str) -> None:
        self._status.setText(message)

    @Slot(str)
    def _on_db_failed(self, message: str) -> None:
        """The database connection failed for good: say so, and stop offering anything that needs it."""
        if self._closing:
            return
        self._rail.set_footer("Database problem", "Restart Hash-Helper.", ok=False)
        self._status.setText(message)
        self._update_buttons()
