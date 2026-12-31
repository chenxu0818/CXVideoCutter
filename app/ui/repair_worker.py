"""后台执行录制文件检测 / 修复，避免阻塞 UI。"""

from __future__ import annotations

import time
from typing import Optional

from PySide6.QtCore import QThread, Signal

from ..core.logger import log_error, log_info
from ..core.repair import (DetectResult, detect_issues, log_detect_result,
                           repair_video, suggested_output)


class RepairWorker(QThread):
    """mode='detect' 时发射 detected(result)；mode='repair' 时发射 repaired(path)。"""
    progress = Signal(int)
    detected = Signal(object)
    repaired = Signal(str)
    failed = Signal(str)

    def __init__(self, mode: str, path: str, result: Optional[DetectResult] = None,
                 output: Optional[str] = None, probe_data: Optional[dict] = None,
                 parent=None):
        super().__init__(parent)
        self.mode = mode
        self.path = path
        self.result = result
        self.output = output
        # 打开视频时已取得的 ffprobe 原始结果，避免体检重复探测
        self.probe_data = probe_data
        # 布尔属性读写在 GIL 下原子；取消检查已按 8192 包/块执行，无需每包加锁
        self._stop = False

    def stop(self) -> None:
        self._stop = True

    def _cancelled(self) -> bool:
        return self._stop

    def run(self) -> None:
        started = time.monotonic()
        tag = "体检" if self.mode == "detect" else "修复"
        target = self.output or suggested_output(self.path)
        if self.mode == "detect":
            log_info(f"[{tag}] 开始检测: {self.path}"
                     + ("（复用已探测媒体信息）" if self.probe_data else ""))
        elif self.mode == "repair":
            log_info(f"[{tag}] 开始修复: {self.path} -> {target}")
        try:
            if self.mode == "detect":
                result = detect_issues(
                    self.path,
                    progress_cb=lambda v: self.progress.emit(v),
                    should_stop=self._cancelled,
                    raw_json=self.probe_data,
                )
                elapsed = time.monotonic() - started
                if self._cancelled():
                    log_info(f"[{tag}] 检测已取消: {self.path} 耗时 {elapsed:.2f}s")
                    return
                log_info(f"[{tag}] 检测结束: {self.path} 耗时 {elapsed:.2f}s")
                log_detect_result(result, tag)
                self.detected.emit(result)
            elif self.mode == "repair":
                if self.result is None:
                    raise RuntimeError("repair worker missing detect result")
                output = repair_video(
                    self.path, self.result, self.output,
                    progress_cb=lambda v: self.progress.emit(v),
                    should_stop=self._cancelled,
                )
                elapsed = time.monotonic() - started
                if self._cancelled():
                    log_info(f"[{tag}] 修复已取消: {self.path} 耗时 {elapsed:.2f}s")
                    return
                log_info(f"[{tag}] 修复结束: {self.path} -> {output} 耗时 {elapsed:.2f}s")
                self.repaired.emit(output)
        except InterruptedError:
            log_info(f"[{tag}] 已取消: {self.path} 耗时 {time.monotonic() - started:.2f}s")
        except Exception as exc:
            if not self._cancelled():
                log_error(f"[{tag}] 失败: {self.path} - {exc} "
                          f"耗时 {time.monotonic() - started:.2f}s")
                # 必须通知模态进度弹窗退出，否则 dlg.exec() 永久卡死
                self.failed.emit(str(exc))
