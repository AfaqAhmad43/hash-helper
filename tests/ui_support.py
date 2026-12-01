"""Shared helpers for the UI tests: a theme manager that never touches the real system and always cleans up."""

import pytest
from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication

from hash_helper.ui.theme import ThemeManager


class FakeSystem:
    """A stand-in for Windows: the colour scheme and the high-contrast flag are whatever the test says."""

    def __init__(self, scheme=Qt.ColorScheme.Light, high_contrast=False):
        self.scheme = scheme
        self.high_contrast = high_contrast


@pytest.fixture(scope="session")
def app():
    return QApplication.instance() or QApplication([])


@pytest.fixture
def system():
    return FakeSystem()


@pytest.fixture
def manager(app, system):
    m = ThemeManager(app, system_scheme=lambda: system.scheme, high_contrast=lambda: system.high_contrast)
    m.install()
    yield m
    m.uninstall()
