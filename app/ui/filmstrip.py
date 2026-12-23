"""视频预览下方的帧预览条：当前帧居中，左侧为前面的帧，右侧为后面的帧。

帧位数量根据控件当前宽度实时计算，窗口最大化时自动显示更多帧。
"""

from __future__ import annotations

import bisect
import hashlib
import os
import tempfile
from collections import OrderedDict
from typing import List, Optional, Tuple

from PySide6.QtCore import QMutex, QMutexLocker, Qt, QThread, Signal
from PySide6.QtGui import QPalette, QPixmap
from PySide6.QtWidgets import (
    QApplication, QFrame, QHBoxLayout, QLabel, QSizePolicy, QVBoxLayout, QWidget,
)

from ..core.cleanup import cache_subdir
from ..core.ui_scale import ui_px
from ..core.ffmpeg import (
    extract_frame, extract_frame_window, extract_frames_at,
    extract_keyframes_parallel, format_time,
)


CACHE_DIR = cache_subdir("frames")
CACHE_IMAGES = os.path.join(CACHE_DIR, "strip")
MIN_CELL_WIDTH = 108   # 单个帧位的最小宽度
MAX_CELLS = 21         # 上限，避免一次抽取过多帧拖慢界面
MAX_CACHE = 320        # 缓存帧数，逐帧来回移动时几乎不用重新解码
PREFETCH = 8           # 每次抽取时向前/向后多取几帧，连续逐帧时直接命中缓存


def _keyframe_times(keyframes: List[float], center: float, count: int,
                    duration: float) -> List[float]:
    """以最接近当前位置的关键帧为中心，向两侧展开 count 个关键帧。

    高亮的中心格（下标 count // 2）始终是离当前时间最近的关键帧；靠近
    开头/结尾时不足的格子用 -1 留空，不强行把窗口推到边界。
    """
    if not keyframes:
        return [-1.0] * count
    half = count // 2
    idx = bisect.bisect_left(keyframes, center - 1e-6)
    neighbours = [i for i in (idx - 1, idx) if 0 <= i < len(keyframes)]
    if neighbours:
        mid = min(neighbours, key=lambda i: abs(keyframes[i] - center))
    else:
        mid = 0
    start = mid - half
    times: List[float] = []
    for k in range(count):
        pos = start + k
        if 0 <= pos < len(keyframes):
            t = keyframes[pos]
            if duration > 0 and t >= duration - 1e-6:
                times.append(-1.0)
            else:
                times.append(t)
        else:
            times.append(-1.0)
    return times


class FilmstripLoader(QThread):
    """后台抽取当前帧前后的画面。

    优化点：
    1. 连续缺失的帧用一次 ffmpeg 进程批量抽取，避免 N 次进程启动。
    2. 已抽过的帧按 (文件, 时间点) 缓存；逐帧移动时绝大多数帧直接命中缓存。
    3. 新请求覆盖未完成的旧请求。
    """

    frames_ready = Signal(int, list)  # request id, [(time, path), ...]

    def __init__(self, parent=None):
        super().__init__(parent)
        self._mutex = QMutex()
        self._pending = None
        self._req_id = 0
        self._stop = False
        self._cache: "OrderedDict[str, str]" = OrderedDict()
        self._proc_box: list = []

    def request(
        self, video_path: str, center: float, step: float,
        duration: float = 0.0, count: int = 7,
        keyframes: Optional[List[float]] = None,
    ) -> None:
        with QMutexLocker(self._mutex):
            self._req_id += 1
            self._pending = (
                self._req_id,
                video_path,
                max(0.0, float(center)),
                max(0.0001, float(step)),
                max(0.0, float(duration)),
                max(1, int(count)),
                list(keyframes) if keyframes else [],
            )
        if not self.isRunning():
            self.start()

    def stop(self) -> None:
        self._stop = True
        # 立即 kill 正在运行的 ffmpeg 子进程；只设标志会让线程阻塞在
        # subprocess 上最多 60 秒，closeEvent 时导致界面"卡死自动关闭"。
        with QMutexLocker(self._mutex):
            procs = list(self._proc_box)
        for proc in procs:
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass

    # ------------------------------------------------------------------
    # 帧缓存
    # ------------------------------------------------------------------
    @staticmethod
    def _key(video: str, t: float, step: float) -> str:
        # 以时间（微秒）为键：逐帧模式对齐到帧边界，关键帧模式直接用
        # ffprobe 给出的时间戳，两种方式都不会因浮点误差重复缓存。
        return f"{video}|{int(round(t * 1000000))}"

    @classmethod
    def _image_path(cls, video: str, t: float, step: float) -> str:
        digest = hashlib.md5(cls._key(video, t, step).encode("utf-8")).hexdigest()[:16]
        return os.path.join(CACHE_IMAGES, f"{digest}.jpg")

    def _cached(self, video: str, t: float, step: float) -> str:
        key = self._key(video, t, step)
        path = self._cache.get(key)
        if path and os.path.isfile(path):
            self._cache.move_to_end(key)
            return path
        if path:
            self._cache.pop(key, None)
        # 内存未命中但磁盘缓存仍在（例如刚打开/缓存未淘汰）：直接复用。
        disk = self._image_path(video, t, step)
        if os.path.isfile(disk):
            self._cache[key] = disk
            self._cache.move_to_end(key)
            return disk
        return ""

    def cached_path(self, video: str, t: float) -> str:
        """返回任意时间点已缓存的缩略图路径（内存或磁盘），未命中返回空。

        供主画面定位时快速取图：回到已看过的时间点可立即显示，不必等
        ffmpeg 重新抽帧。step 不影响缓存键，这里传 0 即可。
        """
        return self._cached(video, t, 0.0)

    def _store(self, video: str, t: float, step: float, src: str) -> str:
        if not src or not os.path.isfile(src):
            return ""
        dst = self._image_path(video, t, step)
        if os.path.isfile(dst) and os.path.getsize(dst) > 0:
            # 目标缓存已存在且有效：QPixmap 可能正持有它的句柄，此时
            # os.replace/覆盖写都会失败，直接复用即可，不能返回空让格子变白。
            try:
                os.remove(src)
            except OSError:
                pass
        else:
            try:
                if os.path.abspath(src) != os.path.abspath(dst):
                    os.replace(src, dst)
            except OSError:
                try:
                    with open(src, "rb") as f_in, open(dst, "wb") as f_out:
                        f_out.write(f_in.read())
                except OSError:
                    return ""
        key = self._key(video, t, step)
        self._cache[key] = dst
        self._cache.move_to_end(key)
        while len(self._cache) > MAX_CACHE:
            _, old = self._cache.popitem(last=False)
            try:
                os.remove(old)
            except OSError:
                pass
        return dst

    # ------------------------------------------------------------------
    def run(self) -> None:
        try:
            os.makedirs(CACHE_IMAGES, exist_ok=True)
        except OSError:
            pass
        while not self._stop:
            with QMutexLocker(self._mutex):
                item = self._pending
                self._pending = None
            if item is None:
                self.msleep(15)
                continue

            rid, video, center, step, duration, count, keyframes = item
            half = count // 2
            if keyframes:
                # 关键帧模式：每格对应源视频的一个真实关键帧，时间戳直接显示
                # ffprobe 给出的值，便于按无损切割边界选点。
                times = _keyframe_times(keyframes, center, count, duration)
            else:
                times = [center + (i - half) * step for i in range(count)]
            results: List[Tuple[float, str]] = [(t, "") for t in times]

            if keyframes:
                # 单进程批量抽取：未命中的格子一次 ffmpeg 搞定，避免
                # 9~21 个进程同时解码 12GB 文件把界面拖死。
                pending_idx: List[int] = []
                for i, t in enumerate(times):
                    if t < 0:
                        continue
                    cached = self._cached(video, t, step)
                    if cached:
                        results[i] = (t, cached)
                    else:
                        pending_idx.append(i)
                if pending_idx:
                    # 并行逐帧精确定位：每格时间点互不连续，无法一次连续解码；
                    # 单进程多输入约 1.4s，并行单帧约 0.4s 且画面逐帧一致。
                    batch_times = [times[i] for i in pending_idx]
                    generated = extract_keyframes_parallel(
                        video, batch_times, CACHE_DIR, f"kf_{rid}", 240,
                        should_stop=lambda: self._stop, proc_box=self._proc_box,
                    )
                    for i, src in zip(pending_idx, generated):
                        if src:
                            results[i] = (times[i], self._store(video, times[i], step, src))
                            try:
                                os.remove(src)
                            except OSError:
                                pass
                with QMutexLocker(self._mutex):
                    aborted = self._pending is not None
                if not aborted and not self._stop:
                    self.frames_ready.emit(rid, results)
                continue

            # 先命中缓存，再把连续缺失的格子合并成区间批量抽取
            missing: List[int] = []
            runs: List[List[int]] = []
            for i, t in enumerate(times):
                if t < 0 or (duration > 0 and t >= duration - 0.0001):
                    continue
                cached = self._cached(video, t, step)
                if cached:
                    results[i] = (t, cached)
                    if missing:
                        runs.append(missing)
                        missing = []
                else:
                    missing.append(i)
            if missing:
                runs.append(missing)

            aborted = False
            for run in runs:
                with QMutexLocker(self._mutex):
                    if self._pending is not None:
                        aborted = True
                        break

                start_t = times[run[0]]
                extract_count = len(run)
                # 窗口边缘额外预取，连续逐帧/小幅移动时后续请求直接命中缓存
                if run[-1] >= count - 1 and duration > 0:
                    extra = min(PREFETCH, max(0, int((duration - times[-1]) / step) - 1))
                    extract_count += extra
                if run[0] <= 0:
                    back = min(PREFETCH, int(start_t / step))
                    if back > 0:
                        start_t -= back * step
                        extract_count += back

                prefix = f"win_{rid}_{run[0]}"
                files = extract_frame_window(
                    video, start_t, extract_count, CACHE_DIR, prefix, 240
                )
                if len(files) < len(run):
                    aborted = True
                    break
                for j, src in enumerate(files):
                    self._store(video, start_t + j * step, step, src)
                for idx in run:
                    path = self._cached(video, times[idx], step)
                    results[idx] = (times[idx], path)

            if not aborted:
                self.frames_ready.emit(rid, results)


class _FilmCell(QFrame):
    clicked = Signal()

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setObjectName("filmCell")
        self.setCursor(Qt.CursorShape.PointingHandCursor)
        self.time = -1.0
        self._pixmap = QPixmap()

        layout = QVBoxLayout(self)
        layout.setContentsMargins(2, 2, 2, 2)
        layout.setSpacing(1)

        self.thumb = QLabel()
        self.thumb.setAlignment(Qt.AlignmentFlag.AlignCenter)
        self.thumb.setFixedHeight(ui_px(60))
        layout.addWidget(self.thumb)

        self.label = QLabel("-")
        self.label.setAlignment(Qt.AlignmentFlag.AlignCenter)
        layout.addWidget(self.label)
        self.setHighlight(False)

    def setPixmap(self, path: str) -> None:  # noqa: N802
        pix = QPixmap(path)
        self._pixmap = pix if not pix.isNull() else QPixmap()
        if self._pixmap.isNull():
            self.thumb.clear()
        else:
            self.thumb.setPixmap(self._pixmap.scaled(
                self.thumb.size(), Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            ))

    def clearPixmap(self) -> None:  # noqa: N802
        self._pixmap = QPixmap()
        self.thumb.clear()

    def setHighlight(self, on: bool) -> None:  # noqa: N802
        if on:
            color = QApplication.palette().color(QPalette.ColorRole.Highlight).name()
            self.setStyleSheet(
                f"QFrame#filmCell {{ border: 2px solid {color}; border-radius: 4px; }}"
            )
        else:
            self.setStyleSheet(
                "QFrame#filmCell { border: 1px solid transparent; border-radius: 4px; }"
            )

    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        if not self._pixmap.isNull():
            self.thumb.setPixmap(self._pixmap.scaled(
                self.thumb.size(), Qt.AspectRatioMode.KeepAspectRatio,
                Qt.TransformationMode.SmoothTransformation,
            ))

    def mousePressEvent(self, event) -> None:  # noqa: N802
        if self.time >= 0:
            self.clicked.emit()
        super().mousePressEvent(event)


class FilmstripWidget(QWidget):
    """一排帧缩略图；数量随宽度变化，点击任意帧可定位到该时间点。"""

    frameClicked = Signal(float)
    countChanged = Signal(int)

    def __init__(self, parent=None):
        super().__init__(parent)
        self.count = 0
        self._cells: List[_FilmCell] = []
        self._toggle: QWidget | None = None
        self._collapsed = False
        self._root = QHBoxLayout(self)
        # 右侧预留折叠按钮的位置，按钮直接叠在帧区域右上角，不单开一行
        self._root.setContentsMargins(4, 2, ui_px(38), 2)
        self._root.setSpacing(4)
        self.setFixedHeight(ui_px(98))
        self.setSizePolicy(QSizePolicy.Policy.Expanding, QSizePolicy.Policy.Fixed)

    # ------------------------------------------------------------------
    # 折叠按钮（叠在右上角）
    # ------------------------------------------------------------------
    def set_toggle_button(self, button: QWidget) -> None:
        self._toggle = button
        button.setParent(self)
        button.show()
        self._place_toggle()

    def _place_toggle(self) -> None:
        if self._toggle is None:
            return
        x = max(0, self.width() - self._toggle.width() - ui_px(6))
        self._toggle.move(x, ui_px(2))
        self._toggle.raise_()

    def setCollapsed(self, collapsed: bool) -> None:  # noqa: N802
        """收起时只保留按钮所在的一窄条，视频区自动填充其余高度。"""
        self._collapsed = bool(collapsed)
        self.setFixedHeight(ui_px(26) if self._collapsed else ui_px(98))
        for cell in self._cells:
            cell.setVisible(not self._collapsed)
        self._place_toggle()

    # ------------------------------------------------------------------
    # 自适应数量
    # ------------------------------------------------------------------
    def resizeEvent(self, event) -> None:  # noqa: N802
        super().resizeEvent(event)
        self._ensure_count()
        self._place_toggle()

    def _ensure_count(self) -> None:
        width = max(0, self.contentsRect().width())
        count = width // MIN_CELL_WIDTH
        count = max(3, min(MAX_CELLS, int(count)))
        if count % 2 == 0:       # 必须保留唯一的正中间帧
            count -= 1
        if count != self.count:
            self._build_cells(count)
            self.countChanged.emit(count)

    def _build_cells(self, count: int) -> None:
        while self._root.count():
            item = self._root.takeAt(0)
            widget = item.widget()
            if widget is not None:
                widget.deleteLater()
        self._cells.clear()
        for i in range(count):
            cell = _FilmCell(self)
            cell.setVisible(not self._collapsed)
            cell.clicked.connect(lambda _checked=False, idx=i: self._on_cell_clicked(idx))
            self._root.addWidget(cell, 1)
            self._cells.append(cell)
        self.count = count

    def _on_cell_clicked(self, index: int) -> None:
        if 0 <= index < len(self._cells) and self._cells[index].time >= 0:
            self.frameClicked.emit(self._cells[index].time)

    def pixmap_for_time(self, t: float) -> QPixmap:
        """返回指定时间帧的已缓存图片（用于点击后立即刷新主画面）。"""
        for cell in self._cells:
            if abs(cell.time - t) < 0.0001:
                return QPixmap(cell._pixmap)
        return QPixmap()

    # ------------------------------------------------------------------
    def set_frames(self, frames: List[Tuple[float, str]]) -> None:  # noqa: N802
        half = self.count // 2
        for idx, (t, path) in enumerate(frames[:self.count]):
            cell = self._cells[idx]
            cell.time = t
            if path and os.path.isfile(path):
                cell.setPixmap(path)
            else:
                cell.clearPixmap()
            cell.label.setText(format_time(t) if t >= 0 else "-")
            cell.setHighlight(idx == half)
        for cell in self._cells[len(frames):]:
            cell.time = -1.0
            cell.clearPixmap()
            cell.label.setText("-")
            cell.setHighlight(False)

    def clear(self) -> None:
        for cell in self._cells:
            cell.time = -1.0
            cell.clearPixmap()
            cell.label.setText("-")
            cell.setHighlight(False)
