"""Confirm dialogs for destructive phone housekeeping (plan F1 / E22)."""
from __future__ import annotations

from PySide6.QtWidgets import (
    QDialog, QHBoxLayout, QLabel, QLineEdit, QPushButton, QVBoxLayout,
)


class DeleteConfirmDialog(QDialog):
    """Confirm deleting phone items. More than TYPED_THRESHOLD items requires typing the phrase."""

    TYPED_THRESHOLD = 20
    REQUIRED_PHRASE = "DELETE"

    def __init__(self, names: list[str], parent=None, *, detailed: bool = False) -> None:
        super().__init__(parent)
        self.names = list(names)
        self.requires_typed = len(self.names) > self.TYPED_THRESHOLD
        self.setWindowTitle("Delete from phone")
        self.setMinimumWidth(440)

        root = QVBoxLayout(self)
        root.setSpacing(8)

        count = len(self.names)
        noun = "item" if count == 1 else "items"
        self.headline_label = QLabel(f"Delete {count} {noun} from the phone?")
        font = self.headline_label.font()
        font.setBold(True)
        self.headline_label.setFont(font)
        root.addWidget(self.headline_label)

        shown = self.names[:8]
        listing = "\n".join(shown)
        if count > len(shown):
            listing += f"\n\u2026 and {count - len(shown)} more"
        self.names_label = QLabel(listing)
        root.addWidget(self.names_label)

        warning = QLabel("This permanently removes the selected item(s) from the phone. "
                         "It cannot be undone from here.")
        warning.setWordWrap(True)
        warning.setObjectName("SubHeading")
        root.addWidget(warning)

        self.hint_label = QLabel(
            f"Type {self.REQUIRED_PHRASE} to confirm deleting more than {self.TYPED_THRESHOLD} items.")
        root.addWidget(self.hint_label)
        self.confirm_edit = QLineEdit()
        self.confirm_edit.setPlaceholderText(f"Type {self.REQUIRED_PHRASE} to confirm")
        root.addWidget(self.confirm_edit)
        self.hint_label.setVisible(self.requires_typed)
        self.confirm_edit.setVisible(self.requires_typed)

        buttons = QHBoxLayout()
        buttons.addStretch(1)
        self.cancel_button = QPushButton("Cancel")
        self.cancel_button.setObjectName("Secondary")
        self.ok_button = QPushButton("Delete")
        buttons.addWidget(self.cancel_button)
        buttons.addWidget(self.ok_button)
        root.addLayout(buttons)

        self.cancel_button.clicked.connect(self.reject)
        self.ok_button.clicked.connect(self.accept)
        self.confirm_edit.textChanged.connect(self._on_text_changed)
        self._on_text_changed(self.confirm_edit.text())

    def _on_text_changed(self, text: str) -> None:
        if not self.requires_typed:
            self.ok_button.setEnabled(True)
            return
        self.ok_button.setEnabled(text.strip() == self.REQUIRED_PHRASE)

    def accept(self) -> None:  # noqa: D401 - QDialog override
        if self.requires_typed and self.confirm_edit.text().strip() != self.REQUIRED_PHRASE:
            return
        super().accept()
