"""录制文件体检、修复与打开视频（MainWindow 混入模块，v1.1.6 拆分）。"""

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

from ..core.ad_detect import cached_ad_starts
from ..core.exporter import ExportWorker, predicted_output_paths
from ..core.ffmpeg import (_load_keyframe_cache, format_time, probe_media,
                           probe_raw_json, probe_version)
from ..core.i18n import set_language, tr
from ..core.logger import cleanup_old_logs, log_error, log_info
from ..core.models import Chapter, MediaSource, Segment
from ..core.paths import native_path
from ..core.repair import (available_output, cached_detect_result,
                           log_detect_result, remap_keyframes_after_repair,
                           save_repaired_detect_cache)
from ..core.settings import AppSettings, default_output_dir
from ..core.taskbar_progress import TaskbarProgress
from ..core.theme import apply_theme, palette
from ..core.ui_scale import ui_px
from ..version import APP_VERSION_TAG
from .ad_worker import AdDetectWorker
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


class HealthMixin:
    VIDEO_EXTENSIONS = (".mp4", ".mkv", ".mov", ".avi", ".ts", ".flv", ".webm", ".m4v")

    AUDIO_EXTENSIONS = (".mp3", ".aac", ".m4a", ".flac", ".wav", ".ogg", ".opus", ".wma")

    SUBTITLE_EXTENSIONS = (".srt", ".ass", ".ssa", ".vtt")


    @staticmethod
    def _stop_and_wait(thread, timeout_ms: int = 5000) -> None:
        """请求停止并等待 QThread 真正退出，避免销毁仍运行的线程导致崩溃。"""
        if thread is None:
            return
        stop = getattr(thread, "stop", None)
        if callable(stop):
            stop()
        deadline = time.monotonic() + timeout_ms / 1000.0
        while thread.isRunning() and time.monotonic() < deadline:
            thread.wait(100)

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
        self._active_worker = worker
        try:
            worker.start()
            dlg.exec()
        finally:
            self._stop_and_wait(worker)
            self._active_worker = None
        if holder["error"] is not None:
            title = tr("检测失败") if getattr(worker, "mode", "") == "detect" else tr("修复失败")
            show_warning(self, title, str(holder["error"]) or tr("操作过程中出现错误"))
        return holder["done"], holder["error"] or holder["value"]


    def _check_and_repair_on_open(self, path: str, result=None,
                                  raw_json=None) -> tuple[str, bool]:
        """打开前体检；result 非 None 时复用已有体检结果（缓存命中）。

        raw_json 为打开视频时已取得的 ffprobe 原始结果，避免体检重复探测。
        用户确认修复则生成新文件并返回其路径。返回 (路径, 是否修复过)。
        """
        from .repair_worker import RepairWorker
        if result is None:
            dlg = RepairProgressDialog(os.path.basename(path), "detect", self)
            worker = RepairWorker("detect", path, probe_data=raw_json, parent=self)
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

        out = available_output(path)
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
        save_repaired_detect_cache(result, value2)
        remap_keyframes_after_repair(path, value2, result)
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
        out = available_output(path)
        dlg2 = RepairProgressDialog(os.path.basename(out), "repair", self)
        worker2 = RepairWorker("repair", path, result=result, output=out, parent=self)
        done2, value2 = self._run_repair_worker(worker2, dlg2, worker2.repaired)
        if not done2 or not isinstance(value2, str) or not os.path.isfile(value2):
            if not worker2._cancelled():
                show_warning(self, tr("修复失败"), str(value2 or tr("修复过程中出现错误")))
            return
        save_repaired_detect_cache(result, value2)
        remap_keyframes_after_repair(path, value2, result)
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
            raw_probe = probe_raw_json(path)
            source = probe_media(path, 0, raw_json=raw_probe)
            if not source.video_streams():
                raise RuntimeError(tr("文件中未找到可用轨道"))
        except Exception as exc:
            log_error(f"打开视频失败: {path} - {exc}")
            show_warning(self, tr("提示"), str(exc))
            return

        # 已有体检缓存则不再重复询问，直接用缓存结果进入修复提示；
        # 未缓存才询问是否需要体检（选「否」直接打开原文件）。
        cached = cached_detect_result(path)
        detect_result = cached
        if cached is not None:
            do_check = True
            log_info(f"体检缓存命中，跳过询问: {path} -> 问题数 {len(cached.issues)}")
            log_detect_result(cached, "体检缓存")
        else:
            do_check = ask_yes_no(
                self,
                tr("是否检测文件提示").format(name=os.path.basename(path)),
                tr("录制文件体检"),
                default_yes=True,
            )
            log_info(f"体检询问结果: {path} -> {'检测' if do_check else '跳过'}")
        if do_check:
            try:
                new_path, repaired = self._check_and_repair_on_open(
                    path, detect_result, raw_json=None if detect_result is not None else raw_probe)
            except Exception as exc:
                log_error(f"录制文件体检失败: {path} - {exc}")
                new_path, repaired = path, False
            if repaired:
                try:
                    source = probe_media(new_path, 0)
                    path = new_path
                except Exception as exc:
                    log_error(f"修复后文件读取失败，保持打开原文件: {new_path} - {exc}")
                    show_warning(self, tr("提示"), str(exc))

        # 先停掉上一次的扫描线程与广告线程
        if self._key_loader:
            self._stop_and_wait(self._key_loader)
        self._stop_and_wait(self._ad_worker)
        self._ad_worker = None

        # 统一门控：关键帧扫描按时间顺序增量产出，广告检测边收边判；
        # 两条流水线都结束才关闭进度弹窗，保证视频打开时标记条已就绪。
        ad_cached = cached_ad_starts(path)
        if ad_cached is not None:
            log_info(f"[广告] 缓存命中: {path} 起点数 {len(ad_cached)}")
        gate = {"keyframes_done": False, "ad_done": ad_cached is not None,
                "starts": list(ad_cached or []), "cancelled": False}
        key_started = time.monotonic()
        key_cache_hit = _load_keyframe_cache(path) is not None
        log_info(f"[关键帧] 开始扫描: {path} 缓存命中={key_cache_hit}")
        dlg = ScanProgressDialog(os.path.basename(path), self)
        dlg.set_stage(tr("正在扫描关键帧…") if ad_cached is not None
                      else tr("正在扫描关键帧并识别广告…"))
        loader = KeyframeLoader(path, source.duration, self)
        result: dict = {"frames": None}
        ad_worker: AdDetectWorker | None = None

        def _finish_gate() -> None:
            if gate["keyframes_done"] and gate["ad_done"] and not gate["cancelled"]:
                dlg.set_progress(100)
                dlg.accept()

        def on_progress(value: int) -> None:
            dlg.set_progress(min(90, int(value * 0.9)))

        def on_partial(delta: List[float]) -> None:
            if ad_worker is not None:
                ad_worker.feed(delta)

        def on_finished(frames: List[float]) -> None:
            result["frames"] = frames
            gate["keyframes_done"] = True
            if ad_worker is not None:
                if not gate["ad_done"]:
                    dlg.set_stage(tr("正在识别广告角标…"))
                    dlg.set_progress(90)
                ad_worker.finish()
            _finish_gate()

        def on_ad_done(starts: List[float]) -> None:
            gate["starts"] = list(starts)
            gate["ad_done"] = True
            _finish_gate()

        def on_ad_failed(message: str) -> None:
            log_info(f"[广告] 未启用: {path} - {message}")
            gate["starts"] = []
            gate["ad_done"] = True
            _finish_gate()

        def on_stopped() -> None:
            gate["cancelled"] = True
            loader.stop()
            if ad_worker is not None:
                ad_worker.stop()

        def on_scan_failed(message: str) -> None:
            log_error(f"[关键帧] {message}: {path}")
            gate["cancelled"] = True
            if ad_worker is not None:
                ad_worker.stop()
            show_warning(self, tr("提示"), message)
            dlg.reject()

        dlg.stopped.connect(on_stopped)
        dlg.rejected.connect(on_stopped)   # 点标题栏 X 关闭也算取消
        loader.progress.connect(on_progress)
        loader.keyframes_partial.connect(on_partial)
        loader.scan_failed.connect(on_scan_failed)
        loader.finished_load.connect(on_finished)
        if ad_cached is None:
            videos = source.video_streams()
            width = videos[0].width if videos and videos[0].width else 1920
            height = videos[0].height if videos and videos[0].height else 1080
            ad_worker = AdDetectWorker(path, width, height, self)
            ad_worker.finished_detect.connect(on_ad_done)
            ad_worker.failed.connect(on_ad_failed)
            self._ad_worker = ad_worker
            ad_worker.start()

        self._active_scan_loader = loader
        try:
            loader.start()
            dlg.exec()   # 模态，阻塞直到关键帧与广告都完成或用户点「停止」
        finally:
            self._stop_and_wait(loader)
            if ad_worker is not None:
                self._stop_and_wait(ad_worker, 5000)
            self._active_scan_loader = None
            self._ad_worker = None
        if result["frames"] is None or gate["cancelled"]:
            # 用户点了「停止」：取消两条流水线并放弃打开（界面保持打开前的状态）
            log_info(f"[关键帧] 扫描已取消: {path} 耗时 {time.monotonic() - key_started:.2f}s")
            log_info(f"取消打开视频: {path}")
            return
        log_info(f"[关键帧] 扫描结束: {path} 耗时 {time.monotonic() - key_started:.2f}s "
                 f"关键帧数 {len(result['frames'])} 缓存命中={key_cache_hit}")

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
        self.timeline.setAdMarkers(gate["starts"])
        self._on_keyframes(result["frames"])
