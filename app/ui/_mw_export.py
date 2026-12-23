"""导出触发、覆盖预检与回调（MainWindow 混入模块，v1.1.6 拆分）。"""

from __future__ import annotations

import bisect
import os
import tempfile
import time
from datetime import datetime
from fractions import Fraction
from typing import List

from PySide6.QtCore import QEvent, QRect, QSize, Qt, QTimer, QUrl
from PySide6.QtGui import QAction, QDragEnterEvent, QDropEvent, QGuiApplication, QKeySequence, QPixmap
from PySide6.QtMultimedia import QAudioOutput, QMediaPlayer
from PySide6.QtMultimediaWidgets import QVideoWidget
from PySide6.QtWidgets import (
    QApplication, QDialog, QFileDialog, QFrame, QHBoxLayout, QLabel,
    QMainWindow, QPushButton, QSizePolicy, QSplitter,
    QStackedWidget, QToolBar, QVBoxLayout, QWidget,
)

from ..core.exporter import ExportWorker, inputs_overlap_outputs, predicted_output_paths
from ..core.ffmpeg import format_time, probe_media, probe_version
from ..core.i18n import set_language, tr
from ..core.logger import cleanup_old_logs, log_error, log_info
from ..core.models import Chapter, MediaSource, Segment
from ..core.paths import native_path
from ..core.repair import cached_detect_result, suggested_output
from ..core.settings import AppSettings, default_output_dir
from ..core.taskbar_progress import TaskbarProgress
from ..core.theme import apply_theme, palette
from ..core.ui_scale import ui_px
from ..version import APP_VERSION_TAG
from .app_icon import app_icon
from .export_dialog import ExportDialog
from .export_panel import ExportPanel
from .filmstrip import FilmstripLoader, FilmstripWidget
from .gesture_slider import GestureSlider
from .helpers import FrameView, KeyframeLoader, PreviewFrameLoader, ThumbnailLoader, TimeEdit
from .icons import icon
from .msgbox import ask_yes_no, show_about, show_info, show_warning
from .repair_dialog import RepairProgressDialog, RepairReportDialog
from .scan_dialog import ScanProgressDialog
from .segment_panel import SegmentPanel
from .settings_dialog import SettingsDialog
from .timeline import Timeline
from .track_panel import TrackPanel


class ExportMixin:
    def open_export_dialog(self) -> None:
        # 在打开导出页之前就拦截，避免用户到了导出页才看到“没有片段”
        if not self.sources:
            show_info(self, tr("提示"), tr("请先打开视频文件"))
            return
        if not self.segments:
            show_info(self, tr("提示"), tr("请至少添加一个片段后再导出"))
            return
        self.export_panel._update_settings()
        self.export_dialog.show()
        self.export_dialog.raise_()
        self.export_dialog.activateWindow()


    def start_export(self) -> None:
        if not self.sources:
            show_info(self, tr("提示"), tr("请先打开视频文件"))
            return
        if not self.segments:
            show_info(self, tr("提示"), tr("请至少添加一个片段"))
            return

        self.export_panel._update_settings()
        settings = self.export_panel.settings
        if not settings.output_file:
            # 没有指定输出文件时回到目录选择，并为该文件生成默认路径
            directory = QFileDialog.getExistingDirectory(
                self, tr("选择输出目录"), settings.output_dir or default_output_dir()
            )
            if not directory:
                return
            self.export_panel.setOutputDir(directory)
            settings = self.export_panel.settings
        output_dir = os.path.dirname(settings.output_file) or settings.output_dir
        try:
            os.makedirs(output_dir, exist_ok=True)
        except OSError as exc:
            show_warning(self, tr("提示"), str(exc))
            return

        # 固定本次导出的时间戳，覆盖预检与真正写入使用同一组路径，
        # 避免预检在 :59、worker 在下一秒启动导致跨秒路径漂移（TOCTOU）。
        stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
        planned = predicted_output_paths(
            settings, self.sources[0], self.segments, stamp=stamp)
        if inputs_overlap_outputs(planned, self.sources):
            show_warning(self, tr("提示"), tr("输出与输入相同"))
            return
        existing = [p for p in planned if os.path.isfile(p)]
        if existing and not ask_yes_no(
            self,
            tr("输出文件已存在询问").format(names="\n".join(existing)),
            tr("输出文件已存在"),
            default_yes=False,
        ):
            return

        self.export_panel.setBusy(True)
        self.export_panel.setProgress(0, tr("准备导出…"))
        self.export_dialog.setBusy(True)
        self._taskbar.set_hwnd(int(self.winId()))
        self._taskbar.set_state(self._taskbar.TBPF_NORMAL)
        self._taskbar.set_value(0)
        self._worker = ExportWorker(
            settings, list(self.sources), list(self.segments), list(self.chapters),
            list(self.keyframes) if self._keyframes_ready else [], self,
            stamp=stamp,
        )
        self._worker.progress.connect(self._on_export_progress)
        self._worker.succeeded.connect(self._on_export_done)
        self._worker.failed.connect(self._on_export_failed)
        self._worker.cancelled.connect(self._on_export_cancelled)
        self._worker.start()


    def _on_export_progress(self, value: int, message: str) -> None:
        self.export_panel.setProgress(value, message)
        self._taskbar.set_value(value)


    def _on_export_done(self, outputs: List[str]) -> None:
        self._taskbar.set_value(100)
        self.export_panel.reset()
        self.export_dialog.setBusy(False)
        self._taskbar.reset()
        show_info(self, tr("完成"), tr("导出完成：") + "\n".join(outputs))


    def _on_export_failed(self, message: str) -> None:
        self._taskbar.set_state(self._taskbar.TBPF_ERROR)
        self.export_panel.reset()
        self.export_dialog.setBusy(False)
        self._taskbar.reset()
        show_warning(self, tr("导出失败"), message)


    def _on_export_cancelled(self, success: bool, reason: str) -> None:
        self.export_panel.reset()
        self.export_dialog.setBusy(False)
        self._taskbar.reset()
        if success:
            show_info(self, tr("取消成功"), tr("取消成功"))
        else:
            show_warning(self, tr("取消失败"), tr("取消失败") + "：" + reason)


    def cancel_export(self) -> None:
        if self._worker and self._worker.isRunning():
            self._worker.cancel()
            self.export_panel.setProgress(0, tr("正在取消…"))

    # ------------------------------------------------------------------
    # 语言切换
    # ------------------------------------------------------------------
