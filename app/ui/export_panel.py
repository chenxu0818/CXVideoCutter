"""导出设置面板：导出方式、分辨率、格式、输出目录与进度。"""

from __future__ import annotations

import os
from datetime import datetime

from PySide6.QtCore import Qt, Signal
from PySide6.QtWidgets import (
    QButtonGroup, QComboBox, QFileDialog, QFormLayout, QHBoxLayout,
    QLabel, QLineEdit, QProgressBar, QPushButton, QRadioButton,
    QVBoxLayout, QWidget,
)

from ..core.ui_scale import ui_px
from ..core.i18n import tr
from ..core.models import ExportSettings
from ..core.paths import native_path

RES_LABELS = [
    "原分辨率（无损，不重编码）",
    "720p（H264 重编码）",
    "1080p（H264 重编码）",
    "4K（H264 重编码）",
]
FORMAT_LABELS = ["原视频格式", "MKV", "MP4"]


class ExportPanel(QWidget):
    exportRequested = Signal()
    cancelRequested = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.settings = ExportSettings()
        self._source_path = ""
        self._default_dir = ""
        self._user_edited_file = False
        root = QVBoxLayout(self)
        root.setContentsMargins(10, 8, 10, 8)
        root.setSpacing(6)

        self.title = QLabel(tr("导出设置"))
        self.title.setProperty("sectionTitle", True)
        root.addWidget(self.title)

        self.form = QFormLayout()
        self.form.setLabelAlignment(Qt.AlignmentFlag.AlignRight)

        self.mode_widget = QWidget()
        mode_layout = QHBoxLayout(self.mode_widget)
        mode_layout.setContentsMargins(0, 0, 0, 0)
        self.rb_separate = QRadioButton(tr("多段分别导出"))
        self.rb_merge = QRadioButton(tr("合并导出"))
        self.rb_merge.setChecked(True)
        group = QButtonGroup(self)
        group.addButton(self.rb_separate)
        group.addButton(self.rb_merge)
        mode_layout.addWidget(self.rb_separate)
        mode_layout.addWidget(self.rb_merge)
        self.form.addRow(tr("导出方式"), self.mode_widget)

        self.combo_res = QComboBox()
        self.combo_res.addItems([tr(t) for t in RES_LABELS])
        self.combo_res.currentIndexChanged.connect(self._update_settings)
        self.form.addRow(tr("分辨率"), self.combo_res)

        self.combo_format = QComboBox()
        self.combo_format.addItems([tr(t) for t in FORMAT_LABELS])
        self.combo_format.currentIndexChanged.connect(self._update_settings)
        self.form.addRow(tr("导出格式"), self.combo_format)

        self.file_widget = QWidget()
        file_layout = QHBoxLayout(self.file_widget)
        file_layout.setContentsMargins(0, 0, 0, 0)
        self.edit_file = QLineEdit()
        self.edit_file.setPlaceholderText(tr("选择输出文件"))
        self.edit_file.textEdited.connect(lambda _: setattr(self, "_user_edited_file", True))
        self.edit_file.editingFinished.connect(self._normalize_file_text)
        # 按钮文案不带省略号，宽度保持不变
        self.btn_browse = QPushButton(tr("浏览"))
        self.btn_browse.setFixedWidth(ui_px(64))
        file_layout.addWidget(self.edit_file, 1)
        file_layout.addWidget(self.btn_browse)
        self.btn_browse.clicked.connect(self._browse)
        self.combo_format.currentIndexChanged.connect(self._on_format_changed)
        self.form.addRow(tr("输出文件"), self.file_widget)
        root.addLayout(self.form)

        self.info = QLabel()
        self.info.setProperty("muted", True)
        self.info.setWordWrap(True)
        root.addWidget(self.info)

        action = QHBoxLayout()
        self.btn_export = QPushButton(tr("开始导出"))
        self.btn_export.setObjectName("primaryButton")
        self.btn_cancel = QPushButton(tr("取消"))
        self.btn_cancel.setEnabled(False)
        self.btn_export.clicked.connect(self.exportRequested.emit)
        self.btn_cancel.clicked.connect(self.cancelRequested.emit)
        action.addWidget(self.btn_export, 1)
        action.addWidget(self.btn_cancel)
        root.addLayout(action)

        self.progress = QProgressBar()
        self.progress.setRange(0, 100)
        self.progress.setValue(0)
        root.addWidget(self.progress)

        self.status = QLabel(tr("就绪"))
        self.status.setProperty("muted", True)
        root.addWidget(self.status)
        self._update_settings()

    def _on_format_changed(self, *_args) -> None:
        """切换封装格式时同步文件名后缀，保证所见即所得。"""
        current = self.edit_file.text().strip()
        if not current:
            self._update_settings()
            return
        base, _old_ext = os.path.splitext(current)
        if base:
            self.edit_file.setText(f"{base}.{self._target_ext()}")
        self._update_settings()

    # ------------------------------------------------------------------
    def _normalize_file_text(self) -> None:
        """用户手输 Windows 风格路径时，失焦后转换为当前系统路径。"""
        current = self.edit_file.text()
        normalized = native_path(current)
        if normalized != current:
            self.edit_file.setText(normalized)
        self._update_settings()

    def _browse(self) -> None:
        """选择/重命名输出文件；用户可直接在输入框里改文件名。"""
        current = self.edit_file.text().strip()
        path, _ = QFileDialog.getSaveFileName(
            self, tr("选择输出文件"), current,
            f"{tr('视频文件 (*.mp4 *.mkv *.mov *.avi *.ts *.flv *.webm *.m4v)')};;"
            f"{tr('所有文件 (*.*)')}",
        )
        if path:
            self.edit_file.setText(native_path(path))
            self._update_settings()

    def _update_settings(self, *args) -> None:
        self.settings.mode = "merge" if self.rb_merge.isChecked() else "separate"
        self.settings.resolution = ["original", "720p", "1080p", "4k"][self.combo_res.currentIndex()]
        self.settings.container = ["original", "mkv", "mp4"][self.combo_format.currentIndex()]
        self.settings.output_file = native_path(self.edit_file.text().strip())
        if self.settings.output_file:
            self.settings.output_dir = native_path(
                os.path.dirname(self.settings.output_file)
            )
        self.info.setText(tr("原分辨率将直接复制视频流，剪辑速度最快且画质无损。")
                          if self.settings.resolution == "original" else
                          tr("非原分辨率：视频流将使用 H.264 重新编码，音频保持复制。"))

    def setBusy(self, busy: bool) -> None:  # noqa: N802
        self.btn_export.setEnabled(not busy)
        self.btn_cancel.setEnabled(busy)
        # 导出期间锁定所有设置项，避免参数在任务进行中被改动导致结果不一致
        for widget in (
            self.rb_separate, self.rb_merge, self.combo_res,
            self.combo_format, self.edit_file, self.btn_browse,
        ):
            widget.setEnabled(not busy)

    def setProgress(self, value: int, message: str) -> None:  # noqa: N802
        self.progress.setValue(value)
        self.status.setText(message)

    def reset(self) -> None:
        self.setBusy(False)
        self.progress.setValue(0)
        self.status.setText(tr("就绪"))

    def setOutputDir(self, path: str) -> None:  # noqa: N802
        """更新默认保存目录；文件名保持不变，没有文件名时生成一个。"""
        path = native_path(path)
        self._default_dir = path
        self.settings.output_dir = path
        self._refresh_default_file()
        self._update_settings()

    def setSourcePath(self, video_path: str) -> None:  # noqa: N802
        """打开主视频后按其文件名生成默认输出文件。"""
        self._source_path = native_path(video_path)
        self._refresh_default_file()
        self._update_settings()

    def _target_ext(self) -> str:
        container = ["original", "mkv", "mp4"][self.combo_format.currentIndex()]
        if container == "mkv":
            return "mkv"
        if container == "mp4":
            return "mp4"
        if self._source_path:
            ext = os.path.splitext(self._source_path)[1].lstrip(".").lower()
            if ext in ("mp4", "mkv", "mov", "avi", "ts", "flv", "webm", "m4v"):
                return ext
        return "mp4"

    def _refresh_default_file(self) -> None:
        """生成默认输出文件全路径；用户已经手改文件名时保留其输入。"""
        if self.edit_file.text().strip() and self._user_edited_file:
            return
        directory = native_path(getattr(self, "_default_dir", "") or self.settings.output_dir)
        if not directory:
            return
        if self._source_path:
            stem = os.path.splitext(os.path.basename(self._source_path))[0]
        else:
            stem = "video"
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        self.edit_file.setText(
            os.path.join(directory, f"{stem}_{stamp}.{self._target_ext()}")
        )

    def retranslate(self) -> None:
        self.title.setText(tr("导出设置"))
        labels = [
            (self.mode_widget, tr("导出方式")),
            (self.combo_res, tr("分辨率")),
            (self.combo_format, tr("导出格式")),
            (self.file_widget, tr("输出文件")),
        ]
        for widget, text in labels:
            label = self.form.labelForField(widget)
            if label is not None:
                label.setText(text)
        self.rb_separate.setText(tr("多段分别导出"))
        self.rb_merge.setText(tr("合并导出"))
        for i, item in enumerate(RES_LABELS):
            self.combo_res.setItemText(i, tr(item))
        for i, item in enumerate(FORMAT_LABELS):
            self.combo_format.setItemText(i, tr(item))
        self.edit_file.setPlaceholderText(tr("选择输出文件"))
        self.btn_browse.setText(tr("浏览"))
        self.btn_export.setText(tr("开始导出"))
        self.btn_cancel.setText(tr("取消"))
        self._update_settings()
        if self.status.text() == tr("就绪"):
            self.status.setText(tr("就绪"))
