import os

import pytest

# Tests never open real windows: use Qt's offscreen platform.
os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")


@pytest.fixture(autouse=True)
def isolated_user_data(tmp_path_factory, monkeypatch):
    """Point every default data location at a disposable folder.

    Even a test that forgets to pass its own database path can therefore never
    read or write the real %LOCALAPPDATA%\\Hash-Helper user data.
    """
    sandbox = tmp_path_factory.mktemp("userdata")
    monkeypatch.setenv("HASH_HELPER_DATA_DIR", str(sandbox / "hash-helper-data"))
    monkeypatch.setenv("LOCALAPPDATA", str(sandbox / "localappdata"))
    yield sandbox


@pytest.fixture(autouse=True)
def dispose_top_level_widgets():
    """Delete every top-level widget a test left behind.

    Many tests build windows and tables without keeping a reference. Left alive, they pile up across the session
    (hundreds of windows), which slows every later application-wide operation, such as a theme change restyling
    every widget, from milliseconds to minutes.
    """
    yield
    try:
        from PySide6.QtCore import QCoreApplication, QEvent
        from PySide6.QtWidgets import QApplication
    except ImportError:  # pragma: no cover
        return
    if QApplication.instance() is None:
        return
    for widget in QApplication.topLevelWidgets():
        widget.hide()
        widget.deleteLater()
    QCoreApplication.sendPostedEvents(None, QEvent.Type.DeferredDelete)
