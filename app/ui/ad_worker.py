"""广告起点后台检测线程（增量喂入、8 线程分片，支持协作式取消）。"""

from __future__ import annotations

import threading
import time
from typing import List, Optional, Sequence

from PySide6.QtCore import QThread, Signal

from ..core.ad_detect import AdStreamDetector
from ..core.logger import log_error, log_info


class AdDetectWorker(QThread):
    """边收关键帧边检测广告起点，输入结束后发射 finished_detect(list[float])。"""

    progress = Signal(int)
    finished_detect = Signal(list)
    failed = Signal(str)

    def __init__(
        self,
        path: str,
        width: int = 1920,
        height: int = 1080,
        parent=None,
    ):
        super().__init__(parent)
        self.path = path
        self.width = width
        self.height = height
        self._lock = threading.Lock()
        self._wake = threading.Event()
        self._pending: List[float] = []
        self._input_done = False
        self._stop = False
        self._detector: Optional[AdStreamDetector] = None
        self._proc_box: list = []

    def stop(self) -> None:
        with self._lock:
            self._stop = True
            self._wake.set()
        procs = list(self._proc_box)
        for proc in procs:
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass

    def feed(self, frames: Sequence[float]) -> None:
        """关键帧扫描产出的增量时间点（可按任意批次多次调用）。"""
        if not frames:
            return
        with self._lock:
            if self._stop or self._input_done:
                return
            self._pending.extend(float(t) for t in frames)
            self._wake.set()

    def finish(self) -> None:
        """通知关键帧输入已全部送达，worker 收尾并发射结果。"""
        with self._lock:
            self._input_done = True
            self._wake.set()

    def _cancelled(self) -> bool:
        with self._lock:
            return self._stop

    def run(self) -> None:
        log_info(f"[广告] 开始检测: {self.path}")
        started = time.monotonic()
        try:
            while True:
                self._wake.clear()
                with self._lock:
                    batch = self._pending
                    self._pending = []
                    done = self._input_done
                    stopped = self._stop
                if batch and not stopped:
                    if self._detector is None:
                        self._detector = AdStreamDetector(
                            self.path, self.width, self.height,
                            should_stop=self._cancelled,
                            progress_cb=lambda value: self.progress.emit(value),
                            proc_box=self._proc_box,
                        )
                    self._detector.feed(batch)
                if stopped:
                    return
                if done:
                    break
                self._wake.wait(0.05)
            starts = self._detector.finish() if self._detector is not None else []
        except Exception as exc:
            if not self._cancelled():
                log_error(f"[广告] 检测失败: {self.path} - {exc}")
                self.failed.emit(str(exc))
            return
        if not self._cancelled():
            log_info(f"[广告] 完成: {self.path} 总耗时 {time.monotonic() - started:.2f}s")
            self.finished_detect.emit(starts)
