"""Small themed widgets used by the screens: an inline notice (InfoBar) and an empty state."""

from __future__ import annotations

from PySide6.QtCore import QSize, Qt
from PySide6.QtGui import QIcon
from PySide6.QtWidgets import QBoxLayout, QFrame, QHBoxLayout, QLabel, QSizePolicy, QSpacerItem, QWidget

from .icons import bind_icon

_LEVELS = {
    "info": ("info", "accent"),
    "warning": ("triangle-exclamation-point", "status:warning"),
    "error": ("circle-x", "status:changed"),
    "neutral": ("info", "text_muted"),
}


def repolish(widget: QWidget) -> None:
    """Re-apply the style sheet after a property such as ``role`` or ``mono`` was set on a widget that is already polished."""
    widget.style().unpolish(widget)
    widget.style().polish(widget)


class IconLabel(QLabel):
    """A label that shows a QIcon (so that ``bind_icon`` can keep it in step with the theme)."""

    def __init__(self, size: int = 18, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._size = size
        self.setFixedSize(size + 2, size + 2)
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)

    def set_size(self, size: int) -> None:
        self._size = size
        self.setFixedSize(size + 2, size + 2)

    def setIcon(self, icon: QIcon) -> None:  # noqa: N802 (Qt naming)
        self.setPixmap(icon.pixmap(QSize(self._size, self._size)))


class InfoBar(QFrame):
    """An inline notice: an icon and a sentence on a tinted surface. Levels: info, warning, error, neutral."""

    def __init__(self, text: str = "", level: str = "info", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("InfoBar")
        self.setAccessibleName("Notice")
        self._icon = IconLabel(18)
        self._label = QLabel(text)
        self._label.setWordWrap(True)
        self._label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(12, 9, 12, 9)
        layout.setSpacing(10)
        layout.addWidget(self._icon, 0, Qt.AlignmentFlag.AlignTop)
        layout.addWidget(self._label, 1)
        self._level = ""
        self.set_level(level)

    def text(self) -> str:
        return self._label.text()

    def setText(self, text: str) -> None:  # noqa: N802 (Qt naming)
        self._label.setText(text)

    def level(self) -> str:
        return self._level

    def set_level(self, level: str) -> None:
        if level not in _LEVELS:
            raise ValueError(f"unknown level {level!r}")
        self._level = level
        self.setProperty("level", level)
        name, role = _LEVELS[level]
        bind_icon(self._icon, name, role, 18)
        self.style().unpolish(self)
        self.style().polish(self)


class EmptyState(QWidget):
    """What a screen shows when there is nothing to list: an icon, an optional title and one helpful sentence.

    Compact: one left-aligned line (a note above a table). Not compact: a centred block that fills the space.
    """

    def __init__(self, text: str = "", *, title: str = "", icon: str = "folder-search", compact: bool = False,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("EmptyState")
        self._icon_name = icon
        self._icon = IconLabel(16)
        self._title = QLabel(title)
        self._title.setProperty("role", "h2")
        self._title.setVisible(bool(title))
        self._body = QLabel(text)
        self._body.setProperty("role", "hint")
        self._body.setWordWrap(True)
        self._top = QSpacerItem(0, 0, QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Expanding)
        self._bottom = QSpacerItem(0, 0, QSizePolicy.Policy.Minimum, QSizePolicy.Policy.Expanding)
        self._layout = QBoxLayout(QBoxLayout.Direction.TopToBottom, self)
        self._layout.addItem(self._top)
        self._layout.addWidget(self._icon)
        self._layout.addWidget(self._title)
        self._layout.addWidget(self._body, 1)
        self._layout.addItem(self._bottom)
        self._compact = None
        self.set_compact(compact)
        self.set_icon(icon)

    def is_compact(self) -> bool:
        return bool(self._compact)

    def set_compact(self, compact: bool) -> None:
        if compact is self._compact:
            return
        self._compact = compact
        fixed = QSizePolicy.Policy.Fixed
        expanding = QSizePolicy.Policy.Expanding
        if compact:
            self._layout.setDirection(QBoxLayout.Direction.LeftToRight)
            self._layout.setContentsMargins(2, 2, 2, 2)
            self._layout.setSpacing(8)
            self._top.changeSize(0, 0, fixed, fixed)
            self._bottom.changeSize(0, 0, fixed, fixed)
            self._layout.setAlignment(self._icon, Qt.AlignmentFlag.AlignTop)
            self._layout.setAlignment(self._title, Qt.AlignmentFlag.AlignTop)
            self._body.setAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
            self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Maximum)
            self._icon_size = 16
        else:
            self._layout.setDirection(QBoxLayout.Direction.TopToBottom)
            self._layout.setContentsMargins(24, 24, 24, 24)
            self._layout.setSpacing(8)
            self._top.changeSize(0, 0, QSizePolicy.Policy.Minimum, expanding)
            self._bottom.changeSize(0, 0, QSizePolicy.Policy.Minimum, expanding)
            self._layout.setAlignment(self._icon, Qt.AlignmentFlag.AlignHCenter)
            self._layout.setAlignment(self._title, Qt.AlignmentFlag.AlignHCenter)
            self._body.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
            self.setSizePolicy(QSizePolicy.Policy.Expanding, expanding)
            self._icon_size = 32
        self._icon = self._resize_icon(self._icon_size)
        self._layout.invalidate()
        self.set_icon(self._icon_name)

    def _resize_icon(self, size: int) -> IconLabel:
        self._icon.set_size(size)
        return self._icon

    def text(self) -> str:
        return self._body.text()

    def setText(self, text: str) -> None:  # noqa: N802 (Qt naming)
        self._body.setText(text)

    def set_title(self, title: str) -> None:
        self._title.setText(title)
        self._title.setVisible(bool(title))

    def set_icon(self, name: str) -> None:
        self._icon_name = name
        bind_icon(self._icon, name, "text_muted", self._icon_size)
