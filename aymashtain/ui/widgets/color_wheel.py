"""HSV colour wheel with a value slider, emitting live RGB while dragging."""

from __future__ import annotations

import colorsys
import math

from PySide6.QtCore import QPointF, Qt, Signal
from PySide6.QtGui import QColor, QImage, QPainter, QPen, QPixmap
from PySide6.QtWidgets import QWidget


class ColorWheel(QWidget):
    color_changed = Signal(int, int, int)
    color_committed = Signal(int, int, int)

    def __init__(self, parent: QWidget | None = None) -> None:
        super().__init__(parent)
        self.setMinimumSize(220, 220)
        self._value = 1.0
        self._hue = 0.0
        self._saturation = 1.0
        self._wheel: QPixmap | None = None
        self.setCursor(Qt.CrossCursor)

    def sizeHint(self):  # noqa: N802
        from PySide6.QtCore import QSize
        return QSize(220, 220)

    # --- public API -------------------------------------------------------

    def set_value(self, value: float) -> None:
        new_val = max(0.0, min(1.0, value))
        if abs(self._value - new_val) > 0.005:
            self._value = new_val
            self._wheel = None
        self.update()

    def set_rgb(self, r: int, g: int, b: int) -> None:
        hue, saturation, value = colorsys.rgb_to_hsv(r / 255.0, g / 255.0, b / 255.0)
        new_val = max(value, 0.05)
        # The color wheel image only depends on value and size, not hue/saturation.
        # Avoid rebuilding 48k pixels if value didn't change significantly.
        if abs(self._value - new_val) > 0.01:
            self._wheel = None
        self._hue = hue
        self._saturation = saturation
        self._value = new_val
        self.update()

    def rgb(self) -> tuple[int, int, int]:
        r, g, b = colorsys.hsv_to_rgb(self._hue, self._saturation, self._value)
        return int(r * 255), int(g * 255), int(b * 255)

    # --- painting ---------------------------------------------------------

    def resizeEvent(self, event) -> None:  # noqa: N802 - Qt naming
        self._wheel = None
        super().resizeEvent(event)

    def _build_wheel(self) -> QPixmap:
        import numpy as np

        size = min(self.width(), self.height())
        if size <= 0:
            return QPixmap()

        radius = size / 2.0
        y, x = np.ogrid[:size, :size]
        dx = x - radius
        dy = radius - y
        distance = np.hypot(dx, dy)
        mask = distance <= radius

        angles = np.arctan2(dy, dx)
        hues = (np.degrees(angles) % 360) / 360.0
        sats = np.clip(distance / radius, 0.0, 1.0)
        vals = np.ones_like(sats) * float(self._value)

        h6 = hues * 6.0
        i = np.floor(h6).astype(int) % 6
        f = h6 - np.floor(h6)
        p = vals * (1.0 - sats)
        q = vals * (1.0 - f * sats)
        t = vals * (1.0 - (1.0 - f) * sats)

        r = np.zeros_like(vals)
        g = np.zeros_like(vals)
        b = np.zeros_like(vals)

        cases = (
            (0, vals, t, p),
            (1, q, vals, p),
            (2, p, vals, t),
            (3, p, q, vals),
            (4, t, p, vals),
            (5, vals, p, q),
        )
        for case_idx, rc, gc, bc in cases:
            idx = (i == case_idx)
            r[idx] = rc[idx]
            g[idx] = gc[idx]
            b[idx] = bc[idx]

        a = (mask * 255).astype(np.uint8)
        # ARGB32 in memory on Windows is BGRA byte order
        bgra = np.ascontiguousarray(np.dstack((
            (np.clip(b, 0, 1) * 255).astype(np.uint8),
            (np.clip(g, 0, 1) * 255).astype(np.uint8),
            (np.clip(r, 0, 1) * 255).astype(np.uint8),
            a,
        )))
        image = QImage(bgra.data, size, size, size * 4, QImage.Format_ARGB32)
        return QPixmap.fromImage(image.copy())

    def paintEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if self._wheel is None or self._wheel.width() != min(self.width(), self.height()):
            self._wheel = self._build_wheel()

        painter = QPainter(self)
        painter.setRenderHint(QPainter.Antialiasing)
        size = self._wheel.width()
        origin = QPointF((self.width() - size) / 2.0, (self.height() - size) / 2.0)
        painter.drawPixmap(origin, self._wheel)

        radius = size / 2.0
        angle = self._hue * 2 * math.pi
        marker = QPointF(
            origin.x() + radius + math.cos(angle) * self._saturation * radius,
            origin.y() + radius - math.sin(angle) * self._saturation * radius,
        )
        painter.setPen(QPen(QColor("#0B0B0F"), 3))
        painter.drawEllipse(marker, 8, 8)
        painter.setPen(QPen(QColor("#FAFAFA"), 2))
        painter.drawEllipse(marker, 8, 8)
        painter.end()

    # --- interaction ------------------------------------------------------

    def mousePressEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if event.button() == Qt.LeftButton:
            self._pick(event.position())

    def mouseMoveEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if event.buttons() & Qt.LeftButton:
            self._pick(event.position())

    def mouseReleaseEvent(self, event) -> None:  # noqa: N802 - Qt naming
        if event.button() == Qt.LeftButton:
            self.color_committed.emit(*self.rgb())

    def _pick(self, position: QPointF) -> None:
        size = min(self.width(), self.height())
        radius = size / 2.0
        center = QPointF(self.width() / 2.0, self.height() / 2.0)
        dx = position.x() - center.x()
        dy = center.y() - position.y()
        distance = math.hypot(dx, dy)

        self._hue = (math.degrees(math.atan2(dy, dx)) % 360) / 360.0
        self._saturation = min(1.0, distance / radius)
        self.update()
        self.color_changed.emit(*self.rgb())
