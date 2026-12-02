"""Application entry point: ``python -m hash_helper``."""

import sys

from PySide6.QtWidgets import QApplication

from .dbthread import Database
from .main_window import MainWindow
from .settings import SettingsStore
from .storage import StorageError, Store, default_database_path
from .ui.theme import ThemeManager


def open_database() -> tuple[Database | None, str | None]:
    """The startup handover to the database thread.

    ``Store.open`` runs here, on the UI thread, before any window exists: it creates the schema, or migrates an older one
    (after first making a validated safety copy in ``pre-migration-backups`` beside the database; without that copy no
    migration runs), and validates the structure. That connection is then closed
    and the database thread opens the file itself (the same structure and protection checks, no migration work left to
    do), so from here on the thread owns the only connection and the UI thread never touches the database directly.
    """
    path = default_database_path()
    try:
        store = Store.open(path)
        migrated_from = store.migrated_from
        store.close()
        database = Database(path, migrated_from=migrated_from)
        database.start()
    except StorageError as exc:
        # Report it; never delete or recreate existing data.
        return None, str(exc)
    return database, None


def main() -> int:
    app = QApplication(sys.argv)
    theme = ThemeManager(app)  # System / Light / Dark; follows Windows until the user chooses (this session only)
    theme.install()
    database, problem = open_database()
    if database is not None:
        # A safety net for a quit that did not come through the window: wait for the database thread (never force it).
        app.aboutToQuit.connect(lambda: database.shutdown_blocking(lambda message: print(message, file=sys.stderr)))
    settings_store = SettingsStore.for_database(default_database_path())  # read once, from beside the database
    window = MainWindow(database=database, storage_problem=problem, theme=theme, settings_store=settings_store)
    window.show()
    return app.exec()


if __name__ == "__main__":
    sys.exit(main())
