"""片段、外部轨道与章节编辑（MainWindow 混入模块，v1.1.6 拆分）。"""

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


class EditorMixin:
    def set_in_point(self) -> None:
        if not self.sources:
            return
        self.in_point = self.current_time
        if self.in_point >= self.out_point:
            self.out_point = min(self.sources[0].duration, self.in_point + 0.1)
        self.edit_in.setSeconds(self.in_point)
        self.edit_out.setSeconds(self.out_point)
        self.timeline.setInOut(self.in_point, self.out_point)


    def set_out_point(self) -> None:
        if not self.sources:
            return
        self.out_point = self.current_time
        if self.out_point <= self.in_point:
            self.in_point = max(0.0, self.out_point - 0.1)
        self.edit_in.setSeconds(self.in_point)
        self.edit_out.setSeconds(self.out_point)
        self.timeline.setInOut(self.in_point, self.out_point)


    def _on_in_changed(self, value: float) -> None:
        self.in_point = min(value, max(0.0, self.out_point - 0.01))
        self.edit_in.setSeconds(self.in_point)
        self.timeline.setInOut(self.in_point, self.out_point)


    def _on_out_changed(self, value: float) -> None:
        duration = self.sources[0].duration if self.sources else 0.0
        self.out_point = max(value, min(duration, self.in_point + 0.01))
        self.edit_out.setSeconds(self.out_point)
        self.timeline.setInOut(self.in_point, self.out_point)


    def add_segment(self, start: float, end: float) -> None:
        if not self.sources:
            show_info(self, tr("提示"), tr("请先打开视频文件"))
            return
        duration = self.sources[0].duration
        start = max(0.0, min(float(start), duration))
        end = max(0.0, min(float(end), duration))
        if end - start < 0.05:
            show_info(self, tr("提示"), tr("片段时长太短，请重新选择"))
            return
        if not self.app_settings.allow_segment_overlap():
            for existing in self.segments:
                # 完全重复或时间段交叠都视为冲突；首尾刚好相接不算重叠
                if start < existing.end - 1e-6 and existing.start < end - 1e-6:
                    show_info(
                        self, tr("提示"),
                        f"{tr('该时间段与已有片段重叠，请勿重复添加')}\n"
                        f"{format_time(existing.start)} → {format_time(existing.end)}",
                    )
                    return
        seg = Segment(start=start, end=end, id=self._next_segment_id)
        self._next_segment_id += 1
        self.segments.append(seg)
        # 按片段开始时间排序：允许先选后面的片段再补选前面的，
        # 列表与导出顺序都按时间轴先后，而不是添加顺序。
        self.segments.sort(key=lambda s: s.start)
        self._update_segment_ui()
        self._thumb_loader.add(seg.id, self.sources[0].path, seg.start)


    def remove_segment(self, seg_id: int) -> None:
        self.segments = [s for s in self.segments if s.id != seg_id]
        self._update_segment_ui()


    def clear_segments(self) -> None:
        if not self.segments:
            return
        if ask_yes_no(self, tr("确定清空所有片段吗？")):
            self.segments = []
            self._update_segment_ui()


    def _locate_segment(self, seg_id: int, which: str = "start") -> None:
        seg = next((s for s in self.segments if s.id == seg_id), None)
        if not seg:
            return
        # 结束时间定位到结束帧：往前退一帧，保证落点仍在片段内的最后一帧
        t = seg.end - self._frame_interval() if which == "end" else seg.start
        self.seek(max(0.0, t))


    def _on_thumb_ready(self, seg_id: int, path: str, video_path: str = "") -> None:
        # 切换视频后旧视频的异步缩略图可能才回填，按来源路径过滤避免串图
        if video_path and (not self.sources or self.sources[0].path != video_path):
            return
        seg = next((s for s in self.segments if s.id == seg_id), None)
        if seg:
            seg.thumbnail = path
        self.segment_panel.updateThumbnail(seg_id, path)


    def _update_segment_ui(self) -> None:
        self.segment_panel.setSegments(self.segments)
        self.timeline.setSegments(self.segments)

    # ------------------------------------------------------------------
    # 轨道与章节
    # ------------------------------------------------------------------

    def _update_track_ui(self) -> None:
        self.track_panel.setData(self.sources, self.chapters)


    def add_external(self, kind: str) -> None:
        if not self.sources:
            show_info(self, tr("提示"), tr("请先打开主视频"))
            return
        all_files = tr("所有文件 (*.*)")
        if kind == "audio":
            filt = f"{tr('音频文件 (*.mp3 *.aac *.m4a *.flac *.wav *.ogg *.opus *.wma)')};;{all_files}"
        else:
            filt = f"{tr('字幕文件 (*.srt *.ass *.ssa *.vtt)')};;{all_files}"
        path, _ = QFileDialog.getOpenFileName(
            self, tr("添加外部音轨") if kind == "audio" else tr("添加外部字幕"), "", filt
        )
        if path:
            self.add_external_path(kind, path)


    def add_external_path(self, kind: str, path: str) -> None:
        if not self.sources:
            show_info(self, tr("提示"), tr("请先打开主视频"))
            return
        path = native_path(path)
        wanted = "audio" if kind == "audio" else "subtitle"
        try:
            source = probe_media(path, len(self.sources))
        except Exception as exc:
            show_warning(self, tr("添加失败"), str(exc))
            return
        source.streams = [s for s in source.streams if s.codec_type == wanted]
        if not source.streams:
            show_warning(self, tr("添加失败"), tr("文件中未找到可用轨道"))
            return
        for stream in source.streams:
            stream.external = True
        self.sources.append(source)
        self._update_track_ui()


    def remove_track(self, input_index: int, stream_index: int) -> None:
        if input_index == 0:
            show_info(
                self, tr("提示"),
                tr("主视频文件自带的轨道不可移除，只能取消勾选（导出时不包含该轨道）。"),
            )
            return
        src = next((s for s in self.sources if s.input_index == input_index), None)
        if not src:
            return
        src.streams = [s for s in src.streams if s.index != stream_index]
        if not src.streams:
            self.sources.remove(src)
            for i, source in enumerate(self.sources):
                source.input_index = i
                for stream in source.streams:
                    stream.input_index = i
        self._update_track_ui()


    def _renumber_chapters(self) -> None:
        """按时间点顺序重新编号章节标题（增删后都调用）。"""
        self.chapters.sort(key=lambda c: c.time)
        for i, chapter in enumerate(self.chapters, start=1):
            chapter.title = tr("章节 {n}").format(n=i)


    def add_chapter(self) -> None:
        if not self.sources:
            show_info(self, tr("提示"), tr("请先打开视频文件"))
            return
        t = self.current_time
        # 同一时间点（毫秒级精度）只允许一个章节
        if any(abs(ch.time - t) < 0.001 for ch in self.chapters):
            show_info(self, tr("提示"), tr("该时间点已有章节，请勿重复添加"))
            return
        self.chapters.append(Chapter(t, ""))
        self._renumber_chapters()
        self._update_track_ui()


    def remove_chapter(self, row: int) -> None:
        if 0 <= row < len(self.chapters):
            self.chapters.pop(row)
            self._renumber_chapters()
            self._update_track_ui()

    # ------------------------------------------------------------------
    # 设置与导出
    # ------------------------------------------------------------------
