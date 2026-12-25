"""Rolling speed sparkline (plan item 7) — custom-painted QWidget, no chart lib needed."""
from __future__ import annotations

from collections import deque

from PySide6.QtCore import Qt
from PySide6.QtGui import QPainter, QPen, QColor
from PySide6.QtWidgets import QWidget


class Sparkline(QWidget):
    def __init__(self, parent=None, max_samples: int = 60) -> None:
        super().__init__(parent)
        self._samples: deque[float] = deque(maxlen=max_samples)
        self.setMinimumHeight(36)
        self.setMinimumWidth(120)

    def push(self, value: float) -> None:
        self._samples.append(max(0.0, float(value)))
        self.update()

    def set_samples(self, values) -> None:
        self._samples.clear()
        self._samples.extend(max(0.0, float(v)) for v in values)
        self.update()

    def clear(self) -> None:
        self._samples.clear()
        self.update()

    def paintEvent(self, event) -> None:  # noqa: N802
        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        rect = self.rect()
        painter.fillRect(rect, QColor("#20232a"))
        if len(self._samples) < 2:
            painter.end()
            return
        values = list(self._samples)
        vmax = max(values) or 1.0
        w = rect.width()
        h = rect.height()
        step = w / max(1, len(values) - 1)
        pen = QPen(QColor("#2f6fed"))
        pen.setWidth(2)
        painter.setPen(pen)
        points = []
        for i, v in enumerate(values):
            x = i * step
            y = h - (v / vmax) * (h - 4) - 2
            points.append((x, y))
        for (x1, y1), (x2, y2) in zip(points, points[1:]):
            painter.drawLine(int(x1), int(y1), int(x2), int(y2))
        painter.end()
