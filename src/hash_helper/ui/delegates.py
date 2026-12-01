"""The compact table treatment (Graphite Console): flat rows, a status dot, a thin edge bar on rows that need attention.

One delegate paints every cell of the three tables, from the tokens (so it follows the theme):

* a hover tint and a selection tint, with a 3 px bar at the left edge: the accent for a selected row, otherwise
  the status colour of a Changed / Missing / Inaccessible row (never colour alone: the cell also has a labelled dot);
* a status cell is a dot and its text; the dot's *shape* is a second cue (outlined for Matched, dashed for never-verified
  and no-baseline files), and nothing is ever drawn green;
* sizes, counts and hashes are monospaced and right-aligned where the column asks for it;
* a 2 px accent ring marks the keyboard-focused cell.
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, QRect, QRectF, QSize, Qt
from PySide6.QtGui import QColor, QFont, QFontMetrics, QPainter, QPen
from PySide6.QtWidgets import QStyle, QStyledItemDelegate, QStyleOptionViewItem

from . import theme
from . import tokens as tk

STATUS_KEY_ROLE = Qt.ItemDataRole.UserRole + 1  # the status key drawn as a dot in front of a cell's text
ROW_PROBLEM_ROLE = Qt.ItemDataRole.UserRole + 2  # the status key of a row that needs attention (edge bar), on column 0

TEXT, MUTED, MONO, MONO_RIGHT, STATUS = "text", "muted", "mono", "mono_right", "status"
_PAD = 10
_DOT = 8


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
    return delegate


class TableDelegate(QStyledItemDelegate):
    """``columns`` maps a column number to one of TEXT, MUTED, MONO, MONO_RIGHT, STATUS (default TEXT)."""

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
        width = QFontMetrics(font).horizontalAdvance("" if text is None else str(text)) + 2 * _PAD + 2
        if kind == STATUS and index.data(STATUS_KEY_ROLE):
            width += _DOT + 8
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
        if index.column() == 0:
            self._edge_bar(painter, rect, t, selected, index.data(ROW_PROBLEM_ROLE))

        text = index.data(Qt.ItemDataRole.DisplayRole)
        text = "" if text is None else str(text)
        font = index.data(Qt.ItemDataRole.FontRole)
        font = QFont(font) if isinstance(font, QFont) else QFont(option.font)
        colour = QColor(t.text if kind not in (MUTED,) else t.text_secondary) if enabled else QColor(t.disabled_text)
        left = rect.left() + _PAD + (3 if index.column() == 0 else 0)
        right = rect.right() - _PAD
        if kind == STATUS:
            key = index.data(STATUS_KEY_ROLE)
            if key in t.status:
                self._dot(painter, QRectF(left, rect.center().y() - _DOT / 2 + 0.5, _DOT, _DOT), t.status[key], enabled, t)
                left += _DOT + 8
        if kind in (MONO, MONO_RIGHT):
            font = self._mono_font(font)
        painter.setFont(font)
        painter.setPen(colour)
        text_rect = QRect(left, rect.top(), max(0, right - left), rect.height())
        # A status cell keeps the start of its sentence (the outcome) and gives up the end; other text is cut in the middle.
        mode = Qt.TextElideMode.ElideRight if kind == STATUS else option.textElideMode
        elided = painter.fontMetrics().elidedText(text, mode, text_rect.width())
        align = Qt.AlignmentFlag.AlignVCenter | (
            Qt.AlignmentFlag.AlignRight if kind == MONO_RIGHT else Qt.AlignmentFlag.AlignLeft
        )
        painter.drawText(text_rect, int(align), elided)
        if option.state & QStyle.StateFlag.State_HasFocus and enabled:
            painter.setPen(QPen(QColor(t.accent), 2))
            painter.setBrush(Qt.BrushStyle.NoBrush)
            painter.drawRect(QRectF(rect).adjusted(1.5, 1.5, -1.5, -1.5))
        painter.restore()

    @staticmethod
    def _edge_bar(painter: QPainter, rect: QRect, t: tk.Tokens, selected: bool, problem) -> None:
        colour = t.accent if selected else (t.status[problem].fg if problem in t.status else None)
        if colour:
            painter.fillRect(QRect(rect.left(), rect.top(), 3, rect.height()), QColor(colour))

    @staticmethod
    def _dot(painter: QPainter, box: QRectF, style: tk.StatusStyle, enabled: bool, t: tk.Tokens) -> None:
        colour = QColor(style.fg if enabled else t.disabled_text)
        if style.shape == "solid":
            painter.setPen(Qt.PenStyle.NoPen)
            painter.setBrush(colour)
            painter.drawEllipse(box)
            return
        pen = QPen(colour, 1.5)
        if style.shape == "dashed":
            pen.setStyle(Qt.PenStyle.CustomDashLine)
            pen.setDashPattern([1.4, 1.4])
        painter.setPen(pen)
        painter.setBrush(Qt.BrushStyle.NoBrush)
        painter.drawEllipse(box.adjusted(0.75, 0.75, -0.75, -0.75))
