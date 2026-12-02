"""The panel beside (or below) the Registered files list: what is stored about the selected file, or the single-file review.

Two modes share one panel, and switching between them never touches either one's content:

* **Selected file**: the registered file selected in the list, described from stored data only (no file is opened).
* **Review**: the existing single-file workflow (details of a chosen file, its digest, Calculate, Verify, Register). Its
  widgets are built by the main window and handed in; the panel only shows or hides them, so an operation that is running
  there, and whatever it produced, is still there when the user comes back to it.
"""

from __future__ import annotations

from dataclasses import dataclass

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import QFrame, QGridLayout, QHBoxLayout, QLabel, QPushButton, QScrollArea, QStackedWidget, QVBoxLayout, QWidget

from . import timefmt
from .storage import RegisteredFile
from .ui.delegates import split_status_text
from .ui.widgets import Card, StatusChip, WrapText, repolish

MODE_SELECTED = "selected"
MODE_REVIEW = "review"

NOTHING_SELECTED = "Select a registered file in the list to see what is stored about it."
NOTHING_REGISTERED = "Nothing is registered yet. Choose “Select File…” to review a file and register it."
HISTORICAL_NOTE = (
    "Stored results describe the file at the moment they were recorded. They do not show its state now: "
    "verify again to check it."
)
COMPACT_MAX_HEIGHT = 250  # the dock below the table, when it is open


@dataclass(frozen=True)
class FileFacts:
    """What the list already knows about one file's latest attempt and last definitive verification.

    ``attempt_at`` and ``definitive_at`` are the stored UTC timestamps (None when there is none): the panel shows them
    as exact local times, with their UTC offset, under the relative ages in ``attempt`` and ``definitive``.
    """

    attempt: str
    attempt_key: str | None
    definitive: str
    definitive_key: str | None
    attempt_at: str | None = None
    definitive_at: str | None = None


_split = split_status_text


class _FactRow(QWidget):
    """A caption, a status chip and the rest of the sentence under it."""

    def __init__(self, caption: str, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._caption = QLabel(caption)
        self._caption.setProperty("role", "hint")
        self.chip = StatusChip()
        self._rest = QLabel()
        self._rest.setWordWrap(True)
        self._rest.setProperty("role", "secondary")
        self._rest.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        self._exact = QLabel()  # the exact local time, with its offset from UTC; the UTC time is in its tooltip
        self._exact.setProperty("role", "hint")
        self._exact.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        chip_row = QHBoxLayout()
        chip_row.setContentsMargins(0, 0, 0, 0)
        chip_row.addWidget(self.chip)
        chip_row.addStretch(1)
        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(3)
        layout.addWidget(self._caption)
        layout.addLayout(chip_row)
        layout.addWidget(self._rest)
        layout.addWidget(self._exact)

    def show_fact(self, key: str | None, text: str, at: str | None = None) -> None:
        self._exact.setVisible(bool(at))
        if at:
            self._exact.setText(timefmt.exact_local(at))
            self._exact.setToolTip(timefmt.exact_tooltip(at))
        if key is None:
            self.chip.set_status(None, "")
            self.chip.setVisible(False)
            self._rest.setText(text)
            return
        label, rest = _split(text)
        self.chip.setVisible(True)
        self.chip.set_status(key, label)
        self._rest.setText(rest)
        self._rest.setVisible(bool(rest))

    def texts(self) -> tuple[str, str]:
        return self.chip.label(), self._rest.text()

    def exact_text(self) -> str:
        return self._exact.text() if not self._exact.isHidden() else ""


class SelectedFileView(QWidget):
    """The 'Selected file' page: nothing selected, several selected, or one file's stored facts."""

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self._empty = QLabel(NOTHING_SELECTED)
        self._empty.setWordWrap(True)
        self._empty.setProperty("role", "hint")

        self._multi = QLabel()
        self._multi.setProperty("role", "card-title")
        self._multi_note = QLabel(
            "Verify Selected checks every selected file that has a trusted baseline, one after another, as one run."
        )
        self._multi_note.setWordWrap(True)
        self._multi_note.setProperty("role", "hint")

        self._name = WrapText()  # wraps anywhere, so a long file name never widens the panel
        self._name.setProperty("plain", True)
        self._name.setProperty("title", True)
        self._name.setAccessibleName("File name")
        self._path = WrapText()
        self._path.setProperty("plain", True)
        self._path.setProperty("mono", True)
        self._path.setAccessibleName("Full path")
        self.attempt = _FactRow("Latest attempt")
        self.definitive = _FactRow("Last definitive verification")

        self._values: dict[str, WrapText] = {}
        grid = QGridLayout()
        grid.setContentsMargins(0, 0, 0, 0)
        grid.setHorizontalSpacing(12)
        grid.setVerticalSpacing(5)
        for row, name in enumerate(("Registered", "Size when registered", "Baseline", "Baseline created")):
            caption = QLabel(name)
            caption.setProperty("role", "hint")
            value = WrapText("—")
            value.setProperty("plain", True)
            value.setAccessibleName(name)
            value.set_break_anywhere(False)  # sentences and times wrap at spaces; only the hash (set later) breaks anywhere
            grid.addWidget(caption, row, 0, Qt.AlignmentFlag.AlignTop)
            grid.addWidget(value, row, 1)
            self._values[name] = value
        grid.setColumnStretch(1, 1)
        self._baseline_value = self._values["Baseline"]

        self._note = QLabel(HISTORICAL_NOTE)
        self._note.setWordWrap(True)
        self._note.setProperty("role", "hint")

        self.actions = QVBoxLayout()
        self.actions.setContentsMargins(0, 4, 0, 0)
        self.actions.setSpacing(8)

        self._single = QWidget()
        single = QVBoxLayout(self._single)
        single.setContentsMargins(0, 0, 0, 0)
        single.setSpacing(10)
        single.addWidget(self._name)
        single.addWidget(self._path)
        single.addWidget(self.attempt)
        single.addWidget(self.definitive)
        single.addLayout(grid)
        single.addWidget(self._note)

        layout = QVBoxLayout(self)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(10)
        layout.addWidget(self._empty)
        layout.addWidget(self._multi)
        layout.addWidget(self._multi_note)
        layout.addWidget(self._single)
        layout.addLayout(self.actions)
        layout.addStretch(1)
        self.show_selection(0, None, None)

    def show_selection(self, count: int, record: RegisteredFile | None, facts: FileFacts | None, *,
                       library_empty: bool = False) -> None:
        self._empty.setText(NOTHING_REGISTERED if library_empty else NOTHING_SELECTED)
        self._empty.setVisible(count == 0)
        self._multi.setVisible(count > 1)
        self._multi_note.setVisible(count > 1)
        self._single.setVisible(count == 1 and record is not None)
        if count > 1:
            self._multi.setText(f"{count:,} files selected")
        if count != 1 or record is None:
            return
        self._name.setText(record.file_name)
        self._path.setText(record.path)
        if facts is not None:
            self.attempt.show_fact(facts.attempt_key, facts.attempt, facts.attempt_at)
            self.definitive.show_fact(facts.definitive_key, facts.definitive, facts.definitive_at)
        self._set_time("Registered", record.registered_at)
        self._values["Size when registered"].setText(f"{record.size_bytes:,} bytes")
        hashed = bool(record.baseline_sha256)
        self._baseline_value.setProperty("mono", hashed)  # a hash is monospaced; the sentence below is not
        self._baseline_value.set_break_anywhere(hashed)
        repolish(self._baseline_value)
        if record.baseline_sha256:
            self._baseline_value.setText(record.baseline_sha256)
            self._set_time("Baseline created", record.baseline_created_at)
        else:
            self._baseline_value.setText("None: registered without a baseline")
            self._set_time("Baseline created", None)

    def _set_time(self, name: str, iso: str | None) -> None:
        """A stored time as its relative age, then the exact local time with its UTC offset; the tooltip adds UTC."""
        value = self._values[name]
        if not iso:
            value.setText("—")
            value.setToolTip("")
            return
        value.setText(f"{timefmt.age_text(iso)} · {timefmt.exact_local(iso)}")
        value.setToolTip(timefmt.exact_tooltip(iso))

    # -- readers (used by tests) -----------------------------------------------------------------------------------------------

    def name_text(self) -> str:
        return self._name.text()

    def path_text(self) -> str:
        return self._path.text()

    def value(self, name: str) -> str:
        return self._values[name].text()

    def is_showing_one(self) -> bool:
        return not self._single.isHidden()

    def is_showing_many(self) -> bool:
        return not self._multi.isHidden()

    def is_showing_nothing(self) -> bool:
        return not self._empty.isHidden()

    def many_text(self) -> str:
        return self._multi.text()


class FilePanel(Card):
    """The right-hand panel (the dock below the table in a narrow window): a mode switch over one of two pages."""

    modeChanged = Signal(str)
    foldedChanged = Signal(bool)

    def __init__(self, review_widget: QWidget, parent: QWidget | None = None) -> None:
        super().__init__(parent, padding=(14, 12, 14, 12))
        self.setObjectName("FilePanel")
        self._mode = MODE_SELECTED
        self._compact = False
        self._folded = False

        self._tab_selected = self._tab("Selected file")
        self._tab_review = self._tab("Review a file")
        self._tab_selected.clicked.connect(lambda: self.set_mode(MODE_SELECTED))
        self._tab_review.clicked.connect(lambda: self.set_mode(MODE_REVIEW))
        self._summary = QLabel()
        self._summary.setProperty("role", "hint")
        self._summary.setVisible(False)
        self._fold = QPushButton("Show details")
        self._fold.setProperty("role", "ghost")
        self._fold.setVisible(False)
        self._fold.clicked.connect(lambda: self.set_folded(not self._folded))
        head = QHBoxLayout()
        head.setContentsMargins(0, 0, 0, 0)
        head.setSpacing(6)
        head.addWidget(self._tab_selected)
        head.addWidget(self._tab_review)
        head.addWidget(self._summary, 1)
        head.addStretch(1)
        head.addWidget(self._fold)

        self.selected_view = SelectedFileView()
        self.review_widget = review_widget
        self._stack = QStackedWidget()
        self._stack.addWidget(self.selected_view)
        self._stack.addWidget(review_widget)
        self._scroll = QScrollArea()
        self._scroll.setWidgetResizable(True)
        self._scroll.setFrameShape(QFrame.Shape.NoFrame)
        self._scroll.setHorizontalScrollBarPolicy(Qt.ScrollBarPolicy.ScrollBarAlwaysOff)
        self._scroll.setWidget(self._stack)
        self._scroll.viewport().setAutoFillBackground(False)
        self._stack.setAutoFillBackground(False)

        self.body.setSpacing(10)
        self.body.addLayout(head)
        self.body.addWidget(self._scroll, 1)
        self.set_review_available(False)
        self._sync_tabs()

    @staticmethod
    def _tab(label: str) -> QPushButton:
        button = QPushButton(label)
        button.setProperty("seg", True)
        button.setCheckable(True)
        button.setAutoExclusive(False)
        button.setCursor(Qt.CursorShape.PointingHandCursor)
        return button

    # -- mode -----------------------------------------------------------------------------------------------------------------

    def mode(self) -> str:
        return self._mode

    def set_mode(self, mode: str) -> None:
        if mode == MODE_REVIEW and not self._tab_review.isEnabled():
            return
        changed = mode != self._mode
        self._mode = mode
        self._stack.setCurrentWidget(self.review_widget if mode == MODE_REVIEW else self.selected_view)
        self._sync_tabs()
        if changed:
            self.modeChanged.emit(mode)

    def set_review_available(self, available: bool) -> None:
        """The review tab is usable while a file is under review or an operation is running on it."""
        if available == self._tab_review.isEnabled() and self._tab_review.property("seg") is True:
            return  # nothing changed (this is called after every button update)
        self._tab_review.setEnabled(available)
        if not available and self._mode == MODE_REVIEW:
            self.set_mode(MODE_SELECTED)
        repolish(self._tab_review)

    def review_available(self) -> bool:
        return self._tab_review.isEnabled()

    def _sync_tabs(self) -> None:
        self._tab_selected.setChecked(self._mode == MODE_SELECTED)
        self._tab_review.setChecked(self._mode == MODE_REVIEW)

    # -- compact form (the dock) ----------------------------------------------------------------------------------------------

    def is_compact(self) -> bool:
        return self._compact

    def is_folded(self) -> bool:
        return self._folded

    def set_compact(self, compact: bool) -> None:
        self._compact = compact
        self._fold.setVisible(compact)
        self._summary.setVisible(compact)
        self._scroll.setMaximumHeight(COMPACT_MAX_HEIGHT if compact else 16777215)
        self._apply_fold()

    def set_folded(self, folded: bool) -> None:
        if folded == self._folded:
            return
        self._folded = folded
        self._apply_fold()
        self.foldedChanged.emit(folded)

    def _apply_fold(self) -> None:
        folded = self._compact and self._folded
        self._scroll.setVisible(not folded)
        self._fold.setText("Show details" if folded else "Hide details")
        self.setMaximumHeight(16777215)

    def set_summary(self, text: str) -> None:
        """One line shown next to the tabs while the dock is folded: what the panel would show if it were open."""
        self._summary.setText(text)

    def summary(self) -> str:
        return self._summary.text()

    def tab_labels(self) -> tuple[str, str]:
        return self._tab_selected.text(), self._tab_review.text()


__all__ = ["FileFacts", "FilePanel", "MODE_REVIEW", "MODE_SELECTED", "SelectedFileView"]
