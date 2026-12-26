"""录制文件体检报告与修复进度对话框。"""

from __future__ import annotations

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QCheckBox, QDialog, QDialogButtonBox, QGroupBox, QLabel, QProgressBar,
    QScrollArea, QVBoxLayout, QWidget,
)

from ..core.i18n import tr
from ..core.repair import DetectResult, Issue
from ..core.ui_scale import ui_px
from .msgbox import CenterOnShow


class RepairReportDialog(CenterOnShow, QDialog):
    """体检报告：列出发现的问题，可勾选可修复项，询问是否修复。

    - accept() 表示用户确认修复（checked_issues 为要修复的问题）；
    - reject() 表示直接打开原文件。
    """

    def __init__(self, result: DetectResult, parent: QWidget | None = None):
        super().__init__(parent)
        self.result = result
        self.setWindowTitle(tr("录制文件体检"))
        self.setModal(True)
        self.setWindowFlags(
            self.windowFlags() & ~Qt.WindowType.WindowContextHelpButtonHint
        )
        # 固定宽度：长文件名/长问题描述只换行，不把弹窗撑宽
        self.setFixedWidth(ui_px(560))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 16)
        layout.setSpacing(12)

        title = QLabel(tr("检测到以下可能影响编辑的问题："), self)
        title.setWordWrap(True)
        layout.addWidget(title)

        scroll = QScrollArea(self)
        scroll.setWidgetResizable(True)
        scroll.setFrameShape(QScrollArea.Shape.NoFrame)
        holder = QWidget(scroll)
        holder_layout = QVBoxLayout(holder)
        holder_layout.setContentsMargins(0, 0, 0, 0)
        holder_layout.setSpacing(8)
        self._checks: list[QCheckBox] = []

        fixable = result.fixable_issues
        others = [i for i in result.issues if not i.fixable]

        if fixable:
            group = QGroupBox(tr("可无损修复（重写时间戳，不改变画面与声音）"), holder)
            gl = QVBoxLayout(group)
            gl.setContentsMargins(12, 8, 12, 8)
            gl.setSpacing(6)
            for issue in fixable:
                cb = QCheckBox(issue.title, group)
                cb.setChecked(True)
                detail = QLabel(issue.detail, group)
                detail.setWordWrap(True)
                detail.setStyleSheet("color: #888888;")
                gl.addWidget(cb)
                gl.addWidget(detail)
                self._checks.append(cb)
            holder_layout.addWidget(group)

        if others:
            group = QGroupBox(tr("无法无损修复（内容已丢失，仅供参考）"), holder)
            gl = QVBoxLayout(group)
            gl.setContentsMargins(12, 8, 12, 8)
            gl.setSpacing(6)
            for issue in others:
                label = QLabel(f"• {issue.title}：{issue.detail}", group)
                label.setWordWrap(True)
                gl.addWidget(label)
            holder_layout.addWidget(group)

        holder_layout.addStretch(1)
        scroll.setWidget(holder)
        layout.addWidget(scroll)

        buttons = QDialogButtonBox(self)
        buttons.setCenterButtons(True)
        self.btn_repair = buttons.addButton(
            tr("修复并打开"), QDialogButtonBox.ButtonRole.AcceptRole)
        self.btn_skip = buttons.addButton(
            tr("直接打开原文件"), QDialogButtonBox.ButtonRole.RejectRole)
        if not fixable:
            self.btn_repair.setVisible(False)
        buttons.accepted.connect(self.accept)
        buttons.rejected.connect(self.reject)
        layout.addWidget(buttons)

    @property
    def checked_issues(self) -> list[Issue]:
        selected = {cb.text() for cb in self._checks if cb.isChecked()}
        return [i for i in self.result.fixable_issues if i.title in selected]


class RepairProgressDialog(CenterOnShow, QDialog):
    """修复进度：模态显示进度，可点「停止」取消。"""
    stopped = Signal()

    def __init__(self, file_name: str, mode: str = "repair", parent: QWidget | None = None):
        super().__init__(parent)
        detecting = mode == "detect"
        self.setWindowTitle(tr("正在检测录制文件") if detecting else tr("正在修复录制文件"))
        self.setModal(True)
        self.setWindowFlags(
            self.windowFlags() & ~Qt.WindowType.WindowContextHelpButtonHint
        )
        self.setFixedWidth(ui_px(460))

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 16)
        layout.setSpacing(14)
        self.label = QLabel(
            tr("正在检查时间戳与音轨完整性…") if detecting
            else tr("正在重写时间戳，画面与声音不会被重新编码…"), self)
        self.label.setWordWrap(True)
        layout.addWidget(self.label)

        self.file_label = QLabel(file_name, self)
        self.file_label.setWordWrap(True)
        layout.addWidget(self.file_label)

        self.bar = QProgressBar(self)
        self.bar.setRange(0, 100)
        self.bar.setValue(0)
        layout.addWidget(self.bar)

        buttons = QDialogButtonBox(self)
        buttons.setCenterButtons(True)
        stop = buttons.addButton(tr("停止"), QDialogButtonBox.ButtonRole.RejectRole)
        stop.clicked.connect(self._on_stop)
        buttons.rejected.connect(self._on_stop)
        layout.addWidget(buttons)

    def _on_stop(self) -> None:
        self.stopped.emit()
        self.reject()

    def set_progress(self, value: int) -> None:
        self.bar.setValue(max(0, min(100, int(value))))
