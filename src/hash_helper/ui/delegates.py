"""The Indigo Studio table treatment: airy rows, hairline separators, tinted status chips.

One delegate paints every cell of the three tables, from the tokens (so it follows the theme):

* a hover tint and a selection tint over the whole row, with a 3 px accent bar at the left edge of a selected row;
* a status cell is a **chip**: a rounded rectangle in the status tint holding the status icon and its word, then the rest
  of the sentence in muted text. The icon's shape and the word are the cues besides colour, and nothing is ever green;
* sizes, counts and hashes are monospaced and right-aligned where the column asks for it;
* a 2 px accent ring marks the keyboard-focused cell.

A row's ``ROW_PROBLEM_ROLE`` (Changed / Missing / Inaccessible) is still reported by the models, but this style does not draw
an edge bar for it: the chip already says so, in words and an icon.
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QPointF, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QStyle, QStyledItemDelegate, QStyleOptionViewItem

from . import icons, theme
from . import tokens as tk

STATUS_KEY_ROLE = Qt.ItemDataRole.UserRole + 1  # the status key drawn as a dot in front of a cell's text
ROW_PROBLEM_ROLE = Qt.ItemDataRole.UserRole + 2  # the status key of a row that needs attention (edge bar), on column 0

TEXT, MUTED, MONO, MONO_RIGHT, STATUS, PROSE = "text", "muted", "mono", "mono_right", "status", "prose"  # PROSE: muted, cut at the end
_PAD = 12
_CHIP_H = 24
_CHIP_ICON = 14
_CHIP_PAD_L = 7
_CHIP_PAD_R = 9
_CHIP_GAP = 5


class _HoverTracker(QObject):
    """Remembers which row the pointer is over (as the ``hoverRow`` property of the view) and repaints it."""

    def __init__(self, view) -> None:
        super().__init__(view)
        self._view = view

    def eventFilter(self, obj, event) -> bool:  # noqa: N802 (Qt naming)
        kind = event.type()
        if kind in (QEvent.Type.HoverMove, QEvent.Type.HoverEnter, QEvent.Type.MouseMove):
            row = self._view.indexAt(event.position().toPoint()).row()
        elif kind in (QEvent.Type.HoverLeave, QEvent.Type.Leave):
            row = -1
        else:
            return False
        if self._view.property("hoverRow") != row:
            self._view.setProperty("hoverRow", row)
            self._view.viewport().update()
        return False


def install_table_style(view, columns: dict[int, str]) -> "TableDelegate":
    """Give a table the compact treatment: the delegate, row hover, no grid, hairline-separated rows."""
    delegate = TableDelegate(columns, view)
    view.setItemDelegate(delegate)
    view.setAlternatingRowColors(False)
    view.setShowGrid(False)
    view.setMouseTracking(True)
    view.viewport().setAttribute(Qt.WidgetAttribute.WA_Hover, True)
    view.setProperty("hoverRow", -1)
    view.viewport().installEventFilter(_HoverTracker(view))
    view.verticalHeader().setDefaultSectionSize(tk.ROW_HEIGHT)
    # Headers sit over the text below them: left for text, right for the right-aligned numeric columns.
    header = view.horizontalHeader()
    header.setDefaultAlignment(Qt.AlignmentFlag.AlignLeft | Qt.AlignmentFlag.AlignVCenter)
    model = view.model()
    for column, kind in columns.items():
        if kind == MONO_RIGHT and model is not None:
            model.setHeaderData(column, Qt.Orientation.Horizontal,
                                int(Qt.AlignmentFlag.AlignRight | Qt.AlignmentFlag.AlignVCenter), Qt.ItemDataRole.TextAlignmentRole)
    return delegate


class TableDelegate(QStyledItemDelegate):
    """``columns`` maps a column number to one of TEXT, MUTED, MONO, MONO_RIGHT, STATUS, PROSE (default TEXT)."""

    def __init__(self, columns: dict[int, str] | None = None, parent=None) -> None:
        super().__init__(parent)
        self._columns = dict(columns or {})
        self._mono: QFont | None = None

    def set_columns(self, columns: dict[int, str]) -> None:
        self._columns = dict(columns)

    def sizeHint(self, option, index) -> QSize:  # noqa: N802 (Qt naming)
        """As wide as the text needs (in the font the cell is drawn with, so that auto-sized columns do not clip it)."""
        kind = self._columns.get(index.column(), TEXT)
        text = index.data(Qt.ItemDataRole.DisplayRole)
        font = index.data(Qt.ItemDataRole.FontRole)
        font = QFont(font) if isinstance(font, QFont) else QFont(option.font)
        if kind in (MONO, MONO_RIGHT):
            font = self._mono_font(font)
        text = "" if text is None else str(text)
        if kind == STATUS and index.data(STATUS_KEY_ROLE):
            label, detail = split_status_text(text)
            bold = QFont(font)
            bold.setWeight(QFont.Weight.DemiBold)
            width = QFontMetrics(bold).horizontalAdvance(label) + _CHIP_PAD_L + _CHIP_ICON + _CHIP_GAP + _CHIP_PAD_R
            if detail:
                width += 8 + QFontMetrics(font).horizontalAdvance(detail)
            width += 2 * _PAD + 2
        else:
            width = QFontMetrics(font).horizontalAdvance(text) + 2 * _PAD + 2
        if index.column() == 0:
            width += 3
        return QSize(width, tk.ROW_HEIGHT)

    def _mono_font(self, base: QFont) -> QFont:
        if self._mono is None or self._mono.family() != theme.monospace_family():
            self._mono = QFont(theme.monospace_family())
        font = QFont(self._mono)
        font.setPointSizeF(base.pointSizeF())
        return font

    def paint(self, painter: QPainter, option: QStyleOptionViewItem, index) -> None:
        t = theme.tokens()
        kind = self._columns.get(index.column(), TEXT)
        rect = option.rect
        enabled = bool(option.state & QStyle.StateFlag.State_Enabled)
        selected = bool(option.state & QStyle.StateFlag.State_Selected)
        # the whole row is hovered, not only the cell under the pointer (which is all Qt reports)
        hovered = option.widget is not None and option.widget.property("hoverRow") == index.row()
        painter.save()
        painter.setRenderHint(QPainter.RenderHint.Antialiasing)
        if selected:
            painter.fillRect(rect, QColor(t.selected))
        elif hovered and enabled:
            painter.fillRect(rect, QColor(t.hover))
        painter.setPen(QPen(QColor(t.hairline), 1))
        painter.drawLine(rect.bottomLeft(), rect.bottomRight())
        if selected and index.column() == 0:
            painter.fillRect(QRect(rect.left(), rect.top(), 3, rect.height()), QColor(t.accent))

        text = index.data(Qt.ItemDataRole.DisplayRole)
        text = "" if text is None else str(text)
        font = index.data(Qt.ItemDataRole.FontRole)
        font = QFont(font) if isinstance(font, QFont) else QFont(option.font)
        colour = QColor(t.text if kind not in (MUTED, PROSE) else t.text_secondary) if enabled else QColor(t.disabled_text)
        left = rect.left() + _PAD + (3 if index.column() == 0 else 0)
        right = rect.right() - _PAD
        align = Qt.AlignmentFlag.AlignVCenter | (
            Qt.AlignmentFlag.AlignRight if kind == MONO_RIGHT else Qt.AlignmentFlag.AlignLeft
        )
        key = index.data(STATUS_KEY_ROLE) if kind == STATUS else None
        if key in t.status:
            label, detail = split_status_text(text)
            left = draw_chip(painter, QRect(left, rect.top(), max(0, right - left), rect.height()), label, key, enabled, font, t)
            text = detail
            colour = QColor(t.text_muted if enabled else t.disabled_text)
            left += 8
        if kind in (MONO, MONO_RIGHT):
            font = self._mono_font(font)
        painter.setFont(font)
        painter.setPen(colour)
        text_rect = QRect(left, rect.top(), max(0, right - left), rect.height())
        # A status cell keeps the start of its sentence (the outcome) and gives up the end; other text is cut in the middle.
        mode = Qt.TextElideMode.ElideRight if kind in (STATUS, PROSE) else option.textElideMode
        elided = painter.fontMetrics().elidedText(text, mode, text_rect.width())
        painter.drawText(text_rect, int(align), elided)
        if option.state & QStyle.StateFlag.State_HasFocus and enabled:
            painter.setPen(QPen(QColor(t.accent), 2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(QRectF(rect).adjusted(1.5, 1.5, -1.5, -1.5))
        painter.restore()


def chip_width(label: str, font: QFont) -> int:
    """The width a chip needs for ``label`` (its text is semibold)."""
    chip_font = QFont(font)
    chip_font.setWeight(QFont.Weight.DemiBold)
    return _CHIP_PAD_L + _CHIP_ICON + _CHIP_GAP + _CHIP_PAD_R + QFontMetrics(chip_font).horizontalAdvance(label)


def draw_chip(painter: QPainter, area: QRect, label: str, key: str, enabled: bool, font: QFont, t: tk.Tokens) -> int:
    """Draw the status chip at the left of ``area``; returns the x just after it."""
    style = t.status[key]
    chip_font = QFont(font)
    chip_font.setWeight(QFont.Weight.DemiBold)
    metrics = QFontMetrics(chip_font)
    inner = _CHIP_PAD_L + _CHIP_ICON + _CHIP_GAP + _CHIP_PAD_R
    label = metrics.elidedText(label, Qt.TextElideMode.ElideRight, max(0, area.width() - inner))
    width = min(area.width(), inner + metrics.horizontalAdvance(label))
    box = QRectF(area.left(), area.center().y() - _CHIP_H / 2 + 0.5, width, _CHIP_H)
    fg = QColor(style.fg if enabled else t.disabled_text)
    painter.setPen(Qt.PenStyle.NoPen)
    painter.setBrush(QColor(style.tint if enabled else t.surface_subtle))
    painter.drawRoundedRect(box, tk.RADIUS_SM, tk.RADIUS_SM)
    role = f"status:{key}" if enabled else "disabled_text"
    pixmap = icons.pixmap(style.icon, role, _CHIP_ICON)
    painter.drawPixmap(QPointF(box.left() + _CHIP_PAD_L, box.center().y() - _CHIP_ICON / 2), pixmap)
    painter.setFont(chip_font)
    painter.setPen(fg)
    text_box = QRectF(box.left() + _CHIP_PAD_L + _CHIP_ICON + _CHIP_GAP, box.top(), width - inner + _CHIP_PAD_R, box.height())
    painter.drawText(text_box, int(Qt.AlignmentFlag.AlignVCenter | Qt.AlignmentFlag.AlignLeft), label)
    return int(box.right())


def split_status_text(text: str) -> tuple[str, str]:
    """Split a status sentence into the word the chip shows and the rest, which follows it in muted text.

    ``"MATCH, recorded 2026-12-01 08:51:13 UTC"`` -> (``MATCH``, ``recorded 2026-12-01 08:51:13 UTC``);
    ``"No completion recorded (started …)"`` -> (``No completion recorded``, ``(started …)``); a short status such as
    ``"No baseline"`` has no rest.
    """
    head, comma, rest = text.partition(", ")
    if comma:
        return head, rest
    head, paren, rest = text.partition(" (")
    if paren:
        return head, "(" + rest
    return text, ""
