"""导出任务：无损剪辑、合并、剪辑并合并、轨道与章节处理。"""

from __future__ import annotations

import bisect
import os
import re
from concurrent.futures import ThreadPoolExecutor, as_completed
from fractions import Fraction
import shutil
import subprocess
import sys
import tempfile
import threading
from datetime import datetime
from typing import Callable, List, Optional

from PySide6.QtCore import QThread, Signal

from .cleanup import cache_subdir
from .ffmpeg import (
    FFMPEG, format_time, get_keyframes, probe_duration, probe_video_duration,
    probe_video_span,
)
from .i18n import tr
from .logger import log_error, log_info
from .models import Chapter, ExportSettings, MediaSource, Segment, StreamInfo
from .paths import ffconcat_path, native_path


NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

# _run_ffmpeg 用这两个标记向 ExportWorker 区分「取消成功 / 取消失败」
CANCEL_OK = "__CXVC_CANCEL_OK__"
CANCEL_FAIL_PREFIX = "__CXVC_CANCEL_FAIL__:"

# 多段导出并发上限：默认 2，可用环境变量 CXVC_EXPORT_WORKERS 覆盖（1~4）。
# 过高的并发会让多个 ffmpeg 争抢磁盘与 CPU，反而拖慢无损复制。
DEFAULT_EXPORT_WORKERS = 2
MAX_EXPORT_WORKERS = 4


def export_workers(override: int | None = None) -> int:
    """返回实际并发 worker 数（1 表示串行）。"""
    raw = override
    if raw is None:
        raw = getattr(sys, "CXVC_EXPORT_WORKERS", None)
    if raw is None:
        raw = os.environ.get("CXVC_EXPORT_WORKERS", DEFAULT_EXPORT_WORKERS)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        value = DEFAULT_EXPORT_WORKERS
    return max(1, min(MAX_EXPORT_WORKERS, value))


def _kill_process_tree(proc: subprocess.Popen) -> tuple[bool, str]:
    """彻底结束 ffmpeg 进程树，返回 (是否成功, 失败原因)。

    ffmpeg 可能是 chocolatey shim 或带子进程启动器，单用 proc.terminate()
    只杀掉外层 shim，真正的 ffmpeg.exe 仍在后台吃 CPU。Windows 下用
    taskkill /T /F 连子进程一起结束。
    """
    if proc.poll() is not None:
        return True, ""
    kill_error = ""
    try:
        if os.name == "nt":
            result = subprocess.run(
                ["taskkill", "/PID", str(proc.pid), "/T", "/F"],
                stdout=subprocess.PIPE, stderr=subprocess.PIPE,
                creationflags=NO_WINDOW, timeout=10,
            )
            if result.returncode != 0:
                kill_error = (result.stderr or result.stdout or b"").decode(
                    "utf-8", errors="replace"
                ).strip() or f"taskkill 退出码 {result.returncode}"
        else:
            proc.terminate()
    except (OSError, subprocess.SubprocessError) as exc:
        kill_error = str(exc)
    # 进程确实退出才算取消成功：taskkill 有时因竞态返回非 0，但进程已终止
    try:
        proc.wait(timeout=5)
        return True, ""
    except subprocess.TimeoutExpired:
        pass
    try:
        proc.kill()
    except OSError as exc:
        kill_error = kill_error or str(exc)
    try:
        proc.wait(timeout=3)
        return True, ""
    except subprocess.TimeoutExpired:
        return False, kill_error or "ffmpeg 进程在强制结束后仍未退出"


def _run_ffmpeg(
    cmd: List[str],
    duration: float,
    progress_cb: Optional[Callable[[float], None]] = None,
    cancel_event: Optional[threading.Event] = None,
    context: str = "ffmpeg",
) -> tuple[bool, str]:
    """执行 ffmpeg，解析 -progress 输出，返回 (成功, 错误信息)。

    关键：stderr 必须在独立线程中实时排空。此前只在 stdout 读完后才读取
    stderr，当 ffmpeg 输出较多错误/警告时 stderr 管道缓冲区被写满，ffmpeg
    阻塞等待，stdout 也 No longer 输出，导致导出永久卡在 0%。
    """
    log_info(f"[{context}] 启动命令: {' '.join(cmd)}")
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", creationflags=NO_WINDOW,
        )
    except OSError as exc:
        log_error(f"[{context}] 无法启动 ffmpeg: {exc}")
        return False, str(exc)

    # 独立线程实时收集 stderr，避免管道缓冲写满造成死锁
    stderr_lines: List[str] = []

    def _drain_stderr() -> None:
        try:
            assert proc.stderr is not None
            for raw in proc.stderr:
                line = raw.rstrip()
                if line:
                    stderr_lines.append(line)
                    log_info(f"[{context}] stderr: {line}")
        except Exception:
            pass

    stderr_thread = threading.Thread(target=_drain_stderr, daemon=True)
    stderr_thread.start()

    # 看门狗：独立于 stdout 轮询取消标志，一旦取消立刻杀掉整棵进程树。
    # 之前只在读到 stdout 行时才检查，ffmpeg 不输出进度时取消会迟迟不生效。
    cancelled = threading.Event()
    cancel_result: dict[str, str] = {}

    def _watch_cancel() -> None:
        while proc.poll() is None and not cancelled.is_set():
            if cancel_event is not None and cancel_event.wait(0.05):
                cancelled.set()
                ok, reason = _kill_process_tree(proc)
                cancel_result["ok"] = "1" if ok else "0"
                cancel_result["reason"] = reason
                return

    watcher = threading.Thread(target=_watch_cancel, daemon=True)
    if cancel_event is not None:
        watcher.start()

    last_frac = 0.0
    assert proc.stdout is not None
    for line in proc.stdout:
        if cancelled.is_set():
            break
        line = line.strip()
        if not line:
            continue
        frac = None
        if line.startswith("out_time_ms="):
            try:
                frac = int(line.split("=", 1)[1]) / 1_000_000.0 / max(duration, 0.001)
            except ValueError:
                frac = None
        elif line.startswith("out_time="):
            text = line.split("=", 1)[1]
            try:
                parts = text.split(":")
                secs = int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
                frac = secs / max(duration, 0.001)
            except (ValueError, IndexError):
                frac = None
        if frac is not None:
            frac = max(last_frac, min(1.0, frac))
            last_frac = frac
            if progress_cb:
                progress_cb(frac)

    cancelled.set()          # 结束看门狗
    code = proc.wait()
    stderr_thread.join(timeout=3)
    if cancel_event is not None and cancel_event.is_set():
        # taskkill 失败（例如权限不足）时，明确回报取消失败及原因
        if cancel_result.get("ok") == "0":
            reason = cancel_result.get("reason", "无法终止 ffmpeg 进程")
            log_error(f"[{context}] 取消失败: {reason}")
            return False, CANCEL_FAIL_PREFIX + reason
        log_info(f"[{context}] 用户取消成功")
        return False, CANCEL_OK
    if code != 0:
        tail = "\n".join(stderr_lines[-12:])
        log_error(f"[{context}] ffmpeg 失败，退出码 {code}: {tail}")
        return False, tail or f"ffmpeg 退出码 {code}"
    log_info(f"[{context}] 完成")
    if progress_cb:
        progress_cb(1.0)
    return True, ""


def _concat_line(path: str) -> str:
    # 用跨平台清单转义：Windows 转 /，macOS 保留 POSIX 路径
    return f"file '{ffconcat_path(path)}'\n"


def _target_ext_value(settings: ExportSettings, main: MediaSource) -> str:
    if settings.container == "mkv":
        return "mkv"
    if settings.container == "mp4":
        return "mp4"
    return main.ext or "mp4"


def output_target(
    settings: ExportSettings, main: MediaSource, stamp: str | None = None
) -> tuple[str, str, str]:
    """返回 (输出目录, 主文件名, 扩展名)，供实际导出与覆盖预检共用。"""
    stamp = stamp or datetime.now().strftime("%Y%m%d_%H%M%S")
    stem = os.path.splitext(os.path.basename(main.path))[0]
    output_file = native_path((settings.output_file or "").strip())
    if output_file:
        out_dir = (native_path(os.path.dirname(output_file))
                   or native_path(settings.output_dir))
        out_stem = os.path.splitext(os.path.basename(output_file))[0] or f"{stem}_{stamp}"
    else:
        out_dir = native_path(settings.output_dir)
        out_stem = f"{stem}_{stamp}"
    return out_dir, out_stem, _target_ext_value(settings, main)


def segment_output_name(out_stem: str, index: int, ext: str) -> str:
    """分段导出文件名后缀走 i18n：中文 _片段01，英文 _part01。"""
    return f"{out_stem}_{tr('片段')}{index:02d}.{ext}"


def predicted_output_paths(
    settings: ExportSettings, main: MediaSource, segments: List[Segment],
    stamp: str | None = None,
) -> List[str]:
    """预测本次导出将写入的所有最终文件路径（用于覆盖前确认）。

    stamp 必须与真正传给 ExportWorker 的时间戳一致，否则预检在 :59、worker
    在下一秒启动时预检路径与实际写入路径不同，覆盖确认形同虚设。
    """
    out_dir, out_stem, ext = output_target(settings, main, stamp)
    if settings.mode == "merge":
        return [os.path.join(out_dir, f"{out_stem}.{ext}")]
    return [os.path.join(out_dir, segment_output_name(out_stem, i + 1, ext))
            for i in range(len(segments))]


def inputs_overlap_outputs(paths: List[str], sources: List[MediaSource]) -> bool:
    """检查计划输出是否与任一输入源文件指向同一文件（防止边读边写损坏源文件）。"""
    inputs = {os.path.normcase(os.path.abspath(s.path)) for s in sources}
    for path in paths:
        if os.path.normcase(os.path.abspath(path)) in inputs:
            return True
        if os.path.isfile(path):
            for src in sources:
                try:
                    if os.path.samefile(path, src.path):
                        return True
                except OSError:
                    pass
    return False


def _copy_trailing_trim(source: MediaSource) -> float:
    """流复制片段尾部多扣一帧，避免带入无法解码的悬空 B 帧。

    有 B 帧的源在 -c copy 时，ffmpeg 会按解码顺序多写入一个显示时间超出
    片段结尾的 B 帧；其参考帧不在片段内，播放器在拼接点会短暂停顿。
    """
    fps = 25.0
    streams = source.video_streams()
    if streams:
        try:
            fps = float(Fraction(streams[0].r_frame_rate or "25/1"))
        except (ValueError, ZeroDivisionError):
            fps = 25.0
    if fps <= 0 or fps > 1000:
        fps = 25.0
    return min(0.2, max(0.02, 1.0 / fps))


def _nearest_keyframe(keyframes: List[float], t: float) -> float | None:
    """返回离 t 最近的关键帧时间点；列表为空返回 None。"""
    if not keyframes:
        return None
    idx = bisect.bisect_left(keyframes, t)
    candidates = [keyframes[i] for i in (idx - 1, idx) if 0 <= i < len(keyframes)]
    return min(candidates, key=lambda value: abs(value - t)) if candidates else None


def _align_segment(seg: Segment, keyframes: List[float]) -> Segment:
    """无损合并时把片段边界对齐到最近关键帧。

    -ss 配合 -c copy 只能从关键帧开始复制，若边界落在 GOP 中间，片段会
    带入额外前置画面、音频与视频起点错位，拼接处就会出现跳帧/卡顿。
    这里把首尾都移到最近关键帧，使每段都是完整 GOP，音频也从同一时刻
    开始复制；相邻片段共用同一个边界，拼接后时间轴连续。
    """
    start = _nearest_keyframe(keyframes, seg.start)
    end = _nearest_keyframe(keyframes, seg.end)
    if start is None or end is None or end - start < 0.05:
        return seg
    return Segment(start=start, end=end, id=seg.id)


def remap_chapters(
    chapters: List[Chapter],
    segments: List[Segment],
    durations: List[float] | None = None,
) -> List[Chapter]:
    """把原始时间轴上的章节映射到“合并后”的时间轴。

    durations 为每段实际写入的时长（探测得到/扣除尾部悬空 B 帧后）；
    无损合并时片段边界会吸附到最近关键帧、尾部还会多扣一帧，直接用
    segment.duration 累加会让章节结束时间与重映射整体偏移。
    """
    result: List[Chapter] = []
    elapsed = 0.0
    for idx, seg in enumerate(segments):
        for ch in chapters:
            if seg.start <= ch.time < seg.end:
                result.append(Chapter(elapsed + (ch.time - seg.start), ch.title))
        if durations is not None and idx < len(durations) and durations[idx] > 0:
            elapsed += durations[idx]
        else:
            elapsed += seg.duration
    result.sort(key=lambda c: c.time)
    return result


def write_ffmetadata(
    path: str,
    chapters: List[Chapter],
    offset: float = 0.0,
    limit: float = 0.0,
) -> bool:
    """生成章节元数据文件。时间均相对于 offset。"""
    valid = []
    for ch in chapters:
        rel = ch.time - offset
        if rel < 0 or (limit > 0 and rel >= limit - 0.001):
            continue
        valid.append((rel, ch.title))
    if not valid:
        return False

    lines = [";FFMETADATA1\n"]
    for i, (rel, title) in enumerate(valid):
        start_ms = int(round(rel * 1000))
        if i + 1 < len(valid):
            end_ms = int(round(valid[i + 1][0] * 1000))
        else:
            end_ms = int(round(limit * 1000)) if limit > 0 else start_ms + 1000
        if end_ms <= start_ms:
            end_ms = start_ms + 1000
        lines.append("[CHAPTER]\n")
        lines.append("TIMEBASE=1/1000\n")
        lines.append(f"START={start_ms}\n")
        lines.append(f"END={end_ms}\n")
        lines.append(f"title={title or tr('章节 {n}').format(n=i + 1)}\n")
    try:
        with open(path, "w", encoding="utf-8") as f:
            f.writelines(lines)
        return True
    except OSError:
        return False


class ExportWorker(QThread):
    """后台导出线程。"""

    progress = Signal(int, str)        # 百分比、状态文字
    succeeded = Signal(list)           # 输出文件路径列表
    failed = Signal(str)
    cancelled = Signal(bool, str)      # 是否取消成功、失败原因

    def __init__(
        self,
        settings: ExportSettings,
        sources: List[MediaSource],     # sources[0] 为主视频
        segments: List[Segment],
        chapters: List[Chapter],
        keyframes: List[float] | None = None,
        parent=None,
        stamp: str | None = None,
    ):
        super().__init__(parent)
        self.settings = settings
        self.sources = sources
        self.segments = segments
        self.chapters = chapters
        self.keyframes = list(keyframes or [])
        self.cancel_event = threading.Event()
        # 由 UI 覆盖预检时固定并传入，保证预检路径与实际写入路径完全一致
        self.stamp = stamp

    def cancel(self) -> None:
        self.cancel_event.set()

    def _emit(self, percent: int, message: str) -> None:
        self.progress.emit(max(0, min(100, int(percent))), message)

    def _handle_cancel_result(self, err: str) -> bool:
        """若 err 是取消标记，则发出 cancelled 信号并返回 True。"""
        if err == CANCEL_OK:
            self.cancelled.emit(True, "")
            return True
        if err.startswith(CANCEL_FAIL_PREFIX):
            self.cancelled.emit(False, err[len(CANCEL_FAIL_PREFIX):])
            return True
        return False

    # ------------------------------------------------------------------
    def run(self) -> None:
        temp_dir = ""
        log_info("=== 开始导出任务 ===")
        log_info(f"模式={self.settings.mode} 分辨率={self.settings.resolution} "
                 f"容器={self.settings.container} 输出文件={self.settings.output_file} "
                 f"输出目录={self.settings.output_dir} "
                 f"片段数={len(self.segments)} 章节数={len(self.chapters)}")
        try:
            if not self.sources:
                raise RuntimeError(tr("请先打开一个视频文件"))
            if not self.segments:
                raise RuntimeError(tr("请至少选择一个视频片段"))

            main = self.sources[0]
            ext = self._target_ext(main)
            height = ExportSettings.RESOLUTION_HEIGHTS.get(self.settings.resolution, 0)
            enabled = [s for src in self.sources for s in src.streams if s.enabled]
            if not enabled:
                raise RuntimeError(tr("请至少勾选一条需要导出的轨道"))
            log_info(f"主视频={main.path} 时长={main.duration:.3f}s 扩展名={ext} "
                     f"重编码高度={height} 启用轨道数={len(enabled)}")

            temp_dir = tempfile.mkdtemp(prefix="export_", dir=cache_subdir("tmp"))
            merge = self.settings.mode == "merge"

            # 无损合并：-c copy 只能从关键帧开始复制，片段边界落在 GOP 中间
            # 会造成前置画面混入、音频与视频起点错位，拼接处出现卡顿。
            # 把边界吸附到最近关键帧，保证每段都是完整 GOP。
            segment_list = list(self.segments)
            if merge and height <= 0:
                keyframes = list(self.keyframes) or get_keyframes(main.path)
                if keyframes:
                    aligned: List[Segment] = []
                    for seg in segment_list:
                        fixed = _align_segment(seg, keyframes)
                        if (abs(fixed.start - seg.start) > 1e-6
                                or abs(fixed.end - seg.end) > 1e-6):
                            log_info(
                                f"片段无损边界对齐: {seg.start:.3f}~{seg.end:.3f}"
                                f" -> {fixed.start:.3f}~{fixed.end:.3f}"
                            )
                        aligned.append(fixed)
                    segment_list = aligned

            total = len(segment_list) + (1 if merge else 0)
            outputs: List[str] = []
            concat_lines: List[str] = []

            # 优先使用 UI 覆盖预检时固定的时间戳，避免跨秒导致预检路径与实际写入路径不一致
            stamp = self.stamp or datetime.now().strftime("%Y%m%d_%H%M%S")
            out_dir, out_stem, _ = output_target(self.settings, main, stamp)
            planned = predicted_output_paths(self.settings, main, self.segments, stamp=stamp)
            if inputs_overlap_outputs(planned, self.sources):
                raise RuntimeError(tr("输出与输入相同"))
            log_info(f"导出时间戳={stamp}")
            if out_dir:
                os.makedirs(out_dir, exist_ok=True)

            self._emit(0, tr("正在处理片段 {cur}/{total}  ({start} → {end})").format(
                cur=1, total=len(segment_list),
                start=format_time(segment_list[0].start),
                end=format_time(segment_list[0].end),
            ))

            # 各片段临时文件/输出文件互不依赖，可在有上限的线程池中并发处理；
            # 合并步骤仍严格按原始片段顺序读取 concat_lines。
            workers = export_workers(getattr(self.settings, "max_workers", None))
            if workers > 1 and len(segment_list) > 1:
                log_info(f"多段导出并发数={workers}（片段数={len(segment_list)}）")

            def _process_segment(i: int, seg: Segment) -> tuple[str, str, float]:
                if merge:
                    out_path = os.path.join(temp_dir, f"seg_{i + 1:05d}.{ext}")
                else:
                    # 多段分别导出：在用户指定的文件名基础上加国际化片段序号
                    out_path = os.path.join(out_dir, segment_output_name(out_stem, i + 1, ext))

                # 合并模式下章节只在最终文件写入，避免临时片段携带重复章节
                chapter_file = os.path.join(temp_dir, f"chapters_seg_{i + 1}.ffmeta")
                has_chapters = (not merge) and write_ffmetadata(
                    chapter_file, self.chapters, seg.start, seg.duration
                )

                trim = _copy_trailing_trim(main) if (merge and height <= 0) else 0.0
                cmd = self._build_segment_cmd(seg, out_path, ext, height, enabled,
                                              chapter_file if has_chapters else None,
                                              trim)
                base = i * 100 / total
                span = 100 / total

                def cb(frac: float):
                    with progress_lock:
                        seg_fracs[i] = frac
                        overall = sum(seg_fracs) / len(segment_list)
                    self._emit(
                        int(overall * (len(segment_list) * 100 / total)),
                        tr("正在处理片段 {cur}/{total}").format(
                            cur=i + 1, total=len(segment_list)
                        ),
                    )

                ok, err = _run_ffmpeg(cmd, seg.duration, cb, self.cancel_event,
                                      context=f"片段{i + 1}")
                if not ok:
                    if err == CANCEL_OK or err.startswith(CANCEL_FAIL_PREFIX):
                        return out_path, err, 0.0
                    raise RuntimeError(tr("片段 {n} 剪辑失败：\n{err}").format(n=i + 1, err=err))
                # 明确写入真实时长，避免 concat demuxer 用容器元数据估算
                # 导致下一片段起点出现间隙/重叠（拼接处卡顿的常见原因）。
                actual = probe_video_duration(out_path)
                if not actual:
                    measured = probe_video_span(out_path)
                    actual = measured + trim if measured > 0 else probe_duration(out_path)
                return out_path, "", actual

            progress_lock = threading.Lock()
            seg_fracs = [0.0] * len(segment_list)
            segment_results: list[tuple[str, str, float] | None] = [None] * len(segment_list)
            first_error: BaseException | None = None
            cancel_err = ""

            with ThreadPoolExecutor(max_workers=workers) as pool:
                futures = {
                    pool.submit(_process_segment, i, seg): i
                    for i, seg in enumerate(segment_list)
                }
                try:
                    for future in as_completed(futures):
                        idx = futures[future]
                        try:
                            segment_results[idx] = future.result()
                        except BaseException as exc:
                            if first_error is None:
                                first_error = exc
                            self.cancel_event.set()
                except BaseException as exc:
                    if first_error is None:
                        first_error = exc
                    self.cancel_event.set()

            if first_error is not None:
                if isinstance(first_error, RuntimeError):
                    raise first_error
                raise RuntimeError(str(first_error))

            actual_durations: List[float] = []
            for out_path, err, actual in (r for r in segment_results if r is not None):
                if err == CANCEL_OK or err.startswith(CANCEL_FAIL_PREFIX):
                    cancel_err = err
                    break
                outputs.append(out_path)
                line = _concat_line(out_path)
                if actual > 0:
                    line += f"duration {actual:.6f}\n"
                concat_lines.append(line)
                actual_durations.append(actual)
            if cancel_err:
                if self._handle_cancel_result(cancel_err):
                    return

            if merge:
                if self.cancel_event.is_set():
                    self.cancelled.emit(True, "")
                    return
                # 合并导出直接使用用户指定的完整文件名
                merged_path = os.path.join(out_dir, f"{out_stem}.{ext}")
                self._emit(int((total - 1) * 100 / total), tr("正在合并片段…"))

                list_path = os.path.join(temp_dir, "concat.txt")
                with open(list_path, "w", encoding="utf-8") as f:
                    f.writelines(concat_lines)

                cmd = [FFMPEG, "-hide_banner", "-nostdin", "-y", "-loglevel", "error", "-progress", "pipe:1"]
                cmd += ["-f", "concat", "-safe", "0", "-fflags", "+genpts",
                        "-i", list_path]

                chapter_file = os.path.join(temp_dir, "chapters_merge.ffmeta")
                # 章节时间轴必须以各段实际写入的时长为基准（关键帧对齐 + 尾部
                # 多扣一帧后的真实时长），否则合并输出的章节会整体偏移。
                trim = _copy_trailing_trim(main) if height <= 0 else 0.0
                effective_durations = [
                    (actual_durations[i] if i < len(actual_durations) and actual_durations[i] > 0
                     else max(0.01, seg.duration - trim))
                    for i, seg in enumerate(segment_list)
                ]
                total_duration = sum(effective_durations)
                mapped = remap_chapters(self.chapters, segment_list, effective_durations)
                has_chapters = write_ffmetadata(chapter_file, mapped, 0.0, total_duration)
                if has_chapters:
                    cmd += ["-i", chapter_file]  # concat 输入为 0，元数据输入为 1

                # 所有输入之后才是输出选项
                cmd += ["-map", "0", "-c", "copy", "-avoid_negative_ts", "make_zero"]
                if has_chapters:
                    cmd += ["-map_metadata", "1", "-map_chapters", "1"]
                if ext == "mp4":
                    cmd += ["-movflags", "+faststart"]
                cmd.append(merged_path)

                ok, err = _run_ffmpeg(cmd, total_duration,
                                      lambda frac: self._emit(
                                          int((total - 1 + frac) * 100 / total),
                                          tr("正在合并片段…"),
                                      ),
                                      self.cancel_event, context="合并")
                if not ok:
                    if self._handle_cancel_result(err):
                        return
                    raise RuntimeError(tr("合并失败：\n{err}").format(err=err))
                outputs = [merged_path]

            self._emit(100, tr("导出完成"))
            log_info(f"=== 导出成功，输出 {len(outputs)} 个文件: {outputs} ===")
            self.succeeded.emit(outputs)

        except RuntimeError as exc:
            log_error(f"=== 导出失败: {exc} ===")
            self.failed.emit(str(exc))
        except Exception as exc:  # noqa: BLE001
            log_error(f"=== 导出异常: {exc} ===")
            self.failed.emit(tr("导出出错：{err}").format(err=exc))
        finally:
            if temp_dir:
                shutil.rmtree(temp_dir, ignore_errors=True)

    # ------------------------------------------------------------------
    def _target_ext(self, main: MediaSource) -> str:
        return _target_ext_value(self.settings, main)

    def _build_segment_cmd(
        self,
        seg: Segment,
        out_path: str,
        ext: str,
        height: int,
        enabled: List[StreamInfo],
        chapter_file: Optional[str],
        trailing_trim: float = 0.0,
    ) -> List[str]:
        cmd = [
            FFMPEG, "-hide_banner", "-nostdin", "-y",
            "-loglevel", "error", "-progress", "pipe:1",
        ]
        seconds = max(0.01, seg.duration - max(0.0, trailing_trim))
        duration = f"{seconds:.6f}"
        start = f"{max(0.0, seg.start):.6f}"
        for src in self.sources:
            cmd += ["-ss", start, "-t", duration, "-i", src.path]

        chapter_input = len(self.sources)
        if chapter_file:
            cmd += ["-i", chapter_file]

        # 所有输入添加完毕后再写输出选项
        for s in enabled:
            cmd += ["-map", f"{s.input_index}:{s.index}"]

        if height > 0:
            cmd += [
                "-c:v", "libx264", "-preset", "medium", "-crf", "18",
                "-pix_fmt", "yuv420p", "-vf", f"scale=-2:{height}",
            ]
        else:
            cmd += ["-c:v", "copy"]

        cmd += ["-c:a", "copy"]
        if ext == "mp4":
            cmd += ["-c:s", "mov_text"]
        else:
            cmd += ["-c:s", "copy"]

        cmd += ["-avoid_negative_ts", "make_zero"]
        if chapter_file:
            cmd += ["-map_metadata", str(chapter_input),
                    "-map_chapters", str(chapter_input)]
        if ext == "mp4":
            cmd += ["-movflags", "+faststart"]
        cmd.append(out_path)
        return cmd
