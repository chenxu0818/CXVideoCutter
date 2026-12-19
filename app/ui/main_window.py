"""主窗口：预览、剪辑选段、轨道管理与导出。"""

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

from ..core.exporter import ExportWorker
from ..core.ffmpeg import format_time, probe_media, probe_version
from ..core.i18n import set_language, tr
from ..core.logger import cleanup_old_logs, log_error, log_info
from ..core.models import Chapter, MediaSource, Segment
from ..core.paths import native_path
from ..core.repair import detect_issues, repair_video, suggested_output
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


class MainWindow(QMainWindow):
    def __init__(self):
        super().__init__()
        self.app_settings = AppSettings()
        set_language(self.app_settings.language())
        output_dir = self.app_settings.output_dir()
        os.makedirs(output_dir, exist_ok=True)

        self.setWindowTitle(tr("CXVideoCutter - 无损视频剪辑"))
        self.setWindowIcon(app_icon())
        self.setAcceptDrops(True)
        self.setMinimumSize(ui_px(1100), ui_px(700))
        self._restore_window_geometry()

        # 数据
        self.sources: List[MediaSource] = []
        self.segments: List[Segment] = []
        self.chapters: List[Chapter] = []
        self.keyframes: List[float] = []
        self._keyframes_ready = False
        self.current_time = 0.0
        self.in_point = 0.0
        self.out_point = 0.0
        self._next_segment_id = 0
        self._key_loader: KeyframeLoader | None = None
        self._thumb_loader = ThumbnailLoader(self)
        self._thumb_loader.thumb_ready.connect(self._on_thumb_ready)
        self._worker: ExportWorker | None = None
        self._updating_slider = False
        self._timeline_collapsed = False
        self._step_labels: List[QLabel] = []
        self._preview_path = os.path.join(tempfile.gettempdir(), "cxvc_preview_frame.jpg")
        self._preview_time = -1.0
        self._preview_applied_id = 0
        self._video_page_ready = False
        self._taskbar = TaskbarProgress()

        # 帧预览条：当前帧居中，左右为前后帧
        self.filmstrip = FilmstripWidget(self)
        self.filmstrip.frameClicked.connect(self._on_filmstrip_clicked)
        self.filmstrip.countChanged.connect(lambda: self._request_filmstrip())
        self._filmstrip_loader = FilmstripLoader(self)
        self._filmstrip_loader.frames_ready.connect(self._on_filmstrip_frames)
        self._filmstrip_applied_id = 0
        # 合并拖拽进度条等密集定位请求，避免反复启动抽帧任务
        self._filmstrip_timer = QTimer(self)
        self._filmstrip_timer.setSingleShot(True)
        self._filmstrip_timer.setInterval(25)
        self._filmstrip_timer.timeout.connect(self._flush_filmstrip_request)
        self._pending_filmstrip_t = 0.0
        # 播放时帧预览跟随播放头的关键帧；用最近刷新时间节流，避免每帧抽帧。
        self._filmstrip_play_center = -1.0
        self._last_filmstrip_refresh = 0.0

        # 播放器
        self.player = QMediaPlayer(self)
        self.audio_output = QAudioOutput(self)
        self.audio_output.setVolume(0.8)
        self.player.setAudioOutput(self.audio_output)
        self.video_widget = QVideoWidget(self)
        self.video_widget.setAspectRatioMode(Qt.AspectRatioMode.KeepAspectRatio)
        self.player.setVideoOutput(self.video_widget)
        self.player.positionChanged.connect(self._on_player_position)
        self.player.playbackStateChanged.connect(self._on_playback_state)
        sink = self.player.videoSink()
        if sink is not None and hasattr(sink, "videoFrameChanged"):
            sink.videoFrameChanged.connect(self._on_video_frame)

        # 静帧预览（用 ffmpeg 按时间点抽帧，暂停/逐帧时显示，避免 QVideoWidget 停留在旧画面）
        self._preview_loader = PreviewFrameLoader(self)
        self._preview_loader.frame_ready.connect(self._on_preview_frame)

        self.export_panel = ExportPanel(self)
        self.export_panel.setOutputDir(output_dir)
        self._build_ui()
        self._wire()
        self._update_segment_ui()
        self._update_track_ui()

    # ------------------------------------------------------------------
    # 窗口尺寸自适应
    # ------------------------------------------------------------------
    def _fit_window_to_screen(self) -> None:
        """按可用屏幕空间设置初始窗口大小，并居中显示。"""
        screen = QGuiApplication.primaryScreen()
        if screen is None:
            self.resize(ui_px(1440), ui_px(920))
            return
        available = screen.availableGeometry()
        width = min(int(available.width() * 0.9), ui_px(1440))
        height = min(int(available.height() * 0.9), ui_px(920))
        width = max(width, min(ui_px(1100), available.width()))
        height = max(height, min(ui_px(700), available.height()))
        self.resize(width, height)
        self.move(
            available.x() + (available.width() - width) // 2,
            available.y() + (available.height() - height) // 2,
        )

    def _restore_window_geometry(self) -> None:
        """恢复上次的窗口几何；首次启动或几何失效时按屏幕自适应。"""
        saved = self.app_settings.window_geometry()
        if saved:
            try:
                x, y, width, height = (int(part) for part in saved.split(","))
                geometry = QRect(x, y, width, height)
                if (geometry.width() >= self.minimumWidth()
                        and geometry.height() >= self.minimumHeight()
                        and QGuiApplication.screenAt(geometry.center()) is not None):
                    self.setGeometry(geometry)
                    return
            except (ValueError, TypeError):
                pass
        self._fit_window_to_screen()

    # ------------------------------------------------------------------
    # 静帧预览
    # ------------------------------------------------------------------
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
    def _build_ui(self) -> None:
        # 菜单
        self.menu_file = self.menuBar().addMenu(tr("文件(&F)"))
        self.act_open = QAction(tr("打开视频"), self)
        self.act_open.setShortcut(QKeySequence("Ctrl+O"))
        self.act_open.triggered.connect(lambda: self.open_video())
        self.menu_file.addAction(self.act_open)
        self.act_repair = QAction(tr("修复视频"), self)
        self.act_repair.triggered.connect(lambda: self.repair_video_dialog())
        self.menu_file.addAction(self.act_repair)
        self.act_audio = QAction(tr("添加外部音轨"), self)
        self.act_audio.triggered.connect(lambda: self.add_external("audio"))
        self.menu_file.addAction(self.act_audio)
        self.act_sub = QAction(tr("添加外部字幕"), self)
        self.act_sub.triggered.connect(lambda: self.add_external("subtitle"))
        self.menu_file.addAction(self.act_sub)
        self.menu_file.addSeparator()
        self.act_quit = QAction(tr("退出"), self)
        self.act_quit.triggered.connect(self.close)
        self.menu_file.addAction(self.act_quit)

        self.menu_edit = self.menuBar().addMenu(tr("编辑(&E)"))
        self.act_add_seg = QAction(tr("添加当前片段"), self)
        self.act_add_seg.triggered.connect(lambda: self.add_segment(self.in_point, self.out_point))
        self.menu_edit.addAction(self.act_add_seg)
        self.act_clear = QAction(tr("清空所有片段"), self)
        self.act_clear.triggered.connect(self.clear_segments)
        self.menu_edit.addAction(self.act_clear)

        self.menu_settings = self.menuBar().addMenu(tr("设置(&S)"))
        self.act_settings = QAction(tr("设置"), self)
        self.act_settings.triggered.connect(self.open_settings)
        self.menu_settings.addAction(self.act_settings)
        self.menu_settings.addSeparator()
        self.act_cache_cleanup = QAction(tr("缓存清理"), self)
        self.act_cache_cleanup.triggered.connect(self.open_cache_cleanup)
        self.menu_settings.addAction(self.act_cache_cleanup)
        self.act_log_cleanup = QAction(tr("日志清理"), self)
        self.act_log_cleanup.triggered.connect(self.open_log_cleanup)
        self.menu_settings.addAction(self.act_log_cleanup)

        self.menu_help = self.menuBar().addMenu(tr("帮助(&H)"))
        self.act_update = QAction(tr("更新"), self)
        self.act_update.triggered.connect(self._check_update)
        self.menu_help.addAction(self.act_update)
        self.act_about = QAction(tr("关于"), self)
        self.act_about.triggered.connect(self._about)
        self.menu_help.addAction(self.act_about)

        # 工具栏（导出按钮位于右上角）
        toolbar = QToolBar(tr("主工具栏"))
        toolbar.setMovable(False)
        self.toolbar = toolbar
        self.addToolBar(toolbar)
        self.btn_open = QPushButton(tr("打开视频"))
        self.btn_open.clicked.connect(lambda: self.open_video())
        toolbar.addWidget(self.btn_open)
        self.file_label = QLabel(tr("未打开视频"))
        self.file_label.setProperty("muted", True)
        toolbar.addWidget(self.file_label)
        spacer = QWidget()
        spacer.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Preferred)
        toolbar.addWidget(spacer)
        self.btn_export_top = QPushButton(tr("导出"))
        self.btn_export_top.setObjectName("primaryButton")
        self.btn_export_top.setFixedWidth(ui_px(90))
        self.btn_export_top.clicked.connect(self.open_export_dialog)
        toolbar.addWidget(self.btn_export_top)

        # 左侧：预览 + 控制 + 时间轴（预览自动占满剩余高度，不做纵向拖拽）
        left = QWidget()
        left_layout = QVBoxLayout(left)
        left_layout.setContentsMargins(8, 8, 8, 8)
        left_layout.setSpacing(2)

        self.preview = QFrame()
        self.preview.setObjectName("preview")
        self.preview.installEventFilter(self)
        preview_layout = QVBoxLayout(self.preview)
        preview_layout.setContentsMargins(0, 0, 0, 0)
        self.preview_stack = QStackedWidget()
        self.frame_view = FrameView()
        self.preview_stack.addWidget(self.frame_view)     # 页 0：静帧
        self.preview_stack.addWidget(self.video_widget)   # 页 1：实时播放
        preview_layout.addWidget(self.preview_stack, 1)
        self.preview.setMinimumHeight(ui_px(200))
        self.preview.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Expanding)
        self.preview_stack.setCurrentIndex(0)
        left_layout.addWidget(self.preview, 1)

        controls = QWidget()
        controls_layout = QVBoxLayout(controls)
        controls_layout.setContentsMargins(0, 0, 0, 0)
        controls_layout.setSpacing(2)
        left_layout.addWidget(controls, 0)

        # 帧预览条：折叠按钮叠在帧区域右上角，不额外占用一行
        self._filmstrip_collapsed = False
        self.btn_filmstrip_toggle = QPushButton(self.filmstrip)
        self.btn_filmstrip_toggle.setObjectName("iconButton")
        self.btn_filmstrip_toggle.setFixedSize(ui_px(28), ui_px(22))
        self.btn_filmstrip_toggle.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_filmstrip_toggle.clicked.connect(self._toggle_filmstrip)
        self.filmstrip.set_toggle_button(self.btn_filmstrip_toggle)
        controls_layout.addWidget(self.filmstrip)

        # 播放控制：播放/暂停、停止、静音使用纯图标按钮（参考 CXPurePlayer）
        play_row = QHBoxLayout()
        self.btn_play = QPushButton()
        self.btn_play.setObjectName("iconButton")
        self.btn_play.setFixedSize(ui_px(34), ui_px(30))
        self.btn_play.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_stop = QPushButton()
        self.btn_stop.setObjectName("iconButton")
        self.btn_stop.setFixedSize(ui_px(34), ui_px(30))
        self.btn_stop.setCursor(Qt.CursorShape.PointingHandCursor)
        self.position_slider = GestureSlider(Qt.Orientation.Horizontal)
        # 显式 objectName：macOS 原生样式下通用 QSlider 规则不保证生效
        self.position_slider.setObjectName("positionSlider")
        self.time_label = QLabel("00:00:00.000 / 00:00:00.000")
        self.time_label.setMinimumWidth(ui_px(230))
        self.time_label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.btn_mute = QPushButton()
        self.btn_mute.setObjectName("iconButton")
        self.btn_mute.setCheckable(True)
        self.btn_mute.setFixedSize(ui_px(34), ui_px(30))
        self.btn_mute.setCursor(Qt.CursorShape.PointingHandCursor)
        self.volume_slider = GestureSlider(Qt.Orientation.Horizontal)
        self.volume_slider.setObjectName("volumeSlider")
        self.volume_slider.setRange(0, 100)
        self.volume_slider.setValue(80)
        self.volume_slider.gesture_unit = 0.5
        self.volume_slider.setFixedWidth(84)
        self.volume_slider.setToolTip(tr("音量"))
        play_row.addWidget(self.btn_play)
        play_row.addWidget(self.btn_stop)
        play_row.addWidget(self.position_slider, 1)
        play_row.addWidget(self.btn_mute)
        play_row.addWidget(self.volume_slider)
        play_row.addWidget(self.time_label)
        controls_layout.addLayout(play_row)

        # 步进控制
        step_row = QHBoxLayout()
        step_row.setSpacing(0)
        self.label_seek = QLabel(tr("精确定位："))
        step_row.addWidget(self.label_seek)
        step_row.addSpacing(12)
        step_widget, label = self._make_step_widget(tr("逐帧:"), "frame")
        step_row.addWidget(step_widget)
        self._step_labels.append(label)
        step_row.addWidget(self._vseparator())
        step_widget, label = self._make_step_widget(tr("1 秒:"), "1s")
        step_row.addWidget(step_widget)
        self._step_labels.append(label)
        step_row.addWidget(self._vseparator())
        step_widget, label = self._make_step_widget(tr("30 秒:"), "30s")
        step_row.addWidget(step_widget)
        self._step_labels.append(label)
        step_row.addStretch(1)
        controls_layout.addLayout(step_row)

        # 入点 / 出点
        self.timeline = Timeline()
        io_row = QHBoxLayout()
        io_row.setSpacing(0)
        self.label_start = QLabel(tr("起点"))
        self.label_end = QLabel(tr("终点"))
        self.edit_in = TimeEdit()
        self.edit_out = TimeEdit()
        self.edit_in.timeChanged.connect(self._on_in_changed)
        self.edit_out.timeChanged.connect(self._on_out_changed)
        io_row.addWidget(self.label_start)
        io_row.addSpacing(8)
        io_row.addWidget(self.edit_in)
        io_row.addSpacing(12)
        self.btn_set_in = QPushButton(tr("设为起点 (I)"))
        self.btn_set_in.clicked.connect(self.set_in_point)
        io_row.addWidget(self.btn_set_in)
        # 起点组 / 终点组之间用与步进控件一致的分隔符
        io_row.addWidget(self._vseparator())
        io_row.addWidget(self.label_end)
        io_row.addSpacing(8)
        io_row.addWidget(self.edit_out)
        io_row.addSpacing(12)
        self.btn_set_out = QPushButton(tr("设为终点 (O)"))
        self.btn_set_out.clicked.connect(self.set_out_point)
        io_row.addWidget(self.btn_set_out)
        # 终点按钮与添加片段之间加大间隔，区分功能分组
        io_row.addSpacing(26)
        self.btn_add_seg = QPushButton(tr("+ 添加片段"))
        self.btn_add_seg.setObjectName("primaryButton")
        self.btn_add_seg.clicked.connect(lambda: self.add_segment(self.in_point, self.out_point))
        io_row.addWidget(self.btn_add_seg)
        io_row.addStretch(1)
        # 缩放与折叠按钮统一用纯图标，避免英文文案在固定宽度里被截断
        self.btn_zoom_out = QPushButton()
        self.btn_zoom_in = QPushButton()
        self.btn_timeline_toggle = QPushButton()
        for button in (self.btn_zoom_out, self.btn_zoom_in, self.btn_timeline_toggle):
            button.setObjectName("iconButton")
            button.setFixedSize(ui_px(34), ui_px(30))
            button.setCursor(Qt.CursorShape.PointingHandCursor)
        self.btn_zoom_in.clicked.connect(self.timeline.zoomIn)
        self.btn_zoom_out.clicked.connect(self.timeline.zoomOut)
        self.btn_timeline_toggle.clicked.connect(self._toggle_timeline)
        io_row.addSpacing(16)
        io_row.addWidget(self.btn_zoom_out)
        io_row.addSpacing(2)
        io_row.addWidget(self.btn_zoom_in)
        io_row.addSpacing(2)
        io_row.addWidget(self.btn_timeline_toggle)
        controls_layout.addLayout(io_row)

        # 时间轴
        self.timeline.setToolTip(
            tr("时间轴（单击定位，拖拽选择片段，Ctrl+滚轮或双指捏合缩放，双指滑动快进）")
        )
        self.timeline.seekRequested.connect(self.seek)
        self.timeline.segmentCreated.connect(self.add_segment)
        controls_layout.addWidget(self.timeline, 0)

        # 右侧：片段 + 轨道
        right = QWidget()
        right_layout = QVBoxLayout(right)
        right_layout.setContentsMargins(0, 8, 8, 8)
        self.segment_panel = SegmentPanel()
        self.track_panel = TrackPanel()
        splitter = QSplitter(Qt.Orientation.Vertical)
        splitter.addWidget(self.segment_panel)
        splitter.addWidget(self.track_panel)
        splitter.setSizes([420, 380])
        right_layout.addWidget(splitter)

        # 左右面板固定布局：左侧自适应，右侧固定 280px（无横向拖拽手柄）
        body = QWidget()
        body_layout = QHBoxLayout(body)
        body_layout.setContentsMargins(0, 0, 0, 0)
        body_layout.setSpacing(0)
        body_layout.addWidget(left, 1)
        body_layout.addWidget(right, 0)
        self.left_pane = left
        self.right_pane = right
        self._apply_pane_widths()

        central = QWidget()
        root = QVBoxLayout(central)
        root.setContentsMargins(0, 0, 0, 0)
        root.addWidget(body, 1)
        self.setCentralWidget(central)

        # 导出设置对话框
        self.export_dialog = ExportDialog(self.export_panel, self)

        # 快捷键
        self._act_play = QAction(tr("播放/暂停"), self)
        self._act_play.setShortcut(QKeySequence("Space"))
        self._act_play.triggered.connect(self.toggle_play)
        self.addAction(self._act_play)
        for key, slot in (
            ("Left", lambda: self.step(-1, "1s")),
            ("Right", lambda: self.step(1, "1s")),
            ("Ctrl+Left", lambda: self.step(-1, "frame")),
            ("Ctrl+Right", lambda: self.step(1, "frame")),
            ("I", self.set_in_point),
            ("O", self.set_out_point),
        ):
            act = QAction(self)
            act.setShortcut(QKeySequence(key))
            act.triggered.connect(slot)
            self.addAction(act)

    @staticmethod
    def _vseparator() -> QWidget:
        """竖向分隔符：自带左右等宽留白，保证前后间隔一致。"""
        wrapper = QWidget()
        wrapper.setFixedWidth(ui_px(21))
        layout = QHBoxLayout(wrapper)
        layout.setContentsMargins(ui_px(9), 0, ui_px(9), 0)
        layout.setSpacing(0)
        line = QWidget()
        line.setObjectName("vsep")
        line.setFixedSize(ui_px(3), ui_px(22))
        layout.addWidget(line)
        return wrapper

    def _make_step_widget(self, label_text: str, mode: str):
        widget = QWidget()
        layout = QHBoxLayout(widget)
        layout.setContentsMargins(0, 0, 0, 0)
        layout.setSpacing(2)
        label = QLabel(label_text)
        layout.addWidget(label)
        prev = QPushButton("◀")
        nxt = QPushButton("▶")
        # 原尺寸为宽 30 / 高约 24 逻辑像素；缩到约 80% 后为 24×20，
        # 配合下面的 stepButton 样式减小内边距，箭头仍保持清晰可点。
        for button in (prev, nxt):
            button.setObjectName("stepButton")
            button.setFixedSize(ui_px(24), ui_px(20))
        prev.clicked.connect(lambda: self.step(-1, mode))
        nxt.clicked.connect(lambda: self.step(1, mode))
        layout.addWidget(prev)
        layout.addWidget(nxt)
        return widget, label

    # ------------------------------------------------------------------
    # 布局：右侧固定宽度 / 帧预览条折叠
    # ------------------------------------------------------------------
    def _apply_pane_widths(self) -> None:
        """右侧面板固定 280px（按界面缩放换算），左侧占满剩余宽度。"""
        self.right_pane.setFixedWidth(ui_px(280))

    def _refresh_filmstrip_button(self) -> None:
        color = palette().get("text_soft", "#aab6cb")
        self.btn_filmstrip_toggle.setIcon(
            icon("chevron_down" if self._filmstrip_collapsed else "chevron_up", color)
        )
        self.btn_filmstrip_toggle.setIconSize(QSize(ui_px(16), ui_px(16)))
        self.btn_filmstrip_toggle.setToolTip(
            tr("展开帧预览") if self._filmstrip_collapsed else tr("收起帧预览")
        )

    def _toggle_filmstrip(self) -> None:
        """收起/展开帧预览条；收起后只留按钮窄条，视频区域自动填充。"""
        self._filmstrip_collapsed = not self._filmstrip_collapsed
        self.filmstrip.setCollapsed(self._filmstrip_collapsed)
        self._refresh_filmstrip_button()
        if not self._filmstrip_collapsed and self.sources:
            self._request_filmstrip()

    def _refresh_timeline_buttons(self) -> None:
        """时间轴缩放 / 折叠按钮统一使用图标，tooltip 随语言切换。"""
        color = palette().get("text_soft", "#aab6cb")
        size = QSize(ui_px(18), ui_px(18))
        self.btn_zoom_out.setIcon(icon("zoom_out", color))
        self.btn_zoom_out.setIconSize(size)
        self.btn_zoom_out.setToolTip(tr("缩小时间轴"))
        self.btn_zoom_in.setIcon(icon("zoom_in", color))
        self.btn_zoom_in.setIconSize(size)
        self.btn_zoom_in.setToolTip(tr("放大时间轴"))
        self.btn_timeline_toggle.setIcon(
            icon("timeline_show" if self._timeline_collapsed else "timeline_hide", color)
        )
        self.btn_timeline_toggle.setIconSize(size)
        self.btn_timeline_toggle.setToolTip(
            tr("展开时间轴") if self._timeline_collapsed else tr("收起时间轴")
        )

    def _toggle_timeline(self) -> None:
        """折叠时间轴，视频预览区自动占满腾出的高度。"""
        self._timeline_collapsed = not self._timeline_collapsed
        self.timeline.setVisible(not self._timeline_collapsed)
        self._refresh_timeline_buttons()

    # ------------------------------------------------------------------
    # 图标按钮（播放/暂停/停止/静音）
    # ------------------------------------------------------------------
    def _refresh_playback_icons(self) -> None:
        """按当前主题与主窗口缩放重绘控制图标，并同步按钮提示文字。"""
        color = palette().get("text_soft", "#aab6cb")
        size = QSize(ui_px(20), ui_px(20))
        playing = self.player.playbackState() == QMediaPlayer.PlaybackState.PlayingState
        self.btn_play.setIcon(icon("pause" if playing else "play", color))
        self.btn_play.setIconSize(size)
        self.btn_play.setToolTip(tr("暂停") if playing else tr("播放"))
        self.btn_stop.setIcon(icon("stop", color))
        self.btn_stop.setIconSize(size)
        self.btn_stop.setToolTip(tr("停止"))
        muted = self.btn_mute.isChecked()
        self.btn_mute.setIcon(icon("mute" if muted else "volume", color))
        self.btn_mute.setIconSize(size)
        self.btn_mute.setToolTip(tr("取消静音") if muted else tr("静音"))

    def _wire(self) -> None:
        self._refresh_playback_icons()
        self._refresh_filmstrip_button()
        self._refresh_timeline_buttons()
        self.btn_play.clicked.connect(self.toggle_play)
        self.btn_stop.clicked.connect(self.stop)
        self.btn_mute.clicked.connect(self._toggle_mute)
        self.volume_slider.valueChanged.connect(self._on_volume_changed)
        self.position_slider.sliderMoved.connect(lambda v: self.seek(v / 1000.0))
        self.position_slider.userValueChanged.connect(lambda v: self.seek(v / 1000.0))
        self.segment_panel.removeRequested.connect(self.remove_segment)
        self.segment_panel.locateStartRequested.connect(
            lambda seg_id: self._locate_segment(seg_id, "start")
        )
        self.segment_panel.locateEndRequested.connect(
            lambda seg_id: self._locate_segment(seg_id, "end")
        )
        self.track_panel.addExternalRequested.connect(self.add_external)
        self.track_panel.removeTrackRequested.connect(self.remove_track)
        self.track_panel.addChapterRequested.connect(self.add_chapter)
        self.track_panel.removeChapterRequested.connect(self.remove_chapter)
        self.track_panel.chapterSelected.connect(self.seek)
        self.export_panel.exportRequested.connect(self.start_export)
        self.export_panel.cancelRequested.connect(self.cancel_export)

    # ------------------------------------------------------------------
    # 触控板手势（预览区左右滑动快进、捏合缩放时间轴）
    # ------------------------------------------------------------------
    def eventFilter(self, obj, event):  # noqa: N802
        if (obj is self.preview and event.type() == QEvent.Type.NativeGesture
                and self.sources):
            kind = event.gestureType()
            if kind in (
                Qt.NativeGestureType.PanNativeGesture,
                Qt.NativeGestureType.SwipeNativeGesture,
            ):
                delta = event.delta()
                dx = delta.x() if hasattr(delta, "x") else 0.0
                if abs(dx) < 0.01:
                    dx = float(event.value()) * 20.0
                if abs(dx) > 0.01:
                    step = max(1.0, self.sources[0].duration * 0.01)
                    self.seek(self.current_time + (dx / 20.0) * step)
                event.accept()
                return True
            if kind == Qt.NativeGestureType.ZoomNativeGesture:
                factor = float(event.value())
                if 0.5 < factor < 2.0:
                    self.timeline.canvas.set_zoom(self.timeline.canvas.zoom * factor)
                event.accept()
                return True
        return super().eventFilter(obj, event)

    # ------------------------------------------------------------------
    # 拖放打开文件
    # ------------------------------------------------------------------
    def dragEnterEvent(self, event: QDragEnterEvent) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragEnterEvent(event)

    def dragMoveEvent(self, event) -> None:  # noqa: N802
        if event.mimeData().hasUrls():
            event.acceptProposedAction()
        else:
            super().dragMoveEvent(event)

    def dropEvent(self, event: QDropEvent) -> None:  # noqa: N802
        urls = event.mimeData().urls()
        if not urls:
            super().dropEvent(event)
            return
        event.acceptProposedAction()
        paths = [
            native_path(u.toLocalFile())
            for u in urls if u.isLocalFile()
            and os.path.isfile(native_path(u.toLocalFile()))
        ]
        if not paths:
            return
        # 第一个视频作为主视频；其余音频/字幕作为外部轨道添加
        video = next((p for p in paths if p.lower().endswith(self.VIDEO_EXTENSIONS)), None)
        if video:
            self.open_video(video)
        elif self.sources:
            show_info(self, tr("提示"), tr("拖入的文件不是视频，已忽略。"))
        else:
            show_info(self, tr("提示"), tr("请拖入视频文件。"))
            return
        for path in paths:
            if path == video:
                continue
            if path.lower().endswith(self.AUDIO_EXTENSIONS):
                self.add_external_path("audio", path)
            elif path.lower().endswith(self.SUBTITLE_EXTENSIONS):
                self.add_external_path("subtitle", path)

    # ------------------------------------------------------------------
    # 媒体打开与播放
    # ------------------------------------------------------------------
    VIDEO_EXTENSIONS = (".mp4", ".mkv", ".mov", ".avi", ".ts", ".flv", ".webm", ".m4v")
    AUDIO_EXTENSIONS = (".mp3", ".aac", ".m4a", ".flac", ".wav", ".ogg", ".opus", ".wma")
    SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".vtt")

    def _run_repair_worker(self, worker, dlg, done_signal) -> tuple[bool, object]:
        """模态运行检测/修复 worker，返回 (是否完成, 结果)。点停止或失败返回 False。"""
        holder: dict = {"done": False, "value": None, "error": None}

        def on_progress(value: int) -> None:
            dlg.set_progress(value)

        def on_done(value) -> None:
            holder["done"] = True
            holder["value"] = value
            dlg.accept()

        def on_failed(message: str) -> None:
            holder["error"] = message
            dlg.accept()

        worker.progress.connect(on_progress)
        done_signal.connect(on_done)
        worker.failed.connect(on_failed)
        dlg.stopped.connect(worker.stop)
        dlg.rejected.connect(worker.stop)
        worker.start()
        dlg.exec()
        worker.wait(1500)
        return holder["done"], holder["error"] or holder["value"]

    def _check_and_repair_on_open(self, path: str) -> tuple[str, bool]:
        """打开前体检；用户确认修复则生成新文件并返回其路径。返回 (路径, 是否修复过)。"""
        from .repair_worker import RepairWorker
        dlg = RepairProgressDialog(os.path.basename(path), "detect", self)
        worker = RepairWorker("detect", path, parent=self)
        done, result = self._run_repair_worker(worker, dlg, worker.detected)
        if not done or result is None:
            return path, False
        if not result.issues:
            return path, False
        report = RepairReportDialog(result, self)
        if report.exec() != QDialog.DialogCode.Accepted:
            return path, False
        if not report.checked_issues:
            return path, False

        out = suggested_output(path)
        if os.path.abspath(out) == os.path.abspath(path):
            out = os.path.splitext(path)[0] + "_repaired" + os.path.splitext(path)[1]
        dlg2 = RepairProgressDialog(os.path.basename(out), "repair", self)
        worker2 = RepairWorker("repair", path, result=result, output=out, parent=self)
        done2, value2 = self._run_repair_worker(worker2, dlg2, worker2.repaired)
        if not done2 or not isinstance(value2, str) or not os.path.isfile(value2):
            if worker2._cancelled():
                return path, False
            show_warning(self, tr("修复失败"), str(value2 or tr("修复过程中出现错误")))
            return path, False
        log_info(f"录制文件已修复: {path} -> {value2}")
        show_info(self, tr("修复完成"),
                  tr("已生成修复后的文件：\n{path}\n\n软件将打开修复后的版本。")
                  .format(path=value2))
        return value2, True

    def repair_video_dialog(self) -> None:
        """文件菜单：主动选择一个文件体检并修复。"""
        path, _ = QFileDialog.getOpenFileName(
            self, tr("选择要修复的视频"), "",
            f"{tr('视频文件 (*.mp4 *.mkv *.mov *.avi *.ts *.flv *.webm *.m4v)')};;"
            f"{tr('所有文件 (*.*)')}",
        )
        if not path:
            return
        path = native_path(path)
        from .repair_worker import RepairWorker
        dlg = RepairProgressDialog(os.path.basename(path), "detect", self)
        worker = RepairWorker("detect", path, parent=self)
        done, result = self._run_repair_worker(worker, dlg, worker.detected)
        if not done or result is None:
            return
        report = RepairReportDialog(result, self)
        if report.exec() != QDialog.DialogCode.Accepted:
            return
        if not report.checked_issues:
            show_info(self, tr("无需修复"), tr("没有选择任何可修复的问题，文件保持不变。"))
            return
        out = suggested_output(path)
        dlg2 = RepairProgressDialog(os.path.basename(out), "repair", self)
        worker2 = RepairWorker("repair", path, result=result, output=out, parent=self)
        done2, value2 = self._run_repair_worker(worker2, dlg2, worker2.repaired)
        if not done2 or not isinstance(value2, str) or not os.path.isfile(value2):
            if not worker2._cancelled():
                show_warning(self, tr("修复失败"), str(value2 or tr("修复过程中出现错误")))
            return
        log_info(f"主动修复录制文件: {path} -> {value2}")
        show_info(self, tr("修复完成"),
                  tr("已生成修复后的文件：\n{path}").format(path=value2))
        if ask_yes_no(self, tr("是否打开修复后的视频？"), tr("修复完成")):
            self.open_video(value2)

    def open_video(self, path: str | None = None) -> None:
        if not path:
            path, _ = QFileDialog.getOpenFileName(
                self, tr("打开视频"), "",
                f"{tr('视频文件 (*.mp4 *.mkv *.mov *.avi *.ts *.flv *.webm *.m4v)')};;"
                f"{tr('所有文件 (*.*)')}",
            )
        if not path:
            return
        path = native_path(path)
        log_info(f"打开视频: {path}")
        try:
            source = probe_media(path, 0)
            if not source.video_streams():
                raise RuntimeError(tr("文件中未找到可用轨道"))
        except Exception as exc:
            log_error(f"打开视频失败: {path} - {exc}")
            show_warning(self, tr("提示"), str(exc))
            return

        # 打开前先询问是否需要体检：选「是」才检测，选「否」直接打开原文件
        do_check = ask_yes_no(
            self,
            tr("是否检测文件提示").format(name=os.path.basename(path)),
            tr("录制文件体检"),
            default_yes=True,
        )
        log_info(f"体检询问结果: {path} -> {'检测' if do_check else '跳过'}")
        if do_check:
            try:
                new_path, repaired = self._check_and_repair_on_open(path)
            except Exception as exc:
                log_error(f"录制文件体检失败: {path} - {exc}")
                new_path, repaired = path, False
            if repaired:
                path = new_path
                source = probe_media(path, 0)

        # 先停掉上一次的扫描线程
        if self._key_loader and self._key_loader.isRunning():
            self._key_loader.stop()
            self._key_loader.wait(2000)

        # 模态扫描关键帧：扫描期间不允许操作软件；点「停止」则取消打开。
        dlg = ScanProgressDialog(os.path.basename(path), self)
        loader = KeyframeLoader(path, source.duration, self)
        result: dict = {"frames": None}

        def on_progress(value: int) -> None:
            dlg.set_progress(value)

        def on_finished(frames: List[float]) -> None:
            result["frames"] = frames
            dlg.accept()

        def on_stopped() -> None:
            loader.stop()

        dlg.stopped.connect(on_stopped)
        dlg.rejected.connect(on_stopped)   # 点标题栏 X 关闭也算取消
        loader.progress.connect(on_progress)
        loader.finished_load.connect(on_finished)
        loader.start()
        dlg.exec()   # 模态，阻塞直到扫描完成或用户点「停止」
        if result["frames"] is None:
            # 用户点了「停止」：取消扫描并放弃打开（界面保持打开前的状态）
            if loader.isRunning():
                loader.wait(2000)
            log_info(f"取消打开视频: {path}")
            return

        self.player.stop()
        self._video_page_ready = False
        self.sources = [source]
        self.segments = []
        self.chapters = []
        self.keyframes = []
        self._keyframes_ready = False
        self.current_time = 0.0
        self._next_segment_id = 0
        duration = source.duration
        self.in_point = 0.0
        self.out_point = min(duration, 10.0) if duration > 0 else 0.0

        self.file_label.setText(os.path.basename(path))
        self.export_panel.setSourcePath(path)
        self.player.setSource(QUrl.fromLocalFile(path))
        self.timeline.setMedia(duration, [])
        self.timeline.setInOut(self.in_point, self.out_point)
        self.position_slider.setRange(0, int(duration * 1000))
        # 手势每像素约移动 0.5% 时长，保证长视频也能明显快进
        self.position_slider.gesture_unit = max(100, int(duration * 1000 / 200))
        self.edit_in.setSeconds(0)
        self.edit_out.setSeconds(self.out_point)
        self.frame_view.clear()
        self.filmstrip.clear()
        self.seek(0)   # 先按逐帧模式刷新静帧与帧预览条
        self._update_segment_ui()
        self._update_track_ui()

        # 扫描已完成，直接应用结果（不再异步启动 loader）
        self._key_loader = loader
        self._on_keyframes(result["frames"])

    def _on_keyframes(self, frames: List[float]) -> None:
        self.keyframes = frames
        self._keyframes_ready = True
        # 时间轴只需有限个标记点；完整列表仍保留在 self.keyframes 供
        # 无损切割吸附与帧预览精确定位使用。长片（如上万点）全部绘制会
        # 让播放头每次移动都重画上万条线，直接拖垮界面。
        display = frames
        if len(frames) > 2000:
            step = (len(frames) - 1) / 1999.0
            display = [frames[int(round(i * step))] for i in range(2000)]
        self.timeline.canvas.keyframes = display
        self.timeline.canvas.update()
        # 扫描完成后无条件切到关键帧预览：即使正在播放，也要把此前逐帧模式
        # 的预览条换成真实关键帧。批量抽帧在后台线程进行，不阻塞播放。
        self._filmstrip_play_center = -1.0
        self._request_filmstrip()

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

    def _on_thumb_ready(self, seg_id: int, path: str) -> None:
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
            os.makedirs(output_dir, exist_ok=True)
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
        from ..core.ui_scale import metrics as get_metrics, rescale_widget_tree

        m = get_metrics()
        if m is None:
            apply_theme(QApplication.instance(), theme)
            return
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

        self.export_panel.setBusy(True)
        self.export_panel.setProgress(0, tr("准备导出…"))
        self.export_dialog.setBusy(True)
        self._taskbar.set_hwnd(int(self.winId()))
        self._taskbar.set_state(self._taskbar.TBPF_NORMAL)
        self._taskbar.set_value(0)
        self._worker = ExportWorker(
            settings, list(self.sources), list(self.segments), list(self.chapters),
            list(self.keyframes) if self._keyframes_ready else [], self,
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
    def retranslate(self) -> None:
        self.setWindowTitle(tr("CXVideoCutter - 无损视频剪辑"))
        self.toolbar.setWindowTitle(tr("主工具栏"))
        self.menu_file.setTitle(tr("文件(&F)"))
        self.menu_edit.setTitle(tr("编辑(&E)"))
        self.menu_settings.setTitle(tr("设置(&S)"))
        self.menu_help.setTitle(tr("帮助(&H)"))
        self.act_open.setText(tr("打开视频"))
        self.act_audio.setText(tr("添加外部音轨"))
        self.act_sub.setText(tr("添加外部字幕"))
        self.act_quit.setText(tr("退出"))
        self.act_add_seg.setText(tr("添加当前片段"))
        self.act_clear.setText(tr("清空所有片段"))
        self.act_settings.setText(tr("设置"))
        self.act_cache_cleanup.setText(tr("缓存清理"))
        self.act_log_cleanup.setText(tr("日志清理"))
        self.act_update.setText(tr("更新"))
        self.act_about.setText(tr("关于"))
        self.btn_open.setText(tr("打开视频"))
        self.btn_export_top.setText(tr("导出"))
        if not self.sources:
            self.file_label.setText(tr("未打开视频"))
        self._refresh_playback_icons()
        self.volume_slider.setToolTip(tr("音量"))
        self.label_seek.setText(tr("精确定位："))
        for label, text in zip(self._step_labels, (tr("逐帧:"), tr("1 秒:"), tr("30 秒:"))):
            label.setText(text)
        self.label_start.setText(tr("起点"))
        self.label_end.setText(tr("终点"))
        self.btn_set_in.setText(tr("设为起点 (I)"))
        self.btn_set_out.setText(tr("设为终点 (O)"))
        self.btn_add_seg.setText(tr("+ 添加片段"))
        self.timeline.setToolTip(
            tr("时间轴（单击定位，拖拽选择片段，Ctrl+滚轮或双指捏合缩放，双指滑动快进）")
        )
        self._refresh_filmstrip_button()
        self._refresh_timeline_buttons()
        self._act_play.setText(tr("播放/暂停"))
        self.segment_panel.retranslate()
        self.track_panel.retranslate()
        self.export_panel.retranslate()
        self.export_dialog.retranslate()
        self.timeline.canvas.update()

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

    def closeEvent(self, event) -> None:  # noqa: N802
        geometry = self.geometry()
        self.app_settings.set_window_geometry(
            f"{geometry.x()},{geometry.y()},{geometry.width()},{geometry.height()}"
        )
        self._taskbar.reset()
        self.player.stop()
        self._thumb_loader.stop()
        self._preview_loader.stop()
        self._filmstrip_loader.stop()
        if self._key_loader and self._key_loader.isRunning():
            self._key_loader.stop()
            self._key_loader.wait(2000)
        if self._worker and self._worker.isRunning():
            self._worker.cancel()
            self._worker.wait(3000)
        event.accept()
