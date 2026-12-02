"""The theme engine: System / Light / Dark, built from the design tokens.

* One Fusion style, one palette and one global style sheet, all generated from ``tokens``.
* ``System`` follows the Windows app-colour setting live; ``Light`` and ``Dark`` are session choices
  (the choice is saved by the Settings page, in settings.json, and applied at startup). Forcing a scheme also flips the
  native title bar, because Qt tells Windows (DWM) which one the window uses.
* Windows high contrast is honoured: the custom theme steps aside and the system's own colours are used.
* Native dialogs (the file pickers) follow Windows, not this choice.
"""

from __future__ import annotations

import ctypes
import sys
from enum import Enum

from PySide6.QtCore import QEvent, QObject, Qt, Signal
from PySide6.QtGui import QColor, QFontDatabase, QPalette
from PySide6.QtWidgets import QApplication

from . import tokens as tk
from .tokens import DARK, LIGHT, Tokens

_FONT_UI = '"Segoe UI Variable Text", "Segoe UI"'
_FONT_DISPLAY = '"Segoe UI Variable Display", "Segoe UI Variable Text", "Segoe UI"'


class ThemeMode(Enum):
    SYSTEM = "system"
    LIGHT = "light"
    DARK = "dark"


def monospace_family() -> str:
    """Cascadia Mono where installed, else Consolas, else the system's fixed-width font."""
    families = set(QFontDatabase.families())
    for candidate in ("Cascadia Mono", "Consolas"):
        if candidate in families:
            return candidate
    return QFontDatabase.systemFont(QFontDatabase.SystemFont.FixedFont).family()


def high_contrast_active() -> bool:
    """True while Windows high contrast is on (always False elsewhere)."""
    if sys.platform != "win32":
        return False

    class HIGHCONTRASTW(ctypes.Structure):
        _fields_ = [("cbSize", ctypes.c_uint), ("dwFlags", ctypes.c_uint), ("lpszDefaultScheme", ctypes.c_wchar_p)]

    info = HIGHCONTRASTW()
    info.cbSize = ctypes.sizeof(info)
    try:
        ok = ctypes.windll.user32.SystemParametersInfoW(0x0042, info.cbSize, ctypes.byref(info), 0)  # SPI_GETHIGHCONTRAST
    except OSError:
        return False
    return bool(ok) and bool(info.dwFlags & 0x1)  # HCF_HIGHCONTRASTON


def build_palette(t: Tokens) -> QPalette:
    palette = QPalette()
    roles = {
        QPalette.ColorRole.Window: t.window,
        QPalette.ColorRole.WindowText: t.text,
        QPalette.ColorRole.Base: t.surface,
        QPalette.ColorRole.AlternateBase: t.surface_subtle,
        QPalette.ColorRole.Text: t.text,
        QPalette.ColorRole.Button: t.surface,
        QPalette.ColorRole.ButtonText: t.text,
        QPalette.ColorRole.BrightText: t.text,
        QPalette.ColorRole.ToolTipBase: t.surface,
        QPalette.ColorRole.ToolTipText: t.text,
        QPalette.ColorRole.PlaceholderText: t.text_muted,
        QPalette.ColorRole.Highlight: t.selected,
        QPalette.ColorRole.HighlightedText: t.text,
        QPalette.ColorRole.Link: t.accent,
        QPalette.ColorRole.LinkVisited: t.accent,
        QPalette.ColorRole.Accent: t.accent,
        QPalette.ColorRole.Light: t.surface,
        QPalette.ColorRole.Midlight: t.hairline,
        QPalette.ColorRole.Mid: t.border_control,
        QPalette.ColorRole.Dark: t.border_control,
        QPalette.ColorRole.Shadow: t.hairline,
    }
    for role, colour in roles.items():
        palette.setColor(role, QColor(colour))
    for role in (QPalette.ColorRole.WindowText, QPalette.ColorRole.Text, QPalette.ColorRole.ButtonText):
        palette.setColor(QPalette.ColorGroup.Disabled, role, QColor(t.disabled_text))
    palette.setColor(QPalette.ColorGroup.Disabled, QPalette.ColorRole.Highlight, QColor(t.hover))
    return palette


# The style sheet is written with @name placeholders that are replaced by token values, so that the rules read
# like CSS and contain no literal colours.
_QSS = """
QWidget { font-family: @font_ui; font-size: 9.5pt; }
QMainWindow, QDialog, QMessageBox { background: @window; }
QToolTip { background: @surface; color: @text; border: 1px solid @border_control; padding: 4px 6px; }
[mono="true"] { font-family: @mono; }

QMenuBar { background: @rail; color: @text; padding: 2px 6px; border-bottom: 1px solid @hairline; }
QMenuBar::item { padding: 5px 10px; border-radius: 6px; background: transparent; }
QMenuBar::item:selected { background: @hover; }
QMenu { background: @surface; color: @text; border: 1px solid @hairline; border-radius: @radius_md; padding: 4px; }
QMenu::item { padding: 6px 24px 6px 14px; border-radius: 6px; }
QMenu::item:selected { background: @selected; }
QMenu::item:disabled { color: @disabled_text; }
QMenu::separator { height: 1px; background: @hairline; margin: 4px 6px; }
QMenu::indicator { width: 14px; height: 14px; }

QPushButton { min-height: 32px; padding: 0 14px; border: 1px solid @border_strong; border-radius: @radius_sm;
  background: @surface; color: @text; font-weight: 500; }
QPushButton:hover { background: @hover; }
QPushButton:pressed { background: @selected; }
QPushButton:focus { border: 2px solid @accent; padding: 0 13px; }
QPushButton:disabled { color: @disabled_text; border-color: @hairline; background: @surface_subtle; }
QPushButton[role="primary"] { background: @accent; color: @accent_text; border-color: @accent; font-weight: 600; }
QPushButton[role="primary"]:hover { background: @accent_hover; border-color: @accent_hover; }
QPushButton[role="primary"]:pressed { background: @accent_pressed; border-color: @accent_pressed; }
QPushButton[role="primary"]:focus { border: 2px solid @text; padding: 0 13px; }
QPushButton[role="primary"]:disabled { background: @surface_subtle; color: @disabled_text; border-color: @hairline; }
QPushButton[role="ghost"] { background: transparent; border-color: transparent; color: @text_secondary; }
QPushButton[role="ghost"]:hover { background: @hover; color: @text; }
QPushButton[role="danger"] { background: @changed_fg; color: @window; border-color: @changed_fg; font-weight: 600; }

QLineEdit, QComboBox { min-height: 32px; padding: 0 10px; border: 1px solid @border_control; border-radius: @radius_sm;
  background: @surface; color: @text; selection-background-color: @selected; selection-color: @text; }
QLineEdit:hover, QComboBox:hover { border-color: @text_muted; }
QLineEdit:focus, QComboBox:focus, QComboBox:on { border: 2px solid @accent; padding: 0 9px; }
QLineEdit:disabled, QComboBox:disabled { color: @disabled_text; border-color: @hairline; background: @surface_subtle; }
QLineEdit[readOnly="true"] { background: @surface_subtle; }
QComboBox QAbstractItemView { background: @surface; color: @text; border: 1px solid @hairline; outline: 0;
  selection-background-color: @selected; selection-color: @text; padding: 2px; }
QCheckBox { spacing: 8px; color: @text; }
QCheckBox:disabled { color: @disabled_text; }

QLabel { background: transparent; }
QLabel[role="hint"] { color: @text_muted; }
QLabel[role="secondary"] { color: @text_secondary; }
QLabel[role="caption"] { color: @text_muted; font-size: 8pt; }
QLabel[role="error"] { color: @changed_fg; }
QLabel[role="h2"] { font-family: @font_display; font-weight: 600; font-size: 11pt; }
QLabel[role="stat"] { font-family: @font_display; font-weight: 600; font-size: 20pt; color: @text; }
QLabel[role="crumb"] { color: @text_muted; font-size: 8.5pt; }
QLabel[role="page-title"] { font-family: @font_display; font-weight: 600; font-size: 19pt; color: @text; }
QLabel[role="card-title"] { font-family: @font_display; font-weight: 600; font-size: 11pt; color: @text; }
QLabel[role="group"] { color: @text_muted; font-size: 8pt; font-weight: 600; padding: 10px 10px 4px 10px; }
QLabel[role="foot-title"] { color: @text; font-weight: 600; font-size: 9pt; }

#Rail { background: @rail; border: 0; border-right: 1px solid @hairline; }
#BrandName { font-family: @font_display; font-weight: 700; font-size: 11.5pt; color: @text; }
#BrandMark { background: @accent_tint; border-radius: @radius_md; }
#RailFoot { background: @surface_subtle; border: 1px solid @hairline; border-radius: @radius_md; }
#StatusDot { border-radius: 4px; background: @text_muted; }
#StatusDot[ok="true"] { background: @text_secondary; }
QPushButton[nav="true"] { min-height: 34px; text-align: left; padding: 0 10px; border: 0; border-radius: @radius_md;
  background: transparent; color: @text_secondary; font-weight: 500; }
QPushButton[nav="true"]:hover { background: @hover; color: @text; }
QPushButton[nav="true"]:checked { background: @accent_tint; color: @text; font-weight: 600; border-left: 3px solid @accent;
  padding-left: 7px; }
QPushButton[nav="true"]:focus { border: 2px solid @accent; padding: 0 8px; }
QPushButton[nav="true"][compact="true"] { padding: 0; text-align: center; }
QPushButton[nav="true"][compact="true"]:checked { padding-left: 0; }

#SelectionBar { background: @accent_tint; border: 1px solid @accent; border-radius: @radius_md; }
#SelectionBar QLabel { background: transparent; color: @text; }
#IconBadge { background: @accent_tint; border-radius: 22px; }

QPushButton[seg="true"] { min-height: 26px; padding: 0 12px; border: 1px solid @border_strong; border-radius: @radius_sm;
  background: @surface; color: @text_secondary; font-weight: 500; }
QPushButton[seg="true"]:hover { background: @hover; color: @text; }
QPushButton[seg="true"]:checked { background: @accent; color: @accent_text; border-color: @accent; font-weight: 600; }
QPushButton[seg="true"]:focus { border: 2px solid @accent; padding: 0 11px; }
QPushButton[seg="true"]:checked:focus { border: 2px solid @text; }
QPushButton[seg="true"]:disabled { color: @disabled_text; background: @surface_subtle; border-color: @hairline; }

QPlainTextEdit { background: @surface_subtle; color: @text; border: 1px solid @border_control; border-radius: @radius_sm;
  padding: 2px 6px; selection-background-color: @selected; selection-color: @text; }
QPlainTextEdit[plain="true"] { background: transparent; border: 0; padding: 0; }
QPlainTextEdit[title="true"] { font-family: @font_display; font-weight: 600; font-size: 11pt; }
QScrollArea { background: transparent; border: 0; }
#OperationBar[busy="true"] { background: @surface; border: 1px solid @hairline; border-radius: @radius_md; }
#OperationBar QLabel { background: transparent; }

QGroupBox { border: 0; margin: 0; padding: 0; background: transparent; }
QGroupBox::title { height: 0; width: 0; margin: 0; padding: 0; color: transparent; }

QTableView, QTableWidget { background: @surface; color: @text; border: 0; gridline-color: transparent;
  selection-background-color: transparent; selection-color: @text; outline: 0; }
QTableView:focus, QTableWidget:focus { border: 0; }
QTableView:disabled, QTableWidget:disabled { color: @disabled_text; }
QHeaderView { background: @surface; border: 0; }
QHeaderView::section { background: @surface; color: @text_muted; border: 0; border-bottom: 1px solid @border_strong;
  padding: 0 12px; min-height: 30px; font-weight: 600; font-size: 8.5pt; }
QHeaderView::section:hover { color: @text; background: @hover; }
QTableCornerButton::section { background: @surface; border: 0; }

QScrollBar:vertical { background: transparent; width: 12px; margin: 2px; }
QScrollBar:horizontal { background: transparent; height: 12px; margin: 2px; }
QScrollBar::handle { background: @scroll_handle; border-radius: 4px; min-height: 28px; min-width: 28px; }
QScrollBar::handle:hover { background: @scroll_handle_hover; }
QScrollBar::add-line, QScrollBar::sub-line { width: 0; height: 0; }
QScrollBar::add-page, QScrollBar::sub-page { background: transparent; }

QProgressBar { border: 0; border-radius: 3px; background: @hairline; min-height: 6px; max-height: 6px; text-align: center; }
QProgressBar::chunk { background: @accent; border-radius: 3px; }

QSplitter::handle { background: transparent; }
QSplitter::handle:vertical { height: 8px; }

#InfoBar { border-radius: @radius_md; border: 1px solid @hairline; background: @surface; }
#InfoBar QLabel { background: transparent; color: @text; }
#InfoBar[level="info"] { background: @accent_tint; border-color: @accent_tint; }
#InfoBar[level="warning"] { background: @warning_tint; border-color: @warning_tint; }
#InfoBar[level="error"] { background: @changed_tint; border-color: @changed_tint; }
"""


def _replacements(t: Tokens) -> dict[str, str]:
    values = {
        "font_ui": _FONT_UI,
        "font_display": _FONT_DISPLAY,
        "mono": f'"{monospace_family()}"',
        "radius_sm": f"{tk.RADIUS_SM}px",
        "radius_md": f"{tk.RADIUS_MD}px",
        "changed_fg": t.status[tk.CHANGED].fg,
        "changed_tint": t.status[tk.CHANGED].tint,
        "warning_tint": t.status[tk.WARNING].tint,
    }
    for name in (
        "window", "surface", "surface_subtle", "rail", "hover", "selected", "hairline", "border_strong", "border_control", "text",
        "text_secondary", "text_muted", "disabled_text", "accent", "accent_hover", "accent_pressed", "accent_text",
        "accent_tint", "scroll_handle", "scroll_handle_hover",
    ):
        values[name] = getattr(t, name)
    return values


def build_qss(t: Tokens) -> str:
    sheet = _QSS
    for name, value in sorted(_replacements(t).items(), key=lambda item: -len(item[0])):  # longest first
        sheet = sheet.replace("@" + name, value)
    return sheet


class _Notifier(QObject):
    """Lets widgets hear about theme changes without needing to know which manager (if any) is installed."""

    changed = Signal(object)


notifier = _Notifier()


class ThemeManager(QObject):
    """Owns the current theme. ``changed`` is emitted (with the new tokens) whenever it is (re)applied."""

    changed = Signal(object)

    def __init__(self, app: QApplication | None = None, *, system_scheme=None, high_contrast=None) -> None:
        super().__init__()
        self._app = app or QApplication.instance()
        self._native_style = self._app.style().objectName()
        self._system_scheme = system_scheme or (lambda: self._app.styleHints().colorScheme())
        self._high_contrast = high_contrast or high_contrast_active
        self._mode = ThemeMode.SYSTEM
        self._tokens = LIGHT
        self._resolved = "light"
        self._installed = False
        self._applying = False  # apply() sets the colour scheme, which makes Qt send ThemeChange: do not react to our own
        self._forced: Qt.ColorScheme | None = None
        self._fusion = False

    # -- state -----------------------------------------------------------------------------------------------------------

    @property
    def mode(self) -> ThemeMode:
        return self._mode

    @property
    def tokens(self) -> Tokens:
        return self._tokens

    @property
    def forced_scheme(self):
        """The colour scheme asked of Qt (Light or Dark for a session choice, Unknown to follow Windows)."""
        return self._forced

    @property
    def uses_fusion(self) -> bool:
        return self._fusion

    @property
    def resolved(self) -> str:
        """``light``, ``dark`` or ``high_contrast`` (what is actually on screen)."""
        return self._resolved

    # -- control ---------------------------------------------------------------------------------------------------------

    def install(self) -> None:
        """Take over the application's look and follow the system theme while the mode is System."""
        global _current
        _current = self
        if not self._installed:
            self._installed = True
            self._use_style(True)
            self._app.styleHints().colorSchemeChanged.connect(self._on_system_scheme_changed)
            self._app.installEventFilter(self)
            from . import icons  # lazy: icons imports this module

            self.changed.connect(icons.refresh_bound_icons)
        self.apply()

    def uninstall(self) -> None:
        """Give the application back its native look (used when a test or a caller is finished)."""
        global _current
        if self._installed:
            self._app.styleHints().colorSchemeChanged.disconnect(self._on_system_scheme_changed)
            self._app.removeEventFilter(self)
            self._installed = False
        self._app.styleHints().setColorScheme(Qt.ColorScheme.Unknown)
        self._app.setStyleSheet("")
        self._use_style(False)
        self._app.setPalette(self._app.style().standardPalette())
        self._forced = None
        if _current is self:
            _current = None

    def set_mode(self, mode: ThemeMode) -> None:
        if mode is self._mode and self._installed:
            return
        self._mode = mode
        self.apply()

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 (Qt naming)
        if event.type() == QEvent.Type.ThemeChange and obj is self._app and self._mode is ThemeMode.SYSTEM:
            self.apply()
        return False

    # -- internals -------------------------------------------------------------------------------------------------------

    def _use_style(self, fusion: bool) -> None:
        if fusion is not self._fusion:
            self._app.setStyle("Fusion" if fusion else self._native_style)
            self._fusion = fusion

    def _on_system_scheme_changed(self, *_args) -> None:
        if self._mode is ThemeMode.SYSTEM:
            self.apply()

    def _resolve_dark(self) -> bool:
        if self._mode is ThemeMode.LIGHT:
            return False
        if self._mode is ThemeMode.DARK:
            return True
        return self._system_scheme() == Qt.ColorScheme.Dark  # Unknown counts as light

    def apply(self) -> None:
        if self._applying:
            return
        self._applying = True
        try:
            self._apply()
        finally:
            self._applying = False
        self.changed.emit(self._tokens)
        notifier.changed.emit(self._tokens)

    def _apply(self) -> None:
        hints = self._app.styleHints()
        forced = {ThemeMode.LIGHT: Qt.ColorScheme.Light, ThemeMode.DARK: Qt.ColorScheme.Dark}.get(
            self._mode, Qt.ColorScheme.Unknown
        )
        if forced != self._forced:
            hints.setColorScheme(forced)  # also tells Windows which title bar this window should have (Unknown: the system's)
            self._forced = forced
        if self._high_contrast():
            self._resolved = "high_contrast"
            self._tokens = DARK if self._resolve_dark() else LIGHT
            self._app.setStyleSheet("")
            self._use_style(False)
            self._app.setPalette(self._app.style().standardPalette())
        else:
            dark = self._resolve_dark()
            self._tokens = DARK if dark else LIGHT
            self._resolved = self._tokens.name
            self._use_style(True)
            self._app.setPalette(build_palette(self._tokens))
            self._app.setStyleSheet(build_qss(self._tokens))


_current: ThemeManager | None = None


def manager() -> ThemeManager | None:
    return _current


def tokens() -> Tokens:
    """The tokens now in effect (the light ones when no theme is installed, for example in unit tests)."""
    return _current.tokens if _current is not None else LIGHT
