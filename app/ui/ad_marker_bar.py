"""广告起点标记条：位于进度条下方，用三角标出每个疑似广告起点，点击即跳转。"""

from __future__ import annotations

from typing import List

from PySide6.QtCore import QPointF, Qt, Signal
from PySide6.QtGui import QColor, QMouseEvent, QPainter, QPolygonF, QWheelEvent
from PySide6.QtWidgets import QSizePolicy, QWidget

from ..core.ui_scale import ui_px
from ..core.theme import palette


class AdMarkerBar(QWidget):
    """与 Timeline._Canvas 共用时间映射的窄条，只画广告起点三角。"""

    adSeekRequested = Signal(float)

    def __init__(self, canvas, parent=None):
        super().__init__(parent)
        self.canvas = canvas
        self.starts: List[float] = []
        self.hit_radius = ui_px(7)
        self.setFixedHeight(ui_px(18))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    def setStarts(self, starts: List[float]) -> None:  # noqa: N802
        self.starts = sorted(float(v) for v in starts)
        self.setVisible(bool(self.starts))
        self.update()

    def clear(self) -> None:
        self.setStarts([])

    def _hit(self, x: float) -> float | None:
        best = None
        best_dist = self.hit_radius
        for t in self.starts:
            dist = abs(self.canvas.t_to_x(t) - x)
            if dist <= best_dist:
                best = t
                best_dist = dist
        return best

    def paintEvent(self, event) -> None:  # noqa: N802
        p = palette()
        painter = QPainter(self)
        painter.fillRect(self.rect(), QColor(p["panel_alt"]))
        w, h = self.width(), self.height()
        if not self.starts or self.canvas.duration <= 0:
            return
        half = ui_px(5)
        top = (h - ui_px(8)) / 2
        bottom = top + ui_px(8)
        painter.setPen(Qt.PenStyle.NoPen)
        painter.setBrush(QColor(p["playhead"]))
        for t in self.starts:
            x = self.canvas.t_to_x(t)
            if x < -half or x > w + half:
                continue
            tri = QPolygonF([QPointF(x, top), QPointF(x + half, bottom),
                             QPointF(x - half, bottom)])
            painter.drawPolygon(tri)

    def mousePressEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        if event.button() == Qt.MouseButton.LeftButton:
            hit = self._hit(event.position().x())
            if hit is not None:
                self.adSeekRequested.emit(hit)
                event.accept()
                return
        super().mousePressEvent(event)

    def mouseMoveEvent(self, event: QMouseEvent) -> None:  # noqa: N802
        self.setCursor(Qt.CursorShape.PointingHandCursor
                       if self._hit(event.position().x()) is not None
                       else Qt.CursorShape.ArrowCursor)
        super().mouseMoveEvent(event)

    def wheelEvent(self, event: QWheelEvent) -> None:  # noqa: N802
        # 与进度条一致：滚轮平移、Ctrl+滚轮缩放
        if self.canvas.duration <= 0:
            return
        angle = event.angleDelta().y()
        if event.modifiers() & Qt.KeyboardModifier.ControlModifier:
            self.canvas.set_zoom(self.canvas.zoom * (1.25 if angle > 0 else 0.8),
                                 self.canvas.x_to_t(event.position().x()))
        else:
            self.canvas.set_offset(self.canvas.offset - angle / 120 * self.canvas.visible * 0.08)
        event.accept()
