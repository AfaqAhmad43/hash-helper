"""The restore preview: what a backup holds compared with the current database, what restoring does, and the explicit confirmation.

Nothing is changed by this dialog. Accepting it only means the user confirmed; the caller then writes the pending request.
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import (
    QCheckBox,
    QDialog,
    QDialogButtonBox,
    QGridLayout,
    QLabel,
    QPushButton,
    QVBoxLayout,
)

from . import timefmt

ROWS = (
    ("registered_files", "Registered files"),
    ("baselines", "Trusted baselines"),
    ("verification_runs", "Verification runs"),
    ("verification_results", "Verification results"),
    ("activity_log", "Activity entries"),
)


def statements(*, kind_label: str, backup_schema: int, current_schema: int, have_current: bool) -> list[str]:
    """What restoring does, in plain sentences (a pure function, so the wording is tested)."""
    lines = [
        "Restoring replaces every record in the current database with the records in this backup.",
        "Files registered after this backup was made will no longer be registered (the files themselves are not touched), and "
        "trusted baselines will be exactly those in the backup.",
        "Results and activity recorded after this backup was made stay available only in the pre-restore backup, which is "
        "made and validated first. If that backup cannot be made, nothing is replaced.",
        "No file on disk is changed: not your files, and not any backup.",
    ]
    if backup_schema < current_schema:
        lines.append(
            f"This {kind_label.lower()} uses an older schema (version {backup_schema}). After the restore it is upgraded by the "
            "normal start-up upgrade, after a new safety copy.")
    lines.append(
        "It is applied the next time Hash-Helper starts, before anything else, and only if no other Hash-Helper window is "
        "running. Until then nothing changes, and you can withdraw the request.")
    lines.append(
        "The record that this restore was requested is kept in the current database, which a successful restore replaces, so "
        "it will not appear after the restore. The restore's result is recorded in the restored database.")
    if not have_current:
        lines.append("The current database could not be read, so it is not compared here.")
    return lines


def _cell(summary: dict | None, key: str) -> str:
    if summary is None:
        return "—"
    counts = summary.get("counts", {})
    return f"{counts[key]:,}" if key in counts else "—"


def _when(value) -> str:
    return timefmt.exact_local(value) if value else "—"


class RestorePreviewDialog(QDialog):
    CONFIRM_TEXT = "I understand that this replaces the whole current database."

    def __init__(
        self, *, backup_name: str, kind_label: str, created_at: str, backup_schema: int, current_schema: int, app_version: str,
        size: int, backup: dict, current: dict | None, parent=None,
    ) -> None:
        super().__init__(parent)
        self.setWindowTitle("Restore from a backup")
        self.setModal(True)
        self.setMinimumWidth(620)
        layout = QVBoxLayout(self)
        layout.setSpacing(10)
        title = QLabel(f"Restore from {backup_name}")
        title.setProperty("role", "h2")
        title.setWordWrap(True)
        title.setTextInteractionFlags(Qt.TextInteractionFlag.TextSelectableByMouse)
        facts = QLabel(
            f"{kind_label} · created {_when(created_at)} · schema version {backup_schema} · {size:,} bytes · made by "
            f"Hash-Helper {app_version}")
        facts.setWordWrap(True)
        facts.setProperty("role", "secondary")
        layout.addWidget(title)
        layout.addWidget(facts)

        grid = QGridLayout()
        grid.setHorizontalSpacing(24)
        grid.setVerticalSpacing(4)
        for column, heading in enumerate(("", "Current database", "This backup")):
            label = QLabel(heading)
            label.setProperty("role", "hint")
            grid.addWidget(label, 0, column)
        rows = [(label, _cell(current, key), _cell(backup, key)) for key, label in ROWS]
        rows.append(("Newest run", _when(current.get("newest_run")) if current else "—", _when(backup.get("newest_run"))))
        rows.append(("Newest activity", _when(current.get("newest_activity")) if current else "—", _when(backup.get("newest_activity"))))
        for row, (name, now, then) in enumerate(rows, start=1):
            grid.addWidget(QLabel(name), row, 0)
            for column, text in ((1, now), (2, then)):
                value = QLabel(text)
                value.setAccessibleName(f"{name}: {'current' if column == 1 else 'backup'}")
                grid.addWidget(value, row, column)
        layout.addLayout(grid)

        for sentence in statements(
                kind_label=kind_label, backup_schema=backup_schema, current_schema=current_schema, have_current=current is not None):
            line = QLabel(sentence)
            line.setWordWrap(True)
            layout.addWidget(line)

        self.confirm = QCheckBox(self.CONFIRM_TEXT)
        layout.addWidget(self.confirm)
        buttons = QDialogButtonBox()
        self.restore_button = QPushButton("Restore at next start…")
        self.restore_button.setEnabled(False)
        self.restore_button.setAutoDefault(False)  # never the default: confirming is a deliberate act
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setDefault(True)
        buttons.addButton(self.restore_button, QDialogButtonBox.ButtonRole.AcceptRole)
        buttons.addButton(self.cancel_button, QDialogButtonBox.ButtonRole.RejectRole)
        layout.addWidget(buttons)
        self.confirm.toggled.connect(self.restore_button.setEnabled)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
