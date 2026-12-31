"""IPTV / DVB 录制文件体检与无损修复。

录制过程中常见的可修复问题（时间戳层面，重写 PTS/DTS/PCR 即可，不动任何
视频/音频码流，因此仍然是无损的）：
  - 时间戳空洞：录制丢包导致 PTS 大跳，时间轴跨度远大于实际内容时长；
  - 起点偏移：TS 流 start_time 非 0（常见 1.4s），定位与播放器兼容性差；
  - 非单调 DTS：解码器报 non monotonically increasing dts，画面卡顿；
  - PCR 跳变：与 PTS 一起重写即可修正。

无法无损修复的问题（内容已经丢失，只能提示用户）：
  - 音轨时长明显短于视频（录制中途音轨消失）；
  - 码流损坏（I 帧缺失、参考帧越界、宏块解码失败）；
  - TS 包同步错误 / TEI 错误 / 连续性计数器跳跃（传输层丢包）；
  - 时长与预期不符（需要重新录制，无法补回内容）。

内置 ffmpeg 为精简版（无 setts 滤镜），因此修复采用纯 Python 直接改写
MPEG-TS 的 PES 头 PTS/DTS 与 adaptation field 中的 PCR，逐包复制其余字节，
不重新编码，速度快且完全无损。
"""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import tempfile
from bisect import bisect_right
from dataclasses import asdict, dataclass, field
from itertools import accumulate
from typing import Callable, List, Optional, Tuple

from .cleanup import cache_root, cache_subdir
from .ffmpeg import (FFPROBE, NO_WINDOW, _ffprobe_version, _load_keyframe_cache,
                     _save_keyframe_cache, probe_raw_json)
from .i18n import tr
from .logger import log_info

TICK_RATE = 90000          # MPEG-TS 时间基：90kHz
GAP_THRESHOLD = 45000      # 超过 0.5s 的跳变视为时间戳空洞
NONMONO_THRESHOLD = 4500   # 倒退超过 50ms 视为非单调
TS_PACKET_SIZE = 188

# 体检结果缓存：与关键帧缓存同键（路径+大小+mtime），换 ffprobe 后失效
_DETECT_CACHE_DIR = os.path.join(cache_root(), "detect")
_DETECT_CACHE_VERSION = 2  # v2：新增 gap_tick_positions / video_min_pts（关键帧重映射）


@dataclass
class Issue:
    """单条体检结果。fixable=True 表示可通过重写时间戳无损修复。"""
    code: str
    title: str
    detail: str
    fixable: bool = False
    severity: str = "warn"   # warn / info


@dataclass
class DetectResult:
    path: str
    issues: List[Issue] = field(default_factory=list)
    # 空洞事件：(包序号, 跳变 tick)，仅以视频流为基准，避免音视频重复计数
    gaps: List[Tuple[int, int]] = field(default_factory=list)
    # 每个空洞发生时的视频时间戳（90kHz），与 gaps 一一对应；用于修复后关键帧时间重映射
    gap_tick_positions: List[int] = field(default_factory=list)
    # 空洞检测基准 key（视频 DTS，缺省 PTS）的最小值，与 gap_tick_positions 同源，
    # 用于关键帧时间重映射（避免 B 帧 PTS/DTS 偏移导致阈值错位）
    video_min_key: Optional[int] = None
    min_tick: Optional[int] = None
    max_tick: Optional[int] = None
    total_gap_ticks: int = 0
    packet_count: int = 0
    sync_errors: int = 0
    tei_errors: int = 0
    cc_jumps: int = 0
    nonmono_count: int = 0
    declared_duration: float = 0.0
    content_duration: float = 0.0
    video_start: float = 0.0
    audio_info: List[Tuple[int, float, float]] = field(default_factory=list)  # (流序号, 起点, 时长)
    is_ts: bool = False
    # 仅内存使用：检测扫描时顺带收集的含时间戳包清单，供 repair_video 跳过二次解析。
    # 不写入体检缓存（体积大，且缓存命中时仍可回退全量扫描正常修复）。
    # 每项：(包序号, PTS绝对文件偏移, PTS, DTS绝对文件偏移, DTS, (PCR的AF起始绝对偏移, PCR值))
    edits: List[Tuple] = field(default_factory=list, repr=False, compare=False)

    @property
    def fixable_issues(self) -> List[Issue]:
        return [i for i in self.issues if i.fixable]

    @property
    def has_fixable(self) -> bool:
        return bool(self.fixable_issues)


def log_detect_result(result: DetectResult, source: str = "体检") -> None:
    """将体检结果逐条写入日志，便于离线确认问题明细与时间节点。"""
    log_info(
        f"[{source}] 结果: {len(result.issues)} 项"
        f"（可修复 {len(result.fixable_issues)} 项，包数 {result.packet_count}，"
        f"空洞 {len(result.gaps)} 处 / 累计 {result.total_gap_ticks / TICK_RATE:.2f}s，"
        f"声明时长 {result.declared_duration:.2f}s / 实际内容 {result.content_duration:.2f}s）"
    )
    for idx, issue in enumerate(result.issues, 1):
        detail = " ".join(str(issue.detail).split())
        log_info(f"[{source}] 问题 {idx}/{len(result.issues)} code={issue.code} "
                 f"可修复={'是' if issue.fixable else '否'} 级别={issue.severity} "
                 f"标题={issue.title} 详情={detail}")


# ---------------------------------------------------------------------------
# 体检结果缓存（重复打开同一文件秒级命中）
# ---------------------------------------------------------------------------

def _detect_cache_path(path: str) -> str:
    try:
        stat = os.stat(path)
        ident = f"{os.path.abspath(path)}|{stat.st_size}|{int(stat.st_mtime * 1000)}"
    except OSError:
        ident = os.path.abspath(path)
    digest = hashlib.md5(ident.encode("utf-8")).hexdigest()
    return os.path.join(_DETECT_CACHE_DIR, f"{digest}.json")


def _result_to_dict(result: DetectResult) -> dict:
    data = asdict(result)
    # edits 仅用于同一次「检测→修复」的内存传递，不落盘：
    # 7.7GB 文件约 30 万条，写入缓存会膨胀数十 MB 且二次打开用不到。
    data.pop("edits", None)
    # dataclass 中的 tuple 序列化后变成 list，QP 侧按 list 使用即可
    return data


def _result_from_dict(data: dict) -> DetectResult:
    issues = [Issue(**i) for i in data.get("issues", [])]
    kwargs = {k: v for k, v in data.items() if k != "issues"}
    # gaps / audio_info 原为 tuple 列表，反序列化后是 list，转换回 tuple 保持类型
    kwargs["gaps"] = [tuple(g) for g in kwargs.get("gaps", [])]
    kwargs["audio_info"] = [tuple(a) for a in kwargs.get("audio_info", [])]
    return DetectResult(issues=issues, **kwargs)


def _load_detect_cache(path: str) -> Optional[DetectResult]:
    cache_file = _detect_cache_path(path)
    try:
        with open(cache_file, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if data.get("version") != _DETECT_CACHE_VERSION:
            return None
        if data.get("ffprobe") != _ffprobe_version():
            return None
        result = _result_from_dict(data["result"])
        result.path = path
        return result
    except (OSError, ValueError, TypeError, KeyError):
        return None


def _save_detect_cache(path: str, result: DetectResult) -> None:
    try:
        os.makedirs(cache_subdir("detect"), exist_ok=True)
        cache_file = _detect_cache_path(path)
        tmp = cache_file + f".{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"version": _DETECT_CACHE_VERSION,
                       "ffprobe": _ffprobe_version(),
                       "result": _result_to_dict(result)}, fh)
        os.replace(tmp, cache_file)
    except (OSError, ValueError, TypeError):
        pass


# ---------------------------------------------------------------------------
# TS 时间戳读写
# ---------------------------------------------------------------------------

def _read_ts_field(data: bytes, offset: int) -> Tuple[Optional[int], int]:
    """读取 5 字节 PTS/DTS 字段，返回 (90kHz 值, prefix)。prefix: 1=DTS, 2=PTS, 3=PTS+DTS。"""
    if offset + 5 > len(data):
        return None, 0
    b = data[offset:offset + 5]
    prefix = b[0] >> 4
    if prefix not in (1, 2, 3):
        return None, 0
    value = (((b[0] >> 1) & 7) << 30) | (b[1] << 22)
    value |= (((b[2] >> 1) & 0x7F) << 15) | (b[3] << 7) | ((b[4] >> 1) & 0x7F)
    return value, prefix


def _write_ts_field(buf: bytearray, offset: int, value: int, prefix: int) -> None:
    b = bytearray(buf[offset:offset + 5])
    b[0] = (prefix << 4) | (((value >> 30) & 7) << 1) | 1
    b[1] = (value >> 22) & 0xFF
    b[2] = (((value >> 15) & 0x7F) << 1) | 1
    b[3] = (value >> 7) & 0xFF
    b[4] = ((value & 0x7F) << 1) | 1
    buf[offset:offset + 5] = bytes(b)


def _pcr_position(pkt: bytes) -> Optional[Tuple[int, int]]:
    """返回 (adaptation field 起始下标, PCR 27MHz 值)，无 PCR 返回 None。

    TS 包结构：byte4=adaptation_field_length，byte5=flags（bit0x10 表示 PCR
    存在），PCR 6 字节从 byte6 起。读写必须跳过 byte5 的 flags，否则会把
    PCR 标志位覆盖成 0，播放器因无 PCR 而把时长显示为 00:00:00。
    """
    afc = (pkt[3] >> 4) & 3
    if not (afc & 2) or len(pkt) < 12:
        return None
    start = 4
    af_len = pkt[start]
    if af_len < 7 or not (pkt[start + 1] & 0x10):
        return None
    b = pkt[start + 2:start + 8]
    base = (b[0] << 25) | (b[1] << 17) | (b[2] << 9) | (b[3] << 1) | (b[4] >> 7)
    ext = ((b[4] & 1) << 8) | b[5]
    return start, base * 300 + ext


def _write_pcr(buf: bytearray, af_start: int, pcr_27mhz: int) -> None:
    base, ext = divmod(max(0, pcr_27mhz), 300)
    b = bytearray(buf[af_start + 2:af_start + 8])
    b[0] = (base >> 25) & 0xFF
    b[1] = (base >> 17) & 0xFF
    b[2] = (base >> 9) & 0xFF
    b[3] = (base >> 1) & 0xFF
    b[4] = ((base & 1) << 7) | 0x7E | ((ext >> 8) & 1)
    b[5] = ext & 0xFF
    buf[af_start + 2:af_start + 8] = bytes(b)


def _parse_packet(pkt: bytes) -> Tuple[int, Optional[int], Optional[int], Optional[int], Optional[int], Optional[Tuple[int, int]], Optional[int]]:
    """返回 (pid, pts_offset, pts, dts_offset, dts, pcr, stream_id)。"""
    if len(pkt) < TS_PACKET_SIZE or pkt[0] != 0x47:
        return -1, None, None, None, None, None, None
    pid = ((pkt[1] & 0x1F) << 8) | pkt[2]
    pusi = bool(pkt[1] & 0x40)
    afc = (pkt[3] >> 4) & 3
    pcr = _pcr_position(pkt)
    if not (afc & 1) or not pusi:
        return pid, None, None, None, None, pcr, None
    start = 4 + (pkt[4] + 1 if afc & 2 else 0)
    if len(pkt) < start + 9 or pkt[start:start + 3] != b"\x00\x00\x01":
        return pid, None, None, None, None, pcr, None
    flags = (pkt[start + 7] >> 6) & 3
    stream_id = pkt[start + 3]
    pts_off = start + 9
    dts_off = start + 14
    pts, _ = _read_ts_field(pkt, pts_off) if flags in (2, 3) else (None, 0)
    dts, _ = _read_ts_field(pkt, dts_off) if flags == 3 else (None, 0)
    return (pid,
            pts_off if pts is not None else None, pts,
            dts_off if dts is not None else None, dts,
            pcr, stream_id)


def _fast_parse_packet(block: bytes, off: int, n: int):
    """块内零切片解析 TS 包，语义与 _parse_packet 完全一致。

    返回 (pid, pts_off, pts, dts_off, dts, pcr, stream_id)，其中偏移均为
    相对块起始的绝对下标（_parse_packet 返回相对包起始的偏移）。先做字段
    快筛，只有真正含 PCR 或 PES 时间戳的包才读 5/6 字节时间字段，避免对
    97% 以上的普通包做函数调用与切片分配。
    """
    if block[off] != 0x47:
        return -1, None, None, None, None, None, None
    b1 = block[off + 1]
    b3 = block[off + 3]
    pid = ((b1 & 0x1F) << 8) | block[off + 2]
    afc = (b3 >> 4) & 3
    pcr = None
    if (afc & 2) and block[off + 4] >= 7 and (block[off + 5] & 0x10):
        b = block[off + 6:off + 12]
        base = ((b[0] << 25) | (b[1] << 17) | (b[2] << 9)
                | (b[3] << 1) | (b[4] >> 7))
        ext = ((b[4] & 1) << 8) | b[5]
        pcr = (off + 4, base * 300 + ext)
    if not (afc & 1) or not (b1 & 0x40):
        return pid, None, None, None, None, pcr, None
    start = off + 4 + (block[off + 4] + 1 if afc & 2 else 0)
    if (start + 9 > n or block[start] != 0 or block[start + 1] != 0
            or block[start + 2] != 1):
        return pid, None, None, None, None, pcr, None
    flags = (block[start + 7] >> 6) & 3
    stream_id = block[start + 3]
    pts_off = start + 9
    dts_off = start + 14
    pts, _ = _read_ts_field(block, pts_off) if flags in (2, 3) else (None, 0)
    dts, _ = _read_ts_field(block, dts_off) if flags == 3 else (None, 0)
    return (pid,
            pts_off if pts is not None else None, pts,
            dts_off if dts is not None else None, dts,
            pcr, stream_id)


# ---------------------------------------------------------------------------
# 探测
# ---------------------------------------------------------------------------

def _safe_float(value, default: float = 0.0) -> float:
    """ffprobe 对未知时长/时间戳常返回 'N/A'，避免直接 float() 抛 ValueError。"""
    try:
        result = float(value)
    except (TypeError, ValueError):
        return default
    return result if result == result and abs(result) != float("inf") else default


def _probe_streams(path: str, raw_json: Optional[dict] = None) -> Tuple[float, List[dict], str]:
    data = raw_json if raw_json is not None else probe_raw_json(path, timeout=120)
    fmt = data.get("format", {}) or {}
    return (_safe_float(fmt.get("duration")),
            list(data.get("streams", []) or []),
            str(fmt.get("format_name", "")))


def _fmt_duration(seconds: float) -> str:
    seconds = max(0, int(seconds))
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return f"{h:02d}:{m:02d}:{s:02d}" if h else f"{m:02d}:{s:02d}"


def _detect_issues_uncached(
    path: str,
    progress_cb: Optional[Callable[[int], None]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    raw_json: Optional[dict] = None,
) -> DetectResult:
    """体检文件（不查缓存），返回问题列表与修复所需数据。只读，不修改源文件。"""
    declared, streams, format_name = _probe_streams(path, raw_json=raw_json)
    result = DetectResult(path=path, declared_duration=declared)
    is_ts = "mpegts" in format_name or \
            os.path.splitext(path)[1].lower() in (".ts", ".mts", ".m2ts", ".m2t")
    video = [s for s in streams if s.get("codec_type") == "video"]
    audios = [s for s in streams if s.get("codec_type") == "audio"]
    if not video:
        result.issues.append(Issue(
            "no_video", tr("未找到视频流"), tr("文件中没有可识别的视频轨道。"), False, "warn"))
        return result

    v = video[0]
    video_start = _safe_float(v.get("start_time"))
    result.video_start = video_start
    for idx, a in enumerate(audios):
        result.audio_info.append((
            idx,
            _safe_float(a.get("start_time")),
            _safe_float(a.get("duration")),
        ))

    # 音轨明显短于视频：内容已丢失，无法无损修复
    video_duration = _safe_float(v.get("duration"), declared) or declared
    for idx, a_start, a_dur in result.audio_info:
        if video_duration > 30 and a_dur > 0 and video_duration - a_dur > 30:
            result.issues.append(Issue(
                f"audio_short_{idx}",
                tr("音轨不完整"),
                tr("第 {n} 条音轨只有 {short}，视频为 {full}，录制中途音轨可能已中断。"
                   "该部分内容已丢失，无法无损补回。").format(
                    n=idx + 1, short=_fmt_duration(a_dur), full=_fmt_duration(video_duration)),
                False, "warn"))

    if not is_ts:
        # 非 TS 只做基础检查，重写时间戳依赖 MPEG-TS 包结构
        if video_start > 0.5:
            result.issues.append(Issue(
                "start_offset", tr("起始时间不为零"),
                tr("视频起始时间为 {t:.2f} 秒，部分播放器会出现开头等待或定位偏差。")
                .format(t=video_start), False, "info"))
        return result

    result.is_ts = True
    total_bytes = os.path.getsize(path)
    total_packets = total_bytes // TS_PACKET_SIZE
    last_tick: dict = {}
    last_cc: dict = {}
    packet_index = 0
    # 大块读取 + 块内零切片快筛：取消检查按块执行（8192 包约 1.5MB，
    # 响应延迟 <10ms），避免每包 QMutex 加锁与 188B 切片分配。
    block_packets = 8192
    with open(path, "rb") as fh:
        while True:
            if should_stop and should_stop():
                result.edits.clear()
                return result
            block = fh.read(TS_PACKET_SIZE * block_packets)
            if not block:
                break
            n = len(block)
            block_base = packet_index * TS_PACKET_SIZE
            for off in range(0, n - TS_PACKET_SIZE + 1, TS_PACKET_SIZE):
                packet_index += 1
                if progress_cb and packet_index % 16384 == 0:
                    progress_cb(int(packet_index * 100 / max(1, total_packets)))

                if block[off] != 0x47:
                    result.sync_errors += 1
                    continue
                (pid, pts_off, pts, dts_off, dts, pcr,
                 stream_id) = _fast_parse_packet(block, off, n)
                if pid < 0:
                    continue
                # 顺带记录修复所需的改写位置（文件绝对偏移），让后续修复
                # 直接使用本清单，不再对全文件做二次逐包解析。
                if pts_off is not None or dts_off is not None or pcr is not None:
                    result.edits.append((
                        packet_index,
                        block_base + pts_off if pts_off is not None else None, pts,
                        block_base + dts_off if dts_off is not None else None, dts,
                        (block_base + pcr[0], pcr[1]) if pcr is not None else None,
                    ))
                if block[off + 1] & 0x80:
                    result.tei_errors += 1
                if (block[off + 3] >> 4) & 1:
                    cc = block[off + 3] & 0x0F
                    prev = last_cc.get(pid)
                    if prev is not None and ((cc - prev) & 0x0F) not in (0, 1):
                        result.cc_jumps += 1
                    last_cc[pid] = cc

                # 时间戳极值用于起点归零与内容时长估算
                if pts is not None:
                    if result.min_tick is None or pts < result.min_tick:
                        result.min_tick = pts
                    if result.max_tick is None or pts > result.max_tick:
                        result.max_tick = pts
                if dts is not None:
                    if result.min_tick is None or dts < result.min_tick:
                        result.min_tick = dts
                    if result.max_tick is None or dts > result.max_tick:
                        result.max_tick = dts

                # 只以视频流 DTS 为基准检测空洞，避免音视频各报一次同一空洞
                if stream_id is not None and 0xE0 <= stream_id <= 0xEF:
                    key = dts if dts is not None else pts
                    if key is not None:
                        if result.video_min_key is None or key < result.video_min_key:
                            result.video_min_key = key
                        prev = last_tick.get(pid)
                        if prev is not None:
                            delta = key - prev
                            if delta > GAP_THRESHOLD:
                                result.gaps.append((packet_index, delta))
                                result.gap_tick_positions.append(key)
                                result.total_gap_ticks += delta
                            elif delta < -NONMONO_THRESHOLD:
                                result.nonmono_count += 1
                        last_tick[pid] = key
    result.packet_count = packet_index
    if progress_cb:
        progress_cb(100)

    if result.min_tick is not None and result.max_tick is not None:
        result.content_duration = (result.max_tick - result.min_tick - result.total_gap_ticks) / TICK_RATE

    if result.gaps:
        result.issues.append(Issue(
            "time_gap",
            tr("时间戳存在空洞"),
            tr("检测到 {n} 处时间戳跳变，累计约 {lost}，时间轴跨度 {span}，"
               "实际内容约 {content}。这是录制过程中丢包造成的，画面和声音并未补回；"
               "修复会把时间轴接成连续区间，使定位与无损剪辑正常。").format(
                n=len(result.gaps),
                lost=_fmt_duration(result.total_gap_ticks / TICK_RATE),
                span=_fmt_duration(declared),
                content=_fmt_duration(result.content_duration)),
            True, "warn"))

    if result.min_tick is not None and result.min_tick > TICK_RATE * 0.3:
        result.issues.append(Issue(
            "start_offset", tr("起始时间不为零"),
            tr("流起始时间为 {t:.2f} 秒，修复时会一并归零。")
            .format(t=result.min_tick / TICK_RATE), True, "info"))

    if result.nonmono_count:
        result.issues.append(Issue(
            "nonmono", tr("时间戳非单调"),
            tr("检测到 {n} 处 DTS 倒退，可能导致解码器报错或播放卡顿；"
               "无损修复只压缩空洞与归零起点，不会重排乱序包，若播放正常可忽略。")
            .format(n=result.nonmono_count), False, "warn"))

    if result.sync_errors or result.tei_errors or result.cc_jumps:
        result.issues.append(Issue(
            "transport_error", tr("传输层错误"),
            tr("检测到同步错误 {sync} 处、TEI 错误 {tei} 处、连续性计数器跳跃 {cc} 处。"
               "这些是录制时的传输丢包标志，丢失的数据无法恢复；若画面正常可忽略。")
            .format(sync=result.sync_errors, tei=result.tei_errors, cc=result.cc_jumps),
            False, "warn"))

    if declared > 0 and result.content_duration > 0 and \
            declared - result.content_duration > max(30, declared * 0.05):
        result.issues.append(Issue(
            "duration_mismatch", tr("时长明显不符"),
            tr("文件记录时长 {declared}，实际内容约 {content}，相差 {diff}。"
               "缺失部分未写入文件，无法通过修复补回。").format(
                declared=_fmt_duration(declared),
                content=_fmt_duration(result.content_duration),
                diff=_fmt_duration(declared - result.content_duration)),
            False, "warn"))

    return result


def cached_detect_result(path: str) -> Optional[DetectResult]:
    """读取已有体检缓存；未命中或工具版本变化时返回 None。

    供主窗口在打开视频时判断是否需要弹「是否检测」：已体检过的文件直接用
    缓存结果进入修复提示，避免每次打开都重复询问。
    """
    return _load_detect_cache(path)


def detect_issues(
    path: str,
    progress_cb: Optional[Callable[[int], None]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
    raw_json: Optional[dict] = None,
) -> DetectResult:
    """体检文件，带结果缓存。

    同一文件（路径+大小+mtime+ffprobe 版本）二次体检直接返回缓存结果，
    进度直接报 100。中途取消的结果不落盘。raw_json 为已探测的 ffprobe 原始
    JSON，传入时不再重复调用 ffprobe。
    """
    cached = _load_detect_cache(path)
    if cached is not None:
        if progress_cb:
            progress_cb(100)
        return cached
    result = _detect_issues_uncached(path, progress_cb, should_stop, raw_json=raw_json)
    # 只有完整扫完（未被用户取消）才写缓存
    if not (should_stop and should_stop()):
        _save_detect_cache(path, result)
    return result


# ---------------------------------------------------------------------------
# 修复
# ---------------------------------------------------------------------------

def suggested_output(path: str) -> str:
    """生成修复文件的默认路径：同目录下 <原名>_已修复.ts。"""
    base, ext = os.path.splitext(path)
    return base + "_已修复" + (ext or ".ts")


def available_output(path: str) -> str:
    """生成不覆盖任何已有文件的修复输出路径。

    默认 <原名>_已修复.ts 已存在时依次尝试 _已修复_2、_已修复_3 …，
    避免静默覆盖上一次修复的结果。
    """
    base, ext = os.path.splitext(path)
    ext = ext or ".ts"
    candidate = base + "_已修复" + ext
    if not os.path.exists(candidate):
        return candidate
    index = 2
    while True:
        candidate = f"{base}_已修复_{index}{ext}"
        if not os.path.exists(candidate):
            return candidate
        index += 1


def repair_video(
    path: str,
    result: DetectResult,
    output_path: Optional[str] = None,
    progress_cb: Optional[Callable[[int], None]] = None,
    should_stop: Optional[Callable[[], bool]] = None,
) -> str:
    """重写 TS 时间戳，压缩空洞并把起点归零。返回输出文件路径。

    只改 PES 头的 PTS/DTS 与 adaptation field 的 PCR，其余字节原样复制，
    因此视频/音频码流完全不变（仍然是无损文件）。
    """
    if not result.is_ts or not result.has_fixable or not (
        result.gaps or (result.min_tick or 0) > TICK_RATE * 0.3
    ):
        raise RuntimeError(tr("该文件没有可无损修复的问题"))
    output = output_path or suggested_output(path)
    if os.path.normcase(os.path.abspath(output)) == os.path.normcase(os.path.abspath(path)):
        raise RuntimeError(tr("输出与输入相同"))
    total_bytes = os.path.getsize(path)
    total_packets = max(1, total_bytes // TS_PACKET_SIZE)

    events = sorted(result.gaps)
    gap_i = 0
    cumulative = 0
    base_shift = result.min_tick or 0
    edits = result.edits
    use_edits = bool(edits)
    written = 0
    last_progress = 0
    tmp_out = output + f".{os.getpid()}.tmp"
    try:
        # 32768 包 ≈ 6.1MB/块，减少文件读写次数；直接读入 bytearray，
        # 有改写时原地覆盖，避免整块二次拷贝。
        block_packets = 32768
        ei = 0
        with open(path, "rb") as fin, open(tmp_out, "wb") as fout:
            while True:
                if should_stop and should_stop():
                    raise InterruptedError(tr("用户取消修复"))
                block = bytearray(fin.read(TS_PACKET_SIZE * block_packets))
                if not block:
                    break
                n = len(block)
                packet_count = n // TS_PACKET_SIZE
                block_start = written + 1
                block_end = written + packet_count

                if use_edits:
                    # 检测阶段已记录所有含时间戳包的绝对偏移与值，按块直接改写，
                    # 不再对全文件做二次逐包解析。
                    while ei < len(edits) and edits[ei][0] < block_start:
                        ei += 1
                    k = ei
                    while k < len(edits) and edits[k][0] <= block_end:
                        idx, pts_off, pts, dts_off, dts, pcr = edits[k]
                        while gap_i < len(events) and events[gap_i][0] <= idx:
                            cumulative += events[gap_i][1]
                            gap_i += 1
                        shift = base_shift + cumulative
                        if shift:
                            base = (block_start - 1) * TS_PACKET_SIZE
                            if pts_off is not None and pts is not None:
                                prefix = 3 if dts_off is not None else 2
                                _write_ts_field(block, pts_off - base,
                                                max(0, pts - shift), prefix)
                            if dts_off is not None and dts is not None:
                                _write_ts_field(block, dts_off - base,
                                                max(0, dts - shift), 1)
                            if pcr is not None:
                                af_start, pcr_value = pcr
                                _write_pcr(block, af_start - base,
                                           pcr_value - shift * 300)
                        k += 1
                    ei = k
                else:
                    # 缓存命中或外部构造 DetectResult 时无 edits，回退全量快筛。
                    for off in range(0, n - TS_PACKET_SIZE + 1, TS_PACKET_SIZE):
                        pkt_idx = written + 1 + off // TS_PACKET_SIZE
                        while gap_i < len(events) and events[gap_i][0] <= pkt_idx:
                            cumulative += events[gap_i][1]
                            gap_i += 1
                        shift = base_shift + cumulative
                        if shift:
                            (_pid, pts_off, pts, dts_off, dts, pcr,
                             _stream_id) = _fast_parse_packet(block, off, n)
                            if pts_off is not None or dts_off is not None or pcr is not None:
                                if pts_off is not None and pts is not None:
                                    prefix = 3 if dts_off is not None else 2
                                    _write_ts_field(block, pts_off, max(0, pts - shift), prefix)
                                if dts_off is not None and dts is not None:
                                    _write_ts_field(block, dts_off, max(0, dts - shift), 1)
                                if pcr is not None:
                                    af_start, pcr_value = pcr
                                    _write_pcr(block, af_start, pcr_value - shift * 300)
                written += packet_count
                fout.write(block)
                if progress_cb and written // 16384 > last_progress:
                    last_progress = written // 16384
                    progress_cb(min(100, int(written * 100 / total_packets)))
        os.replace(tmp_out, output)
    except Exception:
        try:
            if os.path.exists(tmp_out):
                os.remove(tmp_out)
        except OSError:
            pass
        raise
    if progress_cb:
        progress_cb(100)
    return output


def save_repaired_detect_cache(src_result: DetectResult, repaired_path: str) -> None:
    """修复成功后为新文件写入体检缓存，避免打开修复版时重复全量体检与询问。

    仅保留原结果中不可修复的提示项；可修复项已由本次修复消除。
    """
    clean = DetectResult(
        path=repaired_path,
        issues=[i for i in src_result.issues if not i.fixable],
        gaps=[],
        gap_tick_positions=[],
        video_min_key=None,
        min_tick=None,
        max_tick=None,
        total_gap_ticks=0,
        packet_count=src_result.packet_count,
        sync_errors=src_result.sync_errors,
        tei_errors=src_result.tei_errors,
        cc_jumps=src_result.cc_jumps,
        nonmono_count=src_result.nonmono_count,
        declared_duration=src_result.declared_duration,
        content_duration=src_result.content_duration,
        video_start=0.0,
        audio_info=list(src_result.audio_info),
        is_ts=src_result.is_ts,
    )
    _save_detect_cache(repaired_path, clean)


def remap_keyframes_after_repair(src_path: str, repaired_path: str,
                                 result: DetectResult) -> bool:
    """把原文件的关键帧时间点按空洞压缩量映射到修复后文件并写入缓存。

    依赖原文件已存在关键帧缓存；缺少缓存、空洞位置或视频 PTS 基准时返回
    False，由调用方回退到常规全量扫描，绝不产生偏差的定位数据。

    推导：以空洞检测同源的 video_min_key 为基准，关键帧 tick =
    video_min_key + t * 90000；修复只压缩空洞并归零起点，新时间 = t - cum /
    90000，与绝对时间基准无关，仅扣除该帧之前的空洞跳变（B 帧 PTS/DTS 偏移
    已被同源基准抵消）。
    """
    if not result.gaps or len(result.gap_tick_positions) != len(result.gaps) \
            or result.video_min_key is None:
        return False
    times = _load_keyframe_cache(src_path)
    if not times:
        return False
    from bisect import bisect_right
    from itertools import accumulate
    ordered = sorted(zip(result.gap_tick_positions,
                         [delta for _idx, delta in result.gaps]))
    positions = [pos for pos, _delta in ordered]
    cum_deltas = list(accumulate(delta for _pos, delta in ordered))
    base = result.video_min_key
    remapped: List[float] = []
    for t in times:
        tick = base + t * TICK_RATE
        idx = bisect_right(positions, tick)
        cum = cum_deltas[idx - 1] if idx else 0
        remapped.append(max(0.0, t - cum / TICK_RATE))
    remapped = sorted(set(round(x, 6) for x in remapped))
    if not remapped:
        return False
    _save_keyframe_cache(repaired_path, remapped)
    return True
