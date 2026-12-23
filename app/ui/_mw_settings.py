"""设置、外观缩放、清理与帮助入口（MainWindow 混入模块，v1.1.6 拆分）。"""

from __future__ import annotations

import bisect
import os
import tempfile
import time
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

from ..core.exporter import ExportWorker, predicted_output_paths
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


class SettingsMixin:
    def open_settings(self) -> None:
        old_mode = self.app_settings.ui_scale_mode()
        old_percent = self.app_settings.ui_scale_percent()
        dialog = SettingsDialog(
            self.app_settings.output_dir(), self.app_settings.language(),
            self.app_settings.theme(), self.app_settings.allow_segment_overlap(),
            old_mode, old_percent, self.app_settings.log_retention_days(), self,
        )
        if dialog.exec() == QDialog.DialogCode.Accepted:
            (output_dir, language, theme, allow_overlap,
             scale_mode, scale_percent, log_days) = dialog.values()
            if not output_dir:
                output_dir = default_output_dir()
            try:
                os.makedirs(output_dir, exist_ok=True)
            except OSError as exc:
                show_warning(self, tr("提示"), str(exc))
                return
            self.app_settings.set_output_dir(output_dir)
            self.app_settings.set_language(language)
            self.app_settings.set_theme(theme)
            self.app_settings.set_allow_segment_overlap(allow_overlap)
            self.app_settings.set_ui_scale_mode(scale_mode)
            self.app_settings.set_ui_scale_percent(scale_percent)
            self.app_settings.set_log_retention_days(log_days)
            removed = cleanup_old_logs(log_days)
            log_info(f"设置保存后清理过期日志 {removed} 个（有效期 {log_days} 天）")
            set_language(language)
            self._apply_appearance(theme, scale_mode, scale_percent,
                                   old_mode, old_percent)
            self.export_panel.setOutputDir(output_dir)
            self.retranslate()
            self.timeline.canvas.update()


    def _apply_appearance(self, theme: str, scale_mode: str, scale_percent: int,
                          old_mode: str, old_percent: int) -> None:
        """缩放/主题变化后：重算 Metrics、重设字体与样式、等比调整已有控件与窗口。"""
        from ..core.ui_scale import ensure_metrics, rescale_widget_tree

        m = ensure_metrics()
        old_scale = (old_percent / 100.0) if old_mode == "manual" else m.scale
        new_scale = m.recompute()
        apply_theme(QApplication.instance(), theme, m)
        m.apply_font(QApplication.instance())
        rescale_widget_tree(self, new_scale / max(old_scale, 0.01))
        self._refresh_playback_icons()
        self._refresh_filmstrip_button()
        self._refresh_timeline_buttons()
        self.segment_panel.fix_header_height()
        self._apply_pane_widths()
        if not self.isMaximized():
            ratio = new_scale / max(old_scale, 0.01)
            self.resize(
                max(self.minimumWidth(), min(self.width() * ratio,
                                             QGuiApplication.primaryScreen().availableGeometry().width())),
                max(self.minimumHeight(), min(self.height() * ratio,
                                              QGuiApplication.primaryScreen().availableGeometry().height())),
            )


    def open_cache_cleanup(self) -> None:
        """设置 → 缓存清理：手动查看并清理 cxvc* / cx-video-cutter-* 残留缓存。"""
        from .cleanup_dialog import CleanupDialog
        CleanupDialog("cache", self).exec()


    def open_log_cleanup(self) -> None:
        """设置 → 日志清理：手动查看并清理 log 目录下的日志。"""
        from .cleanup_dialog import CleanupDialog
        CleanupDialog("log", self).exec()


    def _check_update(self) -> None:
        """帮助 → 更新：打开更新弹窗，检查并下载新版。"""
        from .update_dialog import UpdateDialog
        dlg = UpdateDialog(self)
        dlg.exec()


    def _about(self) -> None:
        about_text = tr("关于文本")
        if about_text.startswith("CXVideoCutter"):
            about_text = about_text.replace(
                "CXVideoCutter", f"CXVideoCutter {APP_VERSION_TAG}", 1
            )
        else:
            about_text = f"CXVideoCutter {APP_VERSION_TAG}\n\n" + about_text
        show_about(self, tr("关于"), about_text + probe_version())
