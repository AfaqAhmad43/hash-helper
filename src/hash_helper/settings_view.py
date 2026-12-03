"""The Settings page: everyday preferences, and where they are stored.

Changes apply immediately and are written as they are made (no Save button). The page changes only the settings file: it
never starts a verification, a scan, a registration or a baseline, and it never issues a database command.
"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QComboBox, QFrame, QLabel, QScrollArea, QVBoxLayout, QWidget

from .settings import (
    AUTO_BACKUP_MAX_DAYS,
    AUTO_BACKUP_MIN_DAYS,
    RETENTION_COUNT_MAX,
    RETENTION_COUNT_MIN,
    RETENTION_DAYS_MAX,
    RETENTION_DAYS_MIN,
    START_DASHBOARD,
    START_FILES,
    THEME_DARK,
    THEME_LIGHT,
    THEME_SYSTEM,
    Settings,
    SettingsStore,
)
from .ui.widgets import Card, CardHeading, CheckBox, InfoBar, WrapText

START_CHOICES = ((START_DASHBOARD, "Dashboard"), (START_FILES, "Registered files"))
INTERVAL_DAYS = (1, 2, 3, 7, 14, 30, 60, 90)  # the usual choices; any stored value from 1 to 90 is shown as it is


def interval_label(days: int) -> str:
    return f"{days} day" if days == 1 else f"{days} days"


KEEP_COUNT_CHOICES = (3, 5, 10, 20, 50, 100)  # the usual choices; any stored value from 1 to 1000 is shown as it is
KEEP_DAYS_CHOICES = (30, 60, 90, 180, 365)  # likewise, 1 to 3650


def keep_count_label(count: int) -> str:
    return f"{count} backup" if count == 1 else f"{count} backups"


THEME_CHOICES = ((THEME_SYSTEM, "Follow system"), (THEME_LIGHT, "Light"), (THEME_DARK, "Dark"))


def _hint(text: str) -> QLabel:
    label = QLabel(text)
    label.setWordWrap(True)
    label.setProperty("role", "secondary")
    return label


class SettingsView(QWidget):
    """Shows and edits a ``SettingsStore``. ``changed`` is emitted with the new settings after each user change."""

    changed = Signal(object)  # Settings

    def __init__(self, store: SettingsStore, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._store = store

        self._load_notice = InfoBar("", "warning")
        self._save_notice = InfoBar("", "warning")
        self._saved_label = QLabel("")
        self._saved_label.setProperty("role", "hint")
        self._saved_label.setAccessibleName("Settings status")

        # Discovery
        self.hidden_checkbox = CheckBox("Include hidden files when discovering a folder")
        self.hidden_checkbox.toggled.connect(self._hidden_toggled)
        discovery = Card()
        discovery.body.addWidget(CardHeading("Discovery"))
        discovery.body.addWidget(self.hidden_checkbox)
        discovery.body.addWidget(_hint(
            "Off by default. This sets the starting state of the “Include hidden files” box on the Folder discovery page. "
            "You can still change that box for a single scan without changing this setting."
        ))

        # Automatic backups
        self.auto_checkbox = CheckBox("Back up automatically when Hash-Helper starts")
        self.auto_checkbox.toggled.connect(self._auto_toggled)
        self.auto_interval = self._combo("Automatic backup interval", tuple((d, interval_label(d)) for d in INTERVAL_DAYS), self._interval_chosen)
        automatic = Card()
        automatic.body.addWidget(CardHeading("Automatic backups"))
        automatic.body.addWidget(self.auto_checkbox)
        automatic.body.addWidget(QLabel("Make a new backup when the newest automatic backup is older than"))
        automatic.body.addWidget(self.auto_interval, 0, Qt.AlignmentFlag.AlignLeft)
        automatic.body.addWidget(_hint(
            "Off by default. It needs the backup destination chosen on the Backup page, and it is checked only when "
            "Hash-Helper starts (never on exit, and never while a restore is pending). An automatic backup is validated "
            "like any other. This never deletes anything."
        ))

        # Retention: only used by "Review cleanup…" on the Backup page. There is no switch because a cleanup is never automatic.
        self.keep_count = self._combo(
            "Backups always kept (newest valid)", tuple((c, keep_count_label(c)) for c in KEEP_COUNT_CHOICES), self._keep_count_chosen)
        self.keep_days = self._combo(
            "Backups always kept (age limit)", tuple((d, interval_label(d)) for d in KEEP_DAYS_CHOICES), self._keep_days_chosen)
        retention = Card()
        retention.body.addWidget(CardHeading("Backup cleanup"))
        retention.body.addWidget(QLabel("Always keep the newest valid backups, up to"))
        retention.body.addWidget(self.keep_count, 0, Qt.AlignmentFlag.AlignLeft)
        retention.body.addWidget(QLabel("and every backup that is not older than"))
        retention.body.addWidget(self.keep_days, 0, Qt.AlignmentFlag.AlignLeft)
        retention.body.addWidget(_hint(
            "Used only by “Review cleanup…” on the Backup page. A cleanup is never automatic: it shows what would be deleted and "
            "waits for your confirmation. Deleted backups are removed permanently, not moved to the Recycle Bin."
        ))

        # Startup
        self.start_combo = self._combo("Page to open at startup", START_CHOICES, self._start_chosen)
        startup = Card()
        startup.body.addWidget(CardHeading("Startup"))
        startup.body.addWidget(QLabel("Open Hash-Helper on"))
        startup.body.addWidget(self.start_combo, 0, Qt.AlignmentFlag.AlignLeft)
        startup.body.addWidget(_hint("Takes effect the next time Hash-Helper starts."))

        # Appearance
        self.theme_combo = self._combo("Theme", THEME_CHOICES, self._theme_chosen)
        appearance = Card()
        appearance.body.addWidget(CardHeading("Appearance"))
        appearance.body.addWidget(QLabel("Theme"))
        appearance.body.addWidget(self.theme_combo, 0, Qt.AlignmentFlag.AlignLeft)
        appearance.body.addWidget(_hint("Follow system uses the Windows light or dark setting and changes with it. Applies immediately."))

        # Storage (information only)
        self.database_text = WrapText("", min_lines=1)
        self.database_text.setAccessibleName("Database location")
        self.settings_text = WrapText("", min_lines=1)
        self.settings_text.setAccessibleName("Settings file location")
        storage = Card()
        storage.body.addWidget(CardHeading("Storage", "Read-only"))
        storage.body.addWidget(QLabel("Database"))
        storage.body.addWidget(self.database_text)
        storage.body.addWidget(QLabel("Settings file"))
        storage.body.addWidget(self.settings_text)
        storage.body.addWidget(_hint(
            "Settings are kept in their own small file next to the database. Registrations, baselines and verification "
            "history are never stored in it."
        ))

        content = QWidget()
        layout = QVBoxLayout(content)
        layout.setContentsMargins(0, 0, 0, 12)
        layout.setSpacing(12)
        layout.addWidget(self._load_notice)
        layout.addWidget(self._save_notice)
        layout.addWidget(discovery)
        layout.addWidget(automatic)
        layout.addWidget(retention)
        layout.addWidget(startup)
        layout.addWidget(appearance)
        layout.addWidget(storage)
        layout.addWidget(self._saved_label)
        layout.addStretch(1)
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
        outer.addWidget(scroll)
        self.refresh()

    @staticmethod
    def _combo(name: str, choices, handler) -> QComboBox:
        combo = QComboBox()
        combo.setAccessibleName(name)
        combo.setMinimumWidth(220)
        for value, label in choices:
            combo.addItem(label, value)
        combo.currentIndexChanged.connect(lambda _index, c=combo: handler(c.currentData()))
        return combo

    # -- showing the store -------------------------------------------------------------------------------------------------

    def refresh(self) -> None:
        """Show the store's settings, paths and notices (without treating it as a change by the user)."""
        settings: Settings = self._store.settings
        for widget, apply in (
            (self.hidden_checkbox, lambda w: w.setChecked(settings.include_hidden)),
            (self.auto_checkbox, lambda w: w.setChecked(settings.auto_backup_enabled)),
            (self.auto_interval, lambda w: self._show_interval(w, settings.auto_backup_interval_days)),
            (self.keep_count, lambda w: self._show_choice(w, settings.retention_keep_count, keep_count_label)),
            (self.keep_days, lambda w: self._show_choice(w, settings.retention_keep_days, interval_label)),
            (self.start_combo, lambda w: w.setCurrentIndex(max(0, w.findData(settings.start_page)))),
            (self.theme_combo, lambda w: w.setCurrentIndex(max(0, w.findData(settings.theme)))),
        ):
            widget.blockSignals(True)
            apply(widget)
            widget.blockSignals(False)
        self.hidden_checkbox.update()
        self.auto_checkbox.update()
        self.database_text.setPlainText(str(self._store.database_path) if self._store.database_path else "No database is open.")
        self.settings_text.setPlainText(
            str(self._store.path) if self._store.path else "Not stored: these settings last only until Hash-Helper closes."
        )
        self._show_notices()

    def _show_notices(self) -> None:
        problem = self._store.load_problem
        self._load_notice.setText(problem or "")
        self._load_notice.setVisible(bool(problem))
        save_problem = self._store.save_problem
        self._save_notice.setText(save_problem or "")
        self._save_notice.setVisible(bool(save_problem))

    # -- user changes ------------------------------------------------------------------------------------------------------

    def _apply(self, **change) -> None:
        saved = self._store.update(**change)
        self._saved_label.setText("Saved." if saved else "")
        self._show_notices()
        self.changed.emit(self._store.settings)

    def _hidden_toggled(self, checked: bool) -> None:
        self._apply(include_hidden=checked)

    @staticmethod
    def _show_choice(combo: QComboBox, value: int, label) -> None:
        if combo.findData(value) < 0:  # a value the file holds that is not one of the usual choices: shown as it is, in order
            position = next((i for i in range(combo.count()) if combo.itemData(i) > value), combo.count())
            combo.insertItem(position, label(value), value)
        combo.setCurrentIndex(combo.findData(value))

    @classmethod
    def _show_interval(cls, combo: QComboBox, days: int) -> None:
        cls._show_choice(combo, days, interval_label)

    def _auto_toggled(self, checked: bool) -> None:
        self._apply(auto_backup_enabled=checked)

    def _interval_chosen(self, value) -> None:
        if isinstance(value, int) and AUTO_BACKUP_MIN_DAYS <= value <= AUTO_BACKUP_MAX_DAYS:
            self._apply(auto_backup_interval_days=value)

    def _keep_count_chosen(self, value) -> None:
        if isinstance(value, int) and RETENTION_COUNT_MIN <= value <= RETENTION_COUNT_MAX:
            self._apply(retention_keep_count=value)

    def _keep_days_chosen(self, value) -> None:
        if isinstance(value, int) and RETENTION_DAYS_MIN <= value <= RETENTION_DAYS_MAX:
            self._apply(retention_keep_days=value)

    def _start_chosen(self, value) -> None:
        self._apply(start_page=value)

    def _theme_chosen(self, value) -> None:
        self._apply(theme=value)

    def show_theme(self, theme_value: str) -> None:
        """Reflect a theme change made elsewhere (the View menu) without writing it again."""
        index = self.theme_combo.findData(theme_value)
        if index >= 0 and index != self.theme_combo.currentIndex():
            self.theme_combo.blockSignals(True)
            self.theme_combo.setCurrentIndex(index)
            self.theme_combo.blockSignals(False)
