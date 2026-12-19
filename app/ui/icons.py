"""自绘图标：QPainter 生成多尺寸 QIcon，清晰且无需外部图片资源。

参考 CXPurePlayer 的实现方式：播放/暂停/静音等控制按钮只显示图标，
颜色随主题文本色变化，避免深/浅主题下图标看不清。
"""

from __future__ import annotations

from functools import lru_cache

from PySide6.QtCore import QPointF, Qt
from PySide6.QtGui import QBrush, QColor, QIcon, QPainter, QPainterPath, QPen, QPixmap

SIZE_STEPS = (16, 20, 24, 32, 48, 64)


def _draw(painter: QPainter, name: str, size: int, color: QColor) -> None:
    s = float(size)
    c = s / 2.0
    pen = QPen(color)
    pen.setWidthF(max(1.3, s / 16.0))
    pen.setCapStyle(Qt.PenCapStyle.RoundCap)
    pen.setJoinStyle(Qt.PenJoinStyle.RoundJoin)
    painter.setPen(pen)
    painter.setBrush(Qt.BrushStyle.NoBrush)
    painter.setRenderHint(QPainter.RenderHint.Antialiasing, True)

    def triangle(points, fill=True):
        path = QPainterPath()
        path.moveTo(QPointF(*points[0]))
        for point in points[1:]:
            path.lineTo(QPointF(*point))
        path.closeSubpath()
        if fill:
            painter.setBrush(QBrush(color))
        painter.drawPath(path)
        painter.setBrush(Qt.BrushStyle.NoBrush)

    if name == "play":
        triangle([(c - s * 0.16, c - s * 0.25),
                  (c + s * 0.28, c),
                  (c - s * 0.16, c + s * 0.25)])
    elif name == "pause":
        painter.setBrush(QBrush(color))
        painter.drawRoundedRect(c - s * 0.22, c - s * 0.26, s * 0.14, s * 0.52,
                                s * 0.03, s * 0.03)
        painter.drawRoundedRect(c + s * 0.08, c - s * 0.26, s * 0.14, s * 0.52,
                                s * 0.03, s * 0.03)
        painter.setBrush(Qt.BrushStyle.NoBrush)
    elif name == "stop":
        painter.setBrush(QBrush(color))
        painter.drawRoundedRect(c - s * 0.23, c - s * 0.23, s * 0.46, s * 0.46,
                                s * 0.05, s * 0.05)
        painter.setBrush(Qt.BrushStyle.NoBrush)
    elif name == "volume":
        triangle([(c - s * 0.30, c - s * 0.10), (c - s * 0.14, c - s * 0.10),
                  (c + s * 0.02, c - s * 0.26), (c + s * 0.02, c + s * 0.26),
                  (c - s * 0.14, c + s * 0.10), (c - s * 0.30, c + s * 0.10)])
        painter.drawArc(c - s * 0.02, c - s * 0.18, s * 0.34, s * 0.36,
                        -70 * 16, 140 * 16)
        painter.drawArc(c - s * 0.02, c - s * 0.32, s * 0.52, s * 0.64,
                        -65 * 16, 130 * 16)
    elif name == "mute":
        triangle([(c - s * 0.30, c - s * 0.10), (c - s * 0.14, c - s * 0.10),
                  (c + s * 0.02, c - s * 0.26), (c + s * 0.02, c + s * 0.26),
                  (c - s * 0.14, c + s * 0.10), (c - s * 0.30, c + s * 0.10)])
        painter.drawLine(c + s * 0.12, c - s * 0.14, c + s * 0.36, c + s * 0.14)
        painter.drawLine(c + s * 0.36, c - s * 0.14, c + s * 0.12, c + s * 0.14)
    elif name == "chevron_up":
        painter.drawLine(c - s * 0.24, c + s * 0.10, c, c - s * 0.16)
        painter.drawLine(c, c - s * 0.16, c + s * 0.24, c + s * 0.10)
    elif name == "chevron_down":
        painter.drawLine(c - s * 0.24, c - s * 0.10, c, c + s * 0.16)
        painter.drawLine(c, c + s * 0.16, c + s * 0.24, c - s * 0.10)
    elif name in ("zoom_in", "zoom_out"):
        # 放大镜：圆形镜片 + 右下手柄，镜片内为 + / −
        mx, my, r = c - s * 0.07, c - s * 0.07, s * 0.23
        painter.drawEllipse(QPointF(mx, my), r, r)
        painter.drawLine(mx + r * 0.7, my + r * 0.7,
                         mx + r * 1.30, my + r * 1.30)
        arm = s * 0.10
        painter.drawLine(mx - arm, my, mx + arm, my)
        if name == "zoom_in":
            painter.drawLine(mx, my - arm, mx, my + arm)
    elif name in ("timeline_hide", "timeline_show"):
        # 时间轴面板：上方矩形表示区域，下方箭头表示收起 / 展开
        painter.drawRoundedRect(c - s * 0.33, c - s * 0.32, s * 0.66, s * 0.36,
                                s * 0.04, s * 0.04)
        if name == "timeline_hide":
            painter.drawLine(c - s * 0.17, c + s * 0.20, c, c + s * 0.37)
            painter.drawLine(c, c + s * 0.37, c + s * 0.17, c + s * 0.20)
        else:
            painter.drawLine(c - s * 0.17, c + s * 0.37, c, c + s * 0.20)
            painter.drawLine(c, c + s * 0.20, c + s * 0.17, c + s * 0.37)
    elif name == "file":
        # 纸张轮廓 + 右上角折角 + 三条文本线（线性风格，供清理弹窗「打开文件」用）
        painter.drawPolyline([
            QPointF(s * 0.24, s * 0.10), QPointF(s * 0.66, s * 0.10),
            QPointF(s * 0.82, s * 0.26), QPointF(s * 0.82, s * 0.90),
            QPointF(s * 0.24, s * 0.90), QPointF(s * 0.24, s * 0.10),
        ])
        painter.drawPolyline([
            QPointF(s * 0.66, s * 0.10), QPointF(s * 0.66, s * 0.26),
            QPointF(s * 0.82, s * 0.26),
        ])
        for fy in (0.44, 0.60, 0.76):
            painter.drawLine(QPointF(s * 0.38, s * fy), QPointF(s * 0.70, s * fy))
    elif name == "folder":
        # 文件夹轮廓 + 顶部标签凸起（供清理弹窗「打开目录」用）
        painter.drawPolyline([
            QPointF(s * 0.10, s * 0.28), QPointF(s * 0.42, s * 0.28),
            QPointF(s * 0.50, s * 0.38), QPointF(s * 0.90, s * 0.38),
            QPointF(s * 0.90, s * 0.82), QPointF(s * 0.10, s * 0.82),
            QPointF(s * 0.10, s * 0.28),
        ])
    elif name == "trash":
        # 垃圾桶：提手 + 盖子 + 桶身 + 三条竖纹
        lid_y = c - s * 0.22
        painter.drawLine(c - s * 0.10, lid_y - s * 0.06, c + s * 0.10, lid_y - s * 0.06)
        painter.drawLine(c - s * 0.14, lid_y - s * 0.06, c - s * 0.10, lid_y)
        painter.drawLine(c + s * 0.14, lid_y - s * 0.06, c + s * 0.10, lid_y)
        painter.drawLine(c - s * 0.30, lid_y, c + s * 0.30, lid_y)
        top = lid_y + s * 0.03
        bottom = c + s * 0.32
        painter.drawLine(c - s * 0.24, top, c - s * 0.18, bottom)
        painter.drawLine(c + s * 0.24, top, c + s * 0.18, bottom)
        painter.drawLine(c - s * 0.18, bottom, c + s * 0.18, bottom)
        for dx in (-0.09, 0.0, 0.09):
            painter.drawLine(c + s * dx, top + s * 0.05,
                             c + s * dx * 0.85, bottom - s * 0.04)
    else:
        painter.drawEllipse(c, c, s * 0.36, s * 0.36)


@lru_cache(maxsize=128)
def make_icon(name: str, color_hex: str) -> QIcon:
    qicon = QIcon()
    color = QColor(color_hex)
    for size in SIZE_STEPS:
        pixmap = QPixmap(size, size)
        pixmap.fill(Qt.GlobalColor.transparent)
        painter = QPainter(pixmap)
        _draw(painter, name, size, color)
        painter.end()
        qicon.addPixmap(pixmap)
    return qicon


def icon(name: str, color: str = "#dbe3f0") -> QIcon:
    """返回指定名称/颜色的 QIcon（结果缓存，重复调用开销极低）。"""
    return make_icon(name, color)
