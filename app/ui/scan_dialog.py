"""关键帧扫描进度弹窗：模态显示扫描进度，可停止并取消打开视频。"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QLabel, QProgressBar, QVBoxLayout, QWidget,
)

from ..core.i18n import tr
from ..core.ui_scale import ui_px
from .msgbox import CenterOnShow


class ScanProgressDialog(CenterOnShow, QDialog):
    """扫描关键帧时的模态进度对话框。

    - 显示当前进度百分比与文件名；
    - 底部居中「停止」按钮，点击后发出 stopped 信号并 reject()，由调用方
      取消扫描并放弃打开。
    """

    stopped = Signal()

    def __init__(self, file_name: str, parent: QWidget | None = None):
        super().__init__(parent)
        self.setWindowTitle(tr("正在扫描关键帧"))
        self.setModal(True)
        self.setWindowFlags(
            self.windowFlags() & ~Qt.WindowType.WindowContextHelpButtonHint
        )
        # 固定宽度：长文件名只换行，不把弹窗撑宽
        self.setFixedWidth(ui_px(460))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 16)
        layout.setSpacing(14)

        self.label = QLabel(tr("正在扫描关键帧…"), self)
        self.label.setWordWrap(True)
        layout.addWidget(self.label)

        self.file_label = QLabel(file_name, self)
        self.file_label.setWordWrap(True)
        self.file_label.setAlignment(Qt.AlignmentFlag.AlignLeft)
        layout.addWidget(self.file_label)

        self.bar = QProgressBar(self)
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        layout.addWidget(self.bar)

        button_box = QDialogButtonBox(self)
        button_box.setCenterButtons(True)
        self.stop_button = button_box.addButton(
            tr("停止"), QDialogButtonBox.ButtonRole.RejectRole
        )
        self.stop_button.clicked.connect(self._on_stop)
        layout.addWidget(button_box)

    def _on_stop(self) -> None:
        self.stopped.emit()
        self.reject()

    def set_progress(self, value: int) -> None:
        self.bar.setValue(max(0, min(100, int(value))))

    def set_stage(self, text: str) -> None:
        self.label.setText(text)
