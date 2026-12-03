"""Application preferences: three everyday settings kept in a small ``settings.json`` beside the database.

* The file lives in the same per-user data folder as the database (derived from it, never a separate hard-coded path).
* It holds UI preferences only. Nothing here touches SQLite, a registered file or a baseline: this module reads and writes its
  own file and nothing else.
* It is read once, at startup. A change is written when it is made (no Save button), atomically: the new content goes to a
  temporary file next to the real one and then replaces it, so a failure never destroys the previous valid file.
* Anything unexpected falls back to the defaults: a missing file is normal, a damaged one is reported on the Settings page,
  unknown keys and values of the wrong type are ignored one by one.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, replace
from pathlib import Path

SETTINGS_FILE_NAME = "settings.json"
FORMAT_VERSION = 1  # bumped only if a later version has to change the meaning of a stored key

START_DASHBOARD = "dashboard"
START_FILES = "files"
AUTO_BACKUP_MIN_DAYS, AUTO_BACKUP_MAX_DAYS = 1, 90
RETENTION_COUNT_MIN, RETENTION_COUNT_MAX, RETENTION_COUNT_DEFAULT = 1, 1000, 10
RETENTION_DAYS_MIN, RETENTION_DAYS_MAX, RETENTION_DAYS_DEFAULT = 1, 3650, 90
START_PAGES = (START_DASHBOARD, START_FILES)  # Settings can never be the page the application opens on

THEME_SYSTEM = "system"
THEME_LIGHT = "light"
THEME_DARK = "dark"
THEMES = (THEME_SYSTEM, THEME_LIGHT, THEME_DARK)


@dataclass(frozen=True)
class Settings:
    include_hidden: bool = False  # the starting state of the Discovery page's "Include hidden files" box
    start_page: str = START_DASHBOARD  # the page the next start opens on
    theme: str = THEME_SYSTEM  # follow Windows, or always Light / Dark
    backup_destination: str | None = None  # the one folder backups are made in (none chosen yet)
    auto_backup_enabled: bool = False  # opt-in: back up automatically at start-up when one is due
    auto_backup_interval_days: int = 7  # how many days after the last valid automatic backup the next one is due
    # Retention: what a cleanup keeps. There is no on/off switch: a cleanup is never automatic, only previewed and confirmed.
    retention_keep_count: int = RETENTION_COUNT_DEFAULT  # the newest valid backups that are always kept
    retention_keep_days: int = RETENTION_DAYS_DEFAULT  # a backup this many days old or younger is always kept

    def to_json(self) -> dict:
        document = {
            "version": FORMAT_VERSION,
            "include_hidden": self.include_hidden,
            "start_page": self.start_page,
            "theme": self.theme,
        }
        if self.backup_destination is not None:
            document["backup_destination"] = self.backup_destination
        document["auto_backup_enabled"] = self.auto_backup_enabled
        document["auto_backup_interval_days"] = self.auto_backup_interval_days
        document["retention_keep_count"] = self.retention_keep_count
        document["retention_keep_days"] = self.retention_keep_days
        return document


def settings_path_for(database_path: str | os.PathLike[str]) -> Path:
    """Where the settings file lives: beside the database, in the same data folder."""
    return Path(database_path).parent / SETTINGS_FILE_NAME


def _int_between(value: object, low: int, high: int) -> bool:
    return isinstance(value, int) and not isinstance(value, bool) and low <= value <= high


def parse_settings(data: object) -> Settings:
    """The settings in a decoded document. A key that is missing, unknown, or of the wrong type keeps its default."""
    defaults = Settings()
    if not isinstance(data, dict):
        return defaults
    hidden = data.get("include_hidden")
    start = data.get("start_page")
    theme = data.get("theme")
    destination = data.get("backup_destination")
    auto = data.get("auto_backup_enabled")
    days = data.get("auto_backup_interval_days")
    keep_count = data.get("retention_keep_count")
    keep_days = data.get("retention_keep_days")
    return Settings(
        include_hidden=hidden if isinstance(hidden, bool) else defaults.include_hidden,
        start_page=start if isinstance(start, str) and start in START_PAGES else defaults.start_page,
        theme=theme if isinstance(theme, str) and theme in THEMES else defaults.theme,
        backup_destination=destination if isinstance(destination, str) and 0 < len(destination) <= 4096 else None,
        auto_backup_enabled=auto if isinstance(auto, bool) else defaults.auto_backup_enabled,
        auto_backup_interval_days=(
            days if isinstance(days, int) and not isinstance(days, bool) and AUTO_BACKUP_MIN_DAYS <= days <= AUTO_BACKUP_MAX_DAYS
            else defaults.auto_backup_interval_days),
        retention_keep_count=(
            keep_count if _int_between(keep_count, RETENTION_COUNT_MIN, RETENTION_COUNT_MAX) else defaults.retention_keep_count),
        retention_keep_days=(
            keep_days if _int_between(keep_days, RETENTION_DAYS_MIN, RETENTION_DAYS_MAX) else defaults.retention_keep_days),
    )


class SettingsStore:
    """The current settings and the file they are kept in.

    ``path`` is ``None`` for a store that is not backed by a file (a window built without one): its changes last for the
    session only, and it says so.
    """

    def __init__(self, path: str | os.PathLike[str] | None = None, *, database_path: str | os.PathLike[str] | None = None) -> None:
        self.path = Path(path) if path is not None else None
        self.database_path = Path(database_path) if database_path is not None else None
        self.settings = Settings()
        self.load_problem: str | None = None  # why the file could not be used (shown on the Settings page), if it could not
        self.save_problem: str | None = None  # why the last change could not be written, if it could not

    @classmethod
    def for_database(cls, database_path: str | os.PathLike[str]) -> SettingsStore:
        """The store for the application's own database: its file is beside the database. Reads the file once."""
        store = cls(settings_path_for(database_path), database_path=database_path)
        store.load()
        return store

    @property
    def persistent(self) -> bool:
        return self.path is not None

    def load(self) -> None:
        self.settings = Settings()
        self.load_problem = None
        if self.path is None:
            return
        try:
            raw = self.path.read_bytes()
        except FileNotFoundError:
            return  # no file yet: the defaults, and nothing is wrong
        except OSError as exc:
            self.load_problem = f"The settings file could not be read ({exc.strerror or exc}). The defaults are in use."
            return
        try:
            data = json.loads(raw.decode("utf-8"))
        except (UnicodeDecodeError, ValueError):
            data = None
        version = data.get("version") if isinstance(data, dict) else None
        if not isinstance(data, dict) or isinstance(version, bool) or not isinstance(version, int):
            self.load_problem = (
                "The settings file is damaged or not in a format Hash-Helper recognizes, so the defaults are in use. "
                "It is replaced the next time you change a setting."
            )
            return
        self.settings = parse_settings(data)
        if version > FORMAT_VERSION:
            self.load_problem = (
                "The settings file was saved by a newer version of Hash-Helper. Only the settings this version knows "
                "are used, and changing one here rewrites the file in this version's format."
            )

    def update(self, **changes) -> bool:
        """Apply a change and write it. Returns whether it was saved; the change stays in effect for this session either way."""
        self.settings = replace(self.settings, **changes)
        return self.save()

    def save(self) -> bool:
        self.save_problem = None
        if self.path is None:
            self.save_problem = "These settings are not stored in a file, so they last only until Hash-Helper closes."
            return False
        temporary = self.path.with_name(self.path.name + ".tmp")
        try:
            self.path.parent.mkdir(parents=True, exist_ok=True)
            with open(temporary, "w", encoding="utf-8", newline="\n") as handle:
                json.dump(self.settings.to_json(), handle, indent=2)
                handle.write("\n")
                handle.flush()
                os.fsync(handle.fileno())
            os.replace(temporary, self.path)
        except OSError as exc:
            try:
                temporary.unlink()
            except OSError:
                pass
            self.save_problem = (
                f"The change could not be saved ({exc.strerror or exc}). It applies for now but will not be remembered "
                "the next time Hash-Helper starts."
            )
            return False
        self.load_problem = None  # the file now holds valid settings
        return True
