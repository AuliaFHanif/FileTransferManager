"""Preview pane for the Browse page (plan Phase 4b F2): larger thumbnail + name/size/dimensions."""
from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QLabel, QVBoxLayout, QWidget

from .models import format_size
from .thumbs import kind_pixmap, thumb_key

PREVIEW_PX = 256


class PreviewPane(QWidget):
    """Shows the 256 px thumbnail and metadata for a single selected image (or a hint)."""

    def __init__(self, thumbs, parent=None) -> None:
        super().__init__(parent)
        self.thumbs = thumbs
        self._current_key: str | None = None
        self._callbacks: dict[str, object] = {}
        self.setFixedWidth(300)

        root = QVBoxLayout(self)
        root.setContentsMargins(8, 0, 0, 0)
        root.setSpacing(6)

        heading = QLabel("Preview")
        heading.setObjectName("SubHeading")
        root.addWidget(heading)

        self.image_label = QLabel("")
        self.image_label.setObjectName("PreviewImage")
        self.image_label.setFixedSize(PREVIEW_PX, PREVIEW_PX)
        self.image_label.setAlignment(Qt.AlignCenter)
        root.addWidget(self.image_label)

        self.name_label = QLabel("")
        self.name_label.setWordWrap(True)
        self.name_label.setStyleSheet("font-weight: 600;")
        root.addWidget(self.name_label)
        self.size_label = QLabel("")
        root.addWidget(self.size_label)
        self.dims_label = QLabel("")
        root.addWidget(self.dims_label)
        self.hint_label = QLabel("Select an image to preview")
        self.hint_label.setObjectName("SubHeading")
        self.hint_label.setWordWrap(True)
        root.addWidget(self.hint_label)
        root.addStretch(1)
        self.clear()

    def clear(self) -> None:
        self._current_key = None
        self.image_label.clear()
        self.image_label.setText("")
        self.image_label.setToolTip("")
        self.name_label.setText("")
        self.size_label.setText("")
        self.dims_label.setText("")
        self.hint_label.setVisible(True)

    def current_key(self) -> str | None:
        return self._current_key

    def _callback_for(self, key: str):
        callback = self._callbacks.get(key)
        if callback is None:
            def callback(pixmap, key=key):
                self._on_thumb_ready(key, pixmap)
            self._callbacks[key] = callback
        return callback

    def show_item(self, *, rel: str, is_phone: bool, size, mtime, name: str,
                  kind: str = "image") -> None:
        if kind != "image" or not rel:
            self.clear()
            return
        self._current_key = thumb_key(rel, size, mtime)
        self.hint_label.setVisible(False)
        self.name_label.setText(name or "")
        self.size_label.setText(format_size(size) if size is not None else "")
        dims = self.thumbs.dimensions(rel, size, mtime)
        self.dims_label.setText(f"{dims[0]}\u00d7{dims[1]}" if dims else "")
        pixmap = self.thumbs.request(rel, is_phone, size, mtime, self._callback_for(self._current_key))
        if pixmap is not None:
            self._set_pixmap(pixmap)
        else:
            self.image_label.setPixmap(kind_pixmap("image", 96))

    def _on_thumb_ready(self, key: str, pixmap) -> None:
        if key != self._current_key:
            return
        if pixmap is not None and not pixmap.isNull():
            self._set_pixmap(pixmap)
            dims = self.thumbs.store.dimensions(key)
            if dims:
                self.dims_label.setText(f"{dims[0]}\u00d7{dims[1]}")
        else:
            self.image_label.setPixmap(kind_pixmap("image", 96))

    def _set_pixmap(self, pixmap) -> None:
        self.image_label.setPixmap(pixmap.scaled(PREVIEW_PX, PREVIEW_PX, Qt.KeepAspectRatio,
                                                 Qt.SmoothTransformation))
