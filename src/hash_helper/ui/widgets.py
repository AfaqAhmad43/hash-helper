"""Themed building blocks of the Indigo Studio screens.

* ``Card``: a rounded, bordered surface with a faint painted shadow (no graphics effect, so tables inside stay fast).
* ``NavRail``: the left navigation (brand, grouped pages, a status card at the foot) that collapses to icons.
* ``PageHeader``: breadcrumb, page title, subtitle and the page's actions.
* ``SelectionBar``, ``InfoBar``, ``EmptyState`` and ``CheckBox``.
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QPoint, QRect, QRectF, QSize, Qt, Signal
from PySide6.QtGui import QColor, QFont, QFontMetrics, QIcon, QPainter, QPen, QTextOption
from PySide6.QtWidgets import (
    QBoxLayout,
    QCheckBox,
    QFrame,
    QHBoxLayout,
    QLabel,
    QLayout,
    QPlainTextEdit,
    QProgressBar,
    QPushButton,
    QSizePolicy,
    QSpacerItem,
    QVBoxLayout,
    QWidget,
)

from . import icons, theme
from . import tokens as tk
from .delegates import chip_width, draw_chip
from .icons import bind_icon

_LEVELS = {
    "info": ("info", "accent"),
    "warning": ("triangle-exclamation-point", "status:warning"),
    "error": ("circle-x", "status:changed"),
    "neutral": ("info", "accent"),
}
BADGE = 44  # diameter of the round icon badge of an empty state


def repolish(widget: QWidget) -> None:
    """Re-apply the style sheet after a property such as ``role`` or ``mono`` was set on a widget that is already polished."""
    widget.style().unpolish(widget)
    widget.style().polish(widget)


class IconLabel(QLabel):
    """A label that shows a QIcon (so that ``bind_icon`` can keep it in step with the theme).

    With ``badge`` it is a round tinted badge (``#IconBadge`` in the style sheet) with the icon centred in it.
    """

    def __init__(self, size: int = 18, parent: QWidget | None = None, badge: bool = False) -> None:
        super().__init__(parent)
        self._size = size
        self._badge = badge
        self.setAlignment(Qt.AlignmentFlag.AlignCenter)
        if badge:
            self.setObjectName("IconBadge")
        self._fit()

    def _fit(self) -> None:
        edge = BADGE if self._badge else self._size + 2
        self.setFixedSize(edge, edge)

    def set_size(self, size: int, badge: bool | None = None) -> None:
        self._size = size
        if badge is not None and badge != self._badge:
            self._badge = badge
            self.setObjectName("IconBadge" if badge else "")
            repolish(self)
        self._fit()

    def setIcon(self, icon: QIcon) -> None:  # noqa: N802 (Qt naming)
        self.setPixmap(icon.pixmap(QSize(self._size, self._size)))


class FlowLayout(QLayout):
    """Lays widgets out left to right and wraps onto further rows when the width runs out (so no button is ever clipped)."""

    def __init__(self, parent: QWidget | None = None, *, spacing: int = 8) -> None:
        super().__init__(parent)
        self._items: list = []
        self._gap = spacing
        self.setContentsMargins(0, 0, 0, 0)

    def addItem(self, item) -> None:  # noqa: N802 (Qt naming)
        self._items.append(item)

    def count(self) -> int:
        return len(self._items)

    def itemAt(self, index: int):  # noqa: N802 (Qt naming)
        return self._items[index] if 0 <= index < len(self._items) else None

    def takeAt(self, index: int):  # noqa: N802 (Qt naming)
        return self._items.pop(index) if 0 <= index < len(self._items) else None

    def expandingDirections(self) -> Qt.Orientation:  # noqa: N802 (Qt naming)
        return Qt.Orientation(0)

    def hasHeightForWidth(self) -> bool:  # noqa: N802 (Qt naming)
        return True

    def heightForWidth(self, width: int) -> int:  # noqa: N802 (Qt naming)
        return self._arrange(QRect(0, 0, width, 0), apply=False)

    def setGeometry(self, rect: QRect) -> None:  # noqa: N802 (Qt naming)
        super().setGeometry(rect)
        self._arrange(rect, apply=True)

    def sizeHint(self) -> QSize:  # noqa: N802 (Qt naming)
        return self.minimumSize()

    def minimumSize(self) -> QSize:  # noqa: N802 (Qt naming)
        size = QSize()
        for item in self._items:
            size = size.expandedTo(item.minimumSize())
        margins = self.contentsMargins()
        return size + QSize(margins.left() + margins.right(), margins.top() + margins.bottom())

    def _arrange(self, rect: QRect, *, apply: bool) -> int:
        margins = self.contentsMargins()
        area = rect.adjusted(margins.left(), margins.top(), -margins.right(), -margins.bottom())
        x, y, row_height = area.x(), area.y(), 0
        for item in self._items:
            if item.widget() is not None and item.widget().isHidden():
                continue
            hint = item.sizeHint()
            if x > area.x() and x + hint.width() > area.right() + 1:
                x, y, row_height = area.x(), y + row_height + self._gap, 0
            if apply:
                item.setGeometry(QRect(QPoint(x, y), hint))
            x += hint.width() + self._gap
            row_height = max(row_height, hint.height())
        return y + row_height - rect.y() + margins.bottom()


# -- cards -----------------------------------------------------------------------------------------------------------------------

_EDGE = 1  # px around a card kept for its border, so a card lines up with the content next to it
_DROP = 6  # px below a card reserved for its shadow
_LAYERS = ((4.5, 0.22), (3.0, 0.45), (1.5, 1.0))  # (offset down, share of the shadow alpha), faintest and widest first


class Card(QFrame):
    """A bordered, rounded surface that holds one job. Put widgets in ``body`` (a QVBoxLayout).

    The shadow is painted into a small margin around the card, so nothing here uses a graphics effect (those would make Qt
    render a whole table off-screen on every scroll).
    """

    def __init__(self, parent: QWidget | None = None, *, padding: tuple[int, int, int, int] = (16, 14, 16, 14),
                 shadow: bool = True) -> None:
        super().__init__(parent)
        self.setObjectName("Card")
        self._shadow = shadow
        self.body = QVBoxLayout(self)
        self.set_padding(*padding)
        self.body.setSpacing(10)
        theme.notifier.changed.connect(self.update)

    def set_padding(self, left: int, top: int, right: int, bottom: int) -> None:
        self.body.setContentsMargins(_EDGE + left, _EDGE + top, _EDGE + right, (_DROP if self._shadow else _EDGE) + bottom)

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        t = theme.tokens()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        card = QRectF(self.rect()).adjusted(_EDGE, _EDGE, -_EDGE, -(_DROP if self._shadow else _EDGE))
        radius = tk.RADIUS_LG
        painter.setPen(Qt.PenStyle.NoPen)
        if self._shadow:
            base = QColor(t.shadow)
            for drop, share in _LAYERS:
                colour = QColor(base)
                colour.setAlphaF(base.alphaF() * share * 0.5)
                painter.setBrush(colour)
                painter.drawRoundedRect(card.translated(0, drop).adjusted(1, 0, -1, 0), radius, radius)
        painter.setBrush(QColor(t.surface))
        painter.setPen(QPen(QColor(t.hairline), 1))
        painter.drawRoundedRect(card.adjusted(0.5, 0.5, -0.5, -0.5), radius, radius)


class CardHeading(QWidget):
    """A card's title row: a title, an optional muted note, and room for actions at the right."""

    def __init__(self, title: str, note: str = "", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._row = QHBoxLayout(self)
        self._row.setContentsMargins(0, 0, 0, 0)
        self._row.setSpacing(10)
        self.title = QLabel(title)
        self.title.setProperty("role", "card-title")
        self._row.addWidget(self.title)
        self.note = QLabel(note)
        self.note.setProperty("role", "hint")
        self.note.setVisible(bool(note))
        self._row.addWidget(self.note, 1)
        if not note:
            self._row.addStretch(1)

    def add_action(self, widget: QWidget) -> None:
        self._row.addWidget(widget)


# -- page header -----------------------------------------------------------------------------------------------------------------


class PageHeader(QWidget):
    """Breadcrumb, a large title and a one-line subtitle on the left; the page's actions on the right."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._crumb = QLabel()
        self._crumb.setProperty("role", "crumb")
        self._title = QLabel()
        self._title.setProperty("role", "page-title")
        self._subtitle = QLabel()
        self._subtitle.setProperty("role", "hint")
        self._subtitle.setWordWrap(True)
        text = QVBoxLayout()
        text.setSpacing(2)
        text.setContentsMargins(0, 0, 0, 0)
        text.addWidget(self._crumb)
        text.addWidget(self._title)
        text.addWidget(self._subtitle)
        self.actions = QHBoxLayout()
        self.actions.setSpacing(8)
        self.actions.setContentsMargins(0, 0, 0, 0)
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(16)
        row.addLayout(text, 1)
        row.addLayout(self.actions)

    def set_page(self, crumb: str, title: str, subtitle: str = "") -> None:
        self._crumb.setText(crumb)
        self._title.setText(title)
        self._subtitle.setText(subtitle)
        self._subtitle.setVisible(bool(subtitle))

    def title(self) -> str:
        return self._title.text()

    def crumb(self) -> str:
        return self._crumb.text()

    def subtitle(self) -> str:
        return self._subtitle.text()

    def add_action(self, widget: QWidget) -> None:
        self.actions.addWidget(widget)


# -- navigation ------------------------------------------------------------------------------------------------------------------


class NavRail(QFrame):
    """The left navigation. Pages are added with ``add_page``; ``pageSelected`` reports a click.

    Below ``RAIL_COLLAPSE_BELOW`` pixels of window width the owner calls ``set_compact(True)``: the labels move to tooltips
    and the rail narrows to icons.
    """

    pageSelected = Signal(int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("Rail")
        self._buttons: list[tuple[QPushButton, str, str]] = []  # (button, label, icon)
        self._current = -1
        self._compact = False

        self._mark = IconLabel(18)
        self._mark.setObjectName("BrandMark")
        self._mark.setFixedSize(30, 30)
        self._brand = QLabel("Hash-Helper")
        self._brand.setObjectName("BrandName")
        brand = QHBoxLayout()
        brand.setContentsMargins(6, 0, 0, 0)
        brand.setSpacing(10)
        brand.addWidget(self._mark)
        brand.addWidget(self._brand, 1)

        self._group = QLabel("LIBRARY")
        self._group.setProperty("role", "group")

        self._foot = QFrame()
        self._foot.setObjectName("RailFoot")
        self._foot_dot = QLabel()
        self._foot_dot.setObjectName("StatusDot")
        self._foot_dot.setFixedSize(8, 8)
        self._foot_title = QLabel()
        self._foot_title.setProperty("role", "foot-title")
        self._foot_detail = QLabel()
        self._foot_detail.setProperty("role", "hint")
        self._foot_detail.setWordWrap(True)
        foot_text = QVBoxLayout()
        foot_text.setSpacing(1)
        foot_text.setContentsMargins(0, 0, 0, 0)
        foot_text.addWidget(self._foot_title)
        foot_text.addWidget(self._foot_detail)
        foot = QHBoxLayout(self._foot)
        foot.setContentsMargins(12, 10, 12, 10)
        foot.setSpacing(10)
        foot.addWidget(self._foot_dot, 0, Qt.AlignmentFlag.AlignTop)
        foot.addLayout(foot_text, 1)

        self._items = QVBoxLayout()
        self._items.setSpacing(2)
        self._items.setContentsMargins(0, 0, 0, 0)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(12, 14, 12, 14)
        layout.setSpacing(4)
        layout.addLayout(brand)
        layout.addSpacing(14)
        layout.addWidget(self._group)
        layout.addLayout(self._items)
        layout.addStretch(1)
        layout.addWidget(self._foot)
        self.setFixedWidth(tk.RAIL_WIDTH)
        bind_icon(self._mark, "shield-check", "accent", 18)
        theme.notifier.changed.connect(self._paint_icons)

    # -- pages -----------------------------------------------------------------------------------------------------------------

    def add_page(self, label: str, icon: str) -> int:
        index = len(self._buttons)
        button = QPushButton(label)
        button.setProperty("nav", True)
        button.setCheckable(True)
        button.setFocusPolicy(Qt.FocusPolicy.StrongFocus)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        button.setIconSize(QSize(18, 18))
        button.setAccessibleName(label)
        button.clicked.connect(lambda _checked=False, i=index: self.pageSelected.emit(i))
        self._items.addWidget(button)
        self._buttons.append((button, label, icon))
        self._paint_icons()
        return index

    def count(self) -> int:
        return len(self._buttons)

    def current(self) -> int:
        return self._current

    def button(self, index: int) -> QPushButton:
        return self._buttons[index][0]

    def set_current(self, index: int) -> None:
        self._current = index
        for i, (button, _label, _icon) in enumerate(self._buttons):
            button.setChecked(i == index)
        self._paint_icons()

    def _paint_icons(self, *_args) -> None:
        for i, (button, _label, name) in enumerate(self._buttons):
            button.setIcon(icons.icon(name, "accent" if i == self._current else "text_secondary", 18))

    # -- compact form ----------------------------------------------------------------------------------------------------------

    def is_compact(self) -> bool:
        return self._compact

    def set_compact(self, compact: bool) -> None:
        if compact is self._compact:
            return
        self._compact = compact
        self.setFixedWidth(tk.RAIL_COMPACT_WIDTH if compact else tk.RAIL_WIDTH)
        for button, label, _icon in self._buttons:
            button.setText("" if compact else label)
            button.setToolTip(label if compact else "")
            button.setProperty("compact", compact)
            repolish(button)
        for widget in (self._brand, self._group, self._foot):
            widget.setVisible(not compact)
        self.layout().setContentsMargins(*((8, 14, 8, 14) if compact else (12, 14, 12, 14)))

    # -- the card at the foot --------------------------------------------------------------------------------------------------

    def set_footer(self, title: str, detail: str, ok: bool = True) -> None:
        self._foot_title.setText(title)
        self._foot_detail.setText(detail)
        self._foot_dot.setProperty("ok", ok)
        repolish(self._foot_dot)

    def footer(self) -> tuple[str, str]:
        return self._foot_title.text(), self._foot_detail.text()


# -- bars and states -------------------------------------------------------------------------------------------------------------


class SelectionBar(QFrame):
    """An accent-tinted strip that holds a selection's counts and its bulk actions."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("SelectionBar")
        self.row = QHBoxLayout(self)
        self.row.setContentsMargins(14, 8, 10, 8)
        self.row.setSpacing(8)


class InfoBar(QFrame):
    """An inline notice: an icon and a sentence. Levels: info and neutral (indigo), warning, error."""

    def __init__(self, text: str = "", level: str = "info", parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("InfoBar")
        self.setAccessibleName("Notice")
        self._icon = IconLabel(18)
        self._label = QLabel(text)
        self._label.setWordWrap(True)
        self._label.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        layout = QHBoxLayout(self)
        layout.setContentsMargins(14, 11, 14, 11)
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

    Compact: one left-aligned line (a note above a table). Not compact: a centred block with a round icon badge.
    A centred block can also carry one action button (``set_action``); ``actionClicked`` is emitted when it is pressed.
    """

    actionClicked = Signal()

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
        self._action: QPushButton | None = None  # created by the first set_action: most empty states have none
        self._layout.addItem(self._bottom)
        self._compact = None
        self._icon_size = 16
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
            self._icon.set_size(16, badge=False)
        else:
            self._layout.setDirection(QBoxLayout.Direction.TopToBottom)
            self._layout.setContentsMargins(24, 24, 24, 24)
            self._layout.setSpacing(10)
            self._top.changeSize(0, 0, QSizePolicy.Policy.Minimum, expanding)
            self._bottom.changeSize(0, 0, QSizePolicy.Policy.Minimum, expanding)
            self._layout.setAlignment(self._icon, Qt.AlignmentFlag.AlignHCenter)
            self._layout.setAlignment(self._title, Qt.AlignmentFlag.AlignHCenter)
            self._body.setAlignment(Qt.AlignmentFlag.AlignHCenter | Qt.AlignmentFlag.AlignTop)
            self.setSizePolicy(QSizePolicy.Policy.Expanding, expanding)
            self._icon_size = 22
            self._icon.set_size(22, badge=True)
        self._layout.invalidate()
        self.set_icon(self._icon_name)
        wanted = self._action is not None and bool(self._action.text())
        if self._action is not None:
            self._action.setVisible(wanted and not compact)
        self._layout.setStretchFactor(self._body, 0 if wanted and not compact else 1)

    def text(self) -> str:
        return self._body.text()

    def setText(self, text: str) -> None:  # noqa: N802 (Qt naming)
        self._body.setText(text)

    def set_title(self, title: str) -> None:
        self._title.setText(title)
        self._title.setVisible(bool(title))

    def set_action(self, text: str | None, icon: str | None = None) -> None:
        """Show one action button under the text (``None`` hides it). Only a centred (not compact) block shows it."""
        if self._action is None:
            if not text:
                return
            self._action = QPushButton()
            self._action.clicked.connect(self.actionClicked.emit)
            self._layout.insertWidget(self._layout.indexOf(self._body) + 1, self._action, 0, Qt.AlignmentFlag.AlignHCenter)
        self._action.setText(text or "")
        if text and icon:
            bind_icon(self._action, icon, "text", 16)
        self._action.setVisible(bool(text) and not self._compact)
        self._layout.setStretchFactor(self._body, 0 if text and not self._compact else 1)

    def action_button(self) -> QPushButton | None:
        """The action button, or None while no action has been set."""
        return self._action

    def set_icon(self, name: str) -> None:
        self._icon_name = name
        bind_icon(self._icon, name, "accent" if not self._compact else "text_muted", self._icon_size)


class CheckBox(QCheckBox):
    """A check box drawn from the tokens: a 16 px box with a 3:1 border (so it shows on every surface in both themes), an
    accent fill with a tick when checked, an accent border on hover, and a 2 px focus ring."""

    _BOX = 16
    _GAP = 8

    def sizeHint(self) -> QSize:  # noqa: N802 (Qt naming)
        metrics = QFontMetrics(self.font())
        return QSize(self._BOX + self._GAP + metrics.horizontalAdvance(self.text()) + 4, max(self._BOX + 8, metrics.height() + 6))

    def minimumSizeHint(self) -> QSize:  # noqa: N802 (Qt naming)
        return self.sizeHint()

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        t = theme.tokens()
        enabled = self.isEnabled()
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        box = QRectF(1.5, (self.height() - self._BOX) / 2 + 0.5, self._BOX - 1, self._BOX - 1)
        checked = self.isChecked()
        hovered = self.underMouse() and enabled
        border = t.accent if (checked or hovered) and enabled else (t.border_control if enabled else t.hairline)
        painter.setPen(QPen(QColor(border), 1.25))
        painter.setBrush(QColor(t.accent if checked and enabled else (t.surface_subtle if not enabled else t.surface)))
        painter.drawRoundedRect(box, 4, 4)
        if checked:
            pixmap = icons.pixmap("check", "accent_text" if enabled else "disabled_text", 12)
            painter.drawPixmap(int(box.left() + (box.width() - 12) / 2), int(box.top() + (box.height() - 12) / 2), pixmap)
        if self.hasFocus() and enabled:
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.setPen(QPen(QColor(t.accent), 2))
            painter.drawRoundedRect(box.adjusted(-2, -2, 2, 2), 5, 5)
        painter.setPen(QColor(t.text if enabled else t.disabled_text))
        painter.setFont(self.font())
        text_rect = QRectF(self._BOX + self._GAP, 0, self.width() - self._BOX - self._GAP, self.height())
        painter.drawText(text_rect, int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft), self.text())


# -- status chip, digest box, adaptive row, operation bar --------------------------------------------------------------------------


class StatusChip(QWidget):
    """The same tinted icon-and-word chip the tables draw, as a widget (for a details panel)."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._key: str | None = None
        self._label = ""
        self.setSizePolicy(QSizePolicy.Policy.Fixed, QSizePolicy.Policy.Fixed)
        theme.notifier.changed.connect(self.update)

    def set_status(self, key: str | None, label: str) -> None:
        self._key, self._label = key, label
        self.setAccessibleName(label)
        self.updateGeometry()
        self.update()

    def status_key(self) -> str | None:
        return self._key

    def label(self) -> str:
        return self._label

    def sizeHint(self) -> QSize:  # noqa: N802 (Qt naming)
        if self._key is None:
            return QSize(0, 0)
        return QSize(chip_width(self._label, self.font()) + 2, 26)

    def paintEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        if self._key is None:
            return
        painter = QPainter(self)
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        draw_chip(painter, QRect(0, 0, self.width(), self.height()), self._label, self._key, self.isEnabled(), self.font(),
                  theme.tokens())


class WrapText(QPlainTextEdit):
    """Read-only, selectable text that wraps anywhere (a long path or a hash has no spaces to break at) and is exactly
    as tall as its text, so it never needs a scroll bar and never clips.
    """

    def __init__(self, text: str = "", *, min_lines: int = 1, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setReadOnly(True)
        self.setWordWrapMode(QTextOption.WrapMode.WrapAnywhere)
        self.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setVerticalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self.setTabChangesFocus(True)
        self._min_lines = min_lines
        self.setPlainText(text)
        self._refit()

    def _refit(self) -> None:
        width = max(self.viewport().width(), 40)
        self.document().setTextWidth(width)
        # for a plain-text document the layout's height is a number of lines, wrapped lines included
        wrapped = int(self.document().documentLayout().documentSize().height() + 0.999)
        lines = max(getattr(self, "_min_lines", 1), wrapped)
        margins = 2 * int(self.document().documentMargin())
        chrome = 0 if self.property("plain") else 8  # a boxed text has a border and padding; a plain one has neither
        self.setFixedHeight(lines * self.fontMetrics().lineSpacing() + margins + chrome)

    def event(self, event) -> bool:
        handled = super().event(event)
        if event.type() == QEvent.Type.DynamicPropertyChange:  # "plain" is set after construction
            self._refit()
        return handled

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        super().resizeEvent(event)
        self._refit()

    def changeEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        super().changeEvent(event)
        self._refit()

    def text(self) -> str:
        return self.toPlainText()

    def setText(self, text: str) -> None:  # noqa: N802 (Qt naming)
        self.setPlainText(text)
        self._refit()

    def set_break_anywhere(self, anywhere: bool) -> None:
        """True (the default) for text with no spaces to break at, such as a path or a hash; False for a sentence."""
        self.setWordWrapMode(QTextOption.WrapMode.WrapAnywhere if anywhere else QTextOption.WrapMode.WordWrap)
        self._refit()

    def clear(self) -> None:
        super().clear()
        self._refit()


class DigestBox(WrapText):
    """A SHA-256 digest: monospaced, boxed like an input, wrapped so all 64 characters can be read at once.

    It offers the little of the QLineEdit interface the window uses (``text``, ``setText``, ``clear``).
    """

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(min_lines=2, parent=parent)
        self.setProperty("mono", True)


class AdaptiveRow(QWidget):
    """Two children side by side when there is room, one above the other when there is not.

    ``compactChanged`` is emitted (with the new state) when the width crosses ``threshold``.
    """

    compactChanged = Signal(bool)

    def __init__(self, main: QWidget, side: QWidget, *, threshold: int, side_width: int, gap: int = 16,
                 parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._threshold = threshold
        self._side_width = side_width
        self._side = side
        self._compact = False
        self._layout = QBoxLayout(QBoxLayout.Direction.LeftToRight, self)
        self._layout.setContentsMargins(0, 0, 0, 0)
        self._layout.setSpacing(gap)
        self._layout.addWidget(main, 1)
        self._layout.addWidget(side)
        side.setFixedWidth(side_width)

    def is_compact(self) -> bool:
        return self._compact

    def threshold(self) -> int:
        return self._threshold

    def resizeEvent(self, event) -> None:  # noqa: N802 (Qt naming)
        super().resizeEvent(event)
        compact = self.width() < self._threshold
        if compact is self._compact:
            return
        self._compact = compact
        if compact:
            self._layout.setDirection(QBoxLayout.Direction.TopToBottom)
            self._side.setMinimumWidth(0)
            self._side.setMaximumWidth(16777215)
        else:
            self._layout.setDirection(QBoxLayout.Direction.LeftToRight)
            self._side.setFixedWidth(self._side_width)
        self.compactChanged.emit(compact)


class OperationBar(QFrame):
    """Status text, then (while something runs) a progress bar and Cancel. It is global: every page shows it."""

    def __init__(self, status: QLabel, progress: QProgressBar, cancel: QPushButton, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setObjectName("OperationBar")
        row = QHBoxLayout(self)
        row.setContentsMargins(0, 0, 0, 0)
        row.setSpacing(12)
        row.addWidget(status, 1)
        row.addWidget(progress)
        row.addWidget(cancel)
        progress.setFixedWidth(220)
        self._progress = progress
        self._cancel = cancel
        self.set_busy(False)

    def set_busy(self, busy: bool) -> None:
        """While busy the bar is a card of its own with the progress bar and Cancel in it."""
        if self.property("busy") is busy:
            return
        self.setProperty("busy", busy)
        self._cancel.setVisible(busy)
        self._progress.setVisible(busy)
        m = 12 if busy else 0
        self.layout().setContentsMargins(m + 2, m // 2 + 2 if busy else 0, m, m // 2 + 2 if busy else 0)
        repolish(self)
