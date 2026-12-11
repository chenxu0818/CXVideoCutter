"""后台执行录制文件检测 / 修复，避免阻塞 UI。"""

from __future__ import annotations

from typing import Optional

from PySide6.QtCore import QMutex, QMutexLocker, QThread, Signal

from ..core.repair import DetectResult, detect_issues, repair_video


class RepairWorker(QThread):
    """mode='detect' 时发射 detected(result)；mode='repair' 时发射 repaired(path)。"""
    progress = Signal(int)
    detected = Signal(object)
    repaired = Signal(str)
    failed = Signal(str)

    def __init__(self, mode: str, path: str, result: Optional[DetectResult] = None,
                 output: Optional[str] = None, parent=None):
        super().__init__(parent)
        self.mode = mode
        self.path = path
        self.result = result
        self.output = output
        self._mutex = QMutex()
        self._stop = False

    def stop(self) -> None:
        with QMutexLocker(self._mutex):
            self._stop = True

    def _cancelled(self) -> bool:
        with QMutexLocker(self._mutex):
            return self._stop

    def run(self) -> None:
        try:
            if self.mode == "detect":
                result = detect_issues(
                    self.path,
                    progress_cb=lambda v: self.progress.emit(v),
                    should_stop=self._cancelled,
                )
                if not self._cancelled():
                    self.detected.emit(result)
            elif self.mode == "repair":
                if self.result is None:
                    raise RuntimeError("repair worker missing detect result")
                output = repair_video(
                    self.path, self.result, self.output,
                    progress_cb=lambda v: self.progress.emit(v),
                    should_stop=self._cancelled,
                )
                if not self._cancelled():
                    self.repaired.emit(output)
        except InterruptedError:
            pass
        except Exception as exc:
            if not self._cancelled():
                self.failed.emit(str(exc))
