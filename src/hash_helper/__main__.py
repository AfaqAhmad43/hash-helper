"""Application entry point: ``python -m hash_helper``."""

import sys

from PySide6.QtWidgets import QApplication

from .main_window import MainWindow
from .storage import StorageError, Store, default_database_path
from .ui.theme import ThemeManager


def main() -> int:
    app = QApplication(sys.argv)
    theme = ThemeManager(app)  # System / Light / Dark; follows Windows until the user chooses (this session only)
    theme.install()
    store, problem = None, None
    try:
        store = Store.open(default_database_path())
    except StorageError as exc:
        # Report it; never delete or recreate existing data.
        problem = str(exc)
    window = MainWindow(store=store, storage_problem=problem, theme=theme)
    window.show()
    code = app.exec()
    if store is not None:
        store.close()
    return code


if __name__ == "__main__":
    sys.exit(main())
