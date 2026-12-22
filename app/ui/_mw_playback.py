"""静帧预览、帧预览条与播放控制（MainWindow 混入模块，v1.1.6 拆分）。"""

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


class PlaybackMixin:
    def _show_frame_view(self) -> None:
        """切到静帧预览页（暂停、逐帧、打开视频后）。"""
        if self.preview_stack.currentIndex() != 0:
            self.preview_stack.setCurrentIndex(0)


    def _show_video_view(self) -> None:
        """切到实时播放页。"""
        if self.preview_stack.currentIndex() != 1:
            self.preview_stack.setCurrentIndex(1)


    def _request_preview_frame(self, t: float | None = None) -> None:
        """请求抽取当前时间点的静帧；t 为 None 时使用 current_time。"""
        if not self.sources:
            return
        if t is None:
            t = self.current_time
        t = max(0.0, float(t))
        self._preview_time = t
        self._show_frame_view()
        self._preview_loader.request(self.sources[0].path, t, self._preview_path)


    def _on_preview_frame(self, rid: int, path: str) -> None:
        if rid < self._preview_applied_id:
            return  # 丢弃过期结果，避免主画面被旧帧覆盖
        self._preview_applied_id = rid
        if self.frame_view.setPixmapPath(path):
            self._show_frame_view()


    def _on_video_frame(self, frame) -> None:
        """首个有效视频帧到达后再切换，避免播放初期黑屏。"""
        if frame is None or not getattr(frame, "isValid", lambda: True)():
            return
        if not self._video_page_ready:
            self._video_page_ready = True
            self._show_video_view()


    def _fallback_video_view(self) -> None:
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self._show_video_view()

    # ------------------------------------------------------------------
    # 帧预览条
    # ------------------------------------------------------------------

    def _request_filmstrip(self, t: float | None = None) -> None:
        """合并短时间内的多次请求；只在暂停/定位时调用，避免播放中频繁抽帧。"""
        if not self.sources:
            return
        self._pending_filmstrip_t = float(t if t is not None else self.current_time)
        self._filmstrip_timer.start(25)


    def _flush_filmstrip_request(self) -> None:
        if not self.sources:
            return
        kfs = list(self.keyframes) if self._keyframes_ready else None
        self._filmstrip_loader.request(
            self.sources[0].path, self._pending_filmstrip_t, self._frame_interval(),
            self.sources[0].duration, self.filmstrip.count, kfs,
        )
        # 记录本次刷新对应的中心关键帧，播放时据此判断是否需要跟随刷新
        if kfs:
            self._filmstrip_play_center = self._nearest_keyframe_time(
                kfs, self._pending_filmstrip_t
            )
        self._last_filmstrip_refresh = time.monotonic()

    @staticmethod

    def _nearest_keyframe_time(keyframes: List[float], t: float) -> float:
        idx = bisect.bisect_left(keyframes, t)
        candidates = [keyframes[i] for i in (idx - 1, idx) if 0 <= i < len(keyframes)]
        return min(candidates, key=lambda v: abs(v - t)) if candidates else -1.0


    def _on_filmstrip_clicked(self, t: float) -> None:
        """点击帧预览：暂停并跳转到该帧，同时把它作为中心帧重新生成预览条。"""
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        # seek() 会先用帧条缩略图即时占位，随后自动请求全分辨率帧覆盖；
        # 这里不能再把 240px 缩略图贴到主画面，否则画面会一直模糊。
        self.seek(t, force_filmstrip=True)


    def _on_filmstrip_frames(self, rid: int, frames: list) -> None:
        if rid < self._filmstrip_applied_id or len(frames) != self.filmstrip.count:
            return
        self._filmstrip_applied_id = rid
        self.filmstrip.set_frames(frames)

    # ------------------------------------------------------------------
    # 界面搭建
    # ------------------------------------------------------------------

    def toggle_play(self) -> None:
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        else:
            self.player.play()


    def stop(self) -> None:
        self.player.stop()
        self.seek(0)


    def seek(self, t: float, force_filmstrip: bool = False) -> None:
        if not self.sources:
            return
        self.current_time = max(0.0, min(float(t), self.sources[0].duration))
        if self.player.source() != QUrl():
            self.player.setPosition(int(self.current_time * 1000))
        self._updating_slider = True
        self.position_slider.setValue(int(self.current_time * 1000))
        self._updating_slider = False
        self.timeline.setPlayhead(self.current_time)
        self._update_time_label()
        # 暂停/停止时刷新静帧；播放时由 QVideoWidget 显示实时画面
        if self.player.playbackState() != QMediaPlayer.PlaybackState.PlayingState or force_filmstrip:
            # 关键帧预览条里若已有该时间附近的缓存图片，立即用它更新主画面，
            # 避免等 ffmpeg 重新抽帧造成定位/快进快退时画面停顿。
            cached = self.filmstrip.pixmap_for_time(self.current_time)
            if cached.isNull():
                # 查帧预览条的内存/磁盘缓存（回到已看过的时间点立即出图）
                cp = self._filmstrip_loader.cached_path(
                    self.sources[0].path, self.current_time)
                if cp:
                    cached = QPixmap(cp)
            if cached.isNull() and self._keyframes_ready and self.keyframes:
                near = self._nearest_keyframe_time(self.keyframes, self.current_time)
                cached = self.filmstrip.pixmap_for_time(near)
            if not cached.isNull():
                # 帧条缓存只是 240px 缩略图，只能作为即时占位；
                # 必须继续抽全分辨率帧覆盖，否则主画面会一直模糊。
                self.frame_view.setPixmap(cached)
                self._show_frame_view()
            self._request_preview_frame()
            self._request_filmstrip()


    def _on_player_position(self, pos: int) -> None:
        self.current_time = pos / 1000.0
        if not self._updating_slider:
            self._updating_slider = True
            self.position_slider.setValue(pos)
            self._updating_slider = False
        self.timeline.setPlayhead(self.current_time)
        self._update_time_label()
        self._maybe_follow_filmstrip()


    def _maybe_follow_filmstrip(self) -> None:
        """播放时让帧预览跟随播放头滚动。

        关键帧就绪后以最近的真实关键帧为单位跳格：只有播放头跨过新关键帧、
        且距上次刷新超过节流间隔时才抽帧，因此不会每帧都启动 ffmpeg。
        关键帧扫描期间（大文件可能十几秒）先用逐帧模式按整秒跳格顶上，
        避免预览条在扫描完成前一直静止。
        """
        if self.player.playbackState() != QMediaPlayer.PlaybackState.PlayingState:
            return
        if not self.sources:
            return
        now = time.monotonic()
        if not self._keyframes_ready or not self.keyframes:
            # 扫描未完成：逐帧模式按整秒跟随，1 秒节流避免与扫描抢 IO
            if now - self._last_filmstrip_refresh < 1.0:
                return
            self._request_filmstrip()
            return
        if now - self._last_filmstrip_refresh < 0.25:
            return
        center = self._nearest_keyframe_time(self.keyframes, self.current_time)
        if center < 0 or abs(center - self._filmstrip_play_center) < 1e-6:
            return
        self._request_filmstrip(center)


    def _on_playback_state(self, state) -> None:
        playing = state == QMediaPlayer.PlaybackState.PlayingState
        self._refresh_playback_icons()
        if playing:
            if self._video_page_ready:
                self._show_video_view()
            else:
                # 兜底：个别后端不触发 videoFrameChanged 时也能在短时间内切过去
                QTimer.singleShot(300, self._fallback_video_view)
        else:
            self._video_page_ready = False
            # 暂停/停止后用 ffmpeg 精确抽取当前帧，避免停留在旧画面
            self._request_preview_frame()
            self._request_filmstrip()


    def _on_volume_changed(self, value: int) -> None:
        self.audio_output.setVolume(max(0.0, min(1.0, value / 100.0)))
        if value > 0 and self.audio_output.isMuted():
            self.audio_output.setMuted(False)
            self.btn_mute.setChecked(False)
        self._refresh_playback_icons()


    def _toggle_mute(self, checked: bool) -> None:
        self.audio_output.setMuted(checked)
        self._refresh_playback_icons()


    def _update_time_label(self) -> None:
        total = self.sources[0].duration if self.sources else 0.0
        self.time_label.setText(f"{format_time(self.current_time)} / {format_time(total)}")

    # ------------------------------------------------------------------
    # 定位与选段
    # ------------------------------------------------------------------

    def _frame_interval(self) -> float:
        """按视频标称帧率返回一帧的时长（秒）。"""
        fps = 30.0
        if self.sources:
            streams = self.sources[0].video_streams()
            if streams:
                try:
                    fps = float(Fraction(streams[0].r_frame_rate or "30/1"))
                except (ValueError, ZeroDivisionError):
                    fps = 30.0
        if fps <= 0 or fps > 1000:
            fps = 30.0
        return 1.0 / fps


    def step(self, direction: int, mode: str) -> None:
        if not self.sources:
            return
        # 步进时先暂停，避免播放中的实时画面覆盖静帧预览
        if self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState:
            self.player.pause()
        duration = self.sources[0].duration
        t = self.current_time
        if mode == "frame":
            # 对齐到整帧边界后再移动一帧，避免浮点累积导致画面不变化
            interval = self._frame_interval()
            t = round(t / interval) * interval + direction * interval
        elif mode == "1s":
            t += direction * 1.0
        elif mode == "30s":
            t += direction * 30.0
        t = max(0.0, min(duration, t))
        self.seek(t)   # seek 内部已请求静帧与帧预览条，避免重复抽帧
