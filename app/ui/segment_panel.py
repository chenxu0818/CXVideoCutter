"""右侧片段列表面板：首帧画面、开始、结束、时长。"""

from __future__ import annotations

import os
from typing import List

from PySide6.QtCore import QSize, Qt, Signal
from PySide6.QtGui import QPixmap
from PySide6.QtWidgets import (
    QAbstractItemView, QFrame, QHBoxLayout, QLabel, QListWidget,
    QListWidgetItem, QPushButton, QSizePolicy, QVBoxLayout, QWidget,
)

from ..core.ui_scale import ui_px
from ..core.ffmpeg import format_time
from ..core.i18n import tr
from ..core.models import Segment
from .icons import icon as make_icon


class _TimeLabel(QLabel):
    """可双击的时间标签，用于定位到片段起点 / 终点。"""

    doubleClicked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setCursor(Qt.CursorShape.PointingHandCursor)

    def mouseDoubleClickEvent(self, event):  # noqa: N802
        self.doubleClicked.emit()
        super().mouseDoubleClickEvent(event)


class _SegmentItem(QFrame):
    removeClicked = Signal(int)
    locateStartClicked = Signal(int)
    locateEndClicked = Signal(int)

    def __init__(self, segment: Segment, index: int, parent=None):
        super().__init__(parent)
        self.segment = segment
        self.index = index
        self.setObjectName("segmentItem")

        root = QHBoxLayout(self)
        root.setContentsMargins(6, 6, 6, 6)
        root.setSpacing(6)

        self.thumb = QLabel()
        self.thumb.setObjectName("thumb")
        self.thumb.setFixedSize(ui_px(96), ui_px(54))
        self.thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.thumb.setText(tr("无预览"))
        root.addWidget(self.thumb)

        info = QVBoxLayout()
        info.setSpacing(2)
        self.title = QLabel(f"{tr('片段 ')}{index + 1}")
        self.title.setProperty("itemTitle", True)
        info.addWidget(self.title)

        self.lbl_start = _TimeLabel()
        self.lbl_end = _TimeLabel()
        self.lbl_duration = QLabel()
        for lbl in (self.lbl_start, self.lbl_end, self.lbl_duration):
            lbl.setProperty("small", True)
        self.lbl_start.setToolTip(tr("双击定位到片段开始帧"))
        self.lbl_end.setToolTip(tr("双击定位到片段结束帧"))
        self.lbl_start.doubleClicked.connect(
            lambda: self.locateStartClicked.emit(self.segment.id)
        )
        self.lbl_end.doubleClicked.connect(
            lambda: self.locateEndClicked.emit(self.segment.id)
        )
        info.addWidget(self.lbl_start)
        info.addWidget(self.lbl_end)
        info.addWidget(self.lbl_duration)
        info.addStretch(1)
        root.addLayout(info, 1)

        self.btn_remove = QPushButton()
        self.btn_remove.setObjectName("iconButton")
        self.btn_remove.setIcon(make_icon("trash", "#e5484d"))
        self.btn_remove.setIconSize(
            QSize(ui_px(18), ui_px(18))
        )
        self.btn_remove.setFixedSize(ui_px(28), ui_px(28))
        self.btn_remove.setToolTip(tr("删除"))
        self.btn_remove.clicked.connect(lambda: self.removeClicked.emit(self.segment.id))
        root.addWidget(self.btn_remove, 0, Qt.AlignmentFlag.AlignVCenter)
        self.refresh()
        # 列表在新增/删除片段时会整体重建，必须把已经异步加载好的缩略图恢复回来
        if segment.thumbnail and os.path.isfile(segment.thumbnail):
            self.setThumbnail(segment.thumbnail)

    def refresh(self) -> None:
        s = self.segment
        self.lbl_start.setText(f"{tr('开始  ')}{format_time(s.start)}")
        self.lbl_end.setText(f"{tr('结束  ')}{format_time(s.end)}")
        self.lbl_duration.setText(f"{tr('时长  ')}{format_time(s.duration)}")

    def retranslate(self) -> None:
        self.title.setText(f"{tr('片段 ')}{self.index + 1}")
        self.lbl_start.setToolTip(tr("双击定位到片段开始帧"))
        self.lbl_end.setToolTip(tr("双击定位到片段结束帧"))
        self.btn_remove.setToolTip(tr("删除"))
        if self.thumb.pixmap() is None:
            self.thumb.setText(tr("无预览"))
        self.refresh()

    def setThumbnail(self, path: str) -> None:  # noqa: N802
        pixmap = QPixmap(path)
        if pixmap.isNull():
            return
        self.thumb.setPixmap(pixmap.scaled(
            self.thumb.size(), Qt.AspectRatioMode.KeepAspectRatio,
            Qt.TransformationMode.SmoothTransformation,
        ))
        self.thumb.setText("")


class SegmentPanel(QWidget):
    """片段列表容器。"""

    removeRequested = Signal(int)
    locateStartRequested = Signal(int)
    locateEndRequested = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._segments: List[Segment] = []
        root = QVBoxLayout(self)
        root.setContentsMargins(0, 0, 0, 0)
        root.setSpacing(2)

        # 标题独立成固定高度的 widget：列表为空时标题仍固定在面板顶部，
        # 不会被 QVBoxLayout 拉伸到垂直居中（此前添加布局导致标题居中显示）。
        self.header_widget = QWidget()
        header = QHBoxLayout(self.header_widget)
        header.setContentsMargins(0, 0, 0, 0)
        self.title = QLabel(tr("已选片段"))
        self.title.setProperty("sectionTitle", True)
        self.count_label = QLabel(f"{tr('共 ')}0{tr(' 段')}")
        self.count_label.setProperty("muted", True)
        header.addWidget(self.title)
        header.addStretch(1)
        header.addWidget(self.count_label)
        root.addWidget(self.header_widget, 0)
        self.fix_header_height()

        self.list = QListWidget()
        self.list.setObjectName("transparent")
        self.list.setSpacing(4)
        self.list.setFrameShape(QFrame.Shape.NoFrame)
        self.list.setSelectionMode(QAbstractItemView.SelectionMode.NoSelection)
        root.addWidget(self.list)

        self.empty = QLabel(tr("在左侧设置入点 / 出点后点击\n“添加片段”，或在时间轴上拖拽选择"))
        self.empty.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.empty.setProperty("hint", True)
        root.addWidget(self.empty)

    def fix_header_height(self) -> None:
        """按 UI 缩放固定标题栏高度，保证标题始终贴顶且不被拉伸。"""
        self.header_widget.setSizePolicy(
            QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed
        )
        self.header_widget.setFixedHeight(ui_px(26))

    # ------------------------------------------------------------------
    def setSegments(self, segments: List[Segment]) -> None:  # noqa: N802
        self._segments = segments
        self.list.clear()
        for i, seg in enumerate(segments):
            item = QListWidgetItem(self.list)
            widget = _SegmentItem(seg, i, self.list)
            widget.removeClicked.connect(self.removeRequested.emit)
            widget.locateStartClicked.connect(self.locateStartRequested.emit)
            widget.locateEndClicked.connect(self.locateEndRequested.emit)
            item.setSizeHint(widget.sizeHint())
            self.list.addItem(item)
            self.list.setItemWidget(item, widget)
        self.count_label.setText(f"{tr('共 ')}{len(segments)}{tr(' 段')}")
        self.empty.setVisible(len(segments) == 0)
        self.list.setVisible(len(segments) > 0)

    def retranslate(self) -> None:
        self.title.setText(tr("已选片段"))
        self.count_label.setText(f"{tr('共 ')}{len(self._segments)}{tr(' 段')}")
        self.empty.setText(tr("在左侧设置入点 / 出点后点击\n“添加片段”，或在时间轴上拖拽选择"))
        for i in range(self.list.count()):
            widget = self.list.itemWidget(self.list.item(i))
            if isinstance(widget, _SegmentItem):
                widget.retranslate()

    def updateThumbnail(self, seg_id: int, path: str) -> None:  # noqa: N802
        for i in range(self.list.count()):
            widget = self.list.itemWidget(self.list.item(i))
            if isinstance(widget, _SegmentItem) and widget.segment.id == seg_id:
                widget.setThumbnail(path)
                break
