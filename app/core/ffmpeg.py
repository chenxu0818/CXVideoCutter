"""FFmpeg / FFprobe 命令行封装。"""

from __future__ import annotations

import json
import os
import queue
import re
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor, as_completed
from typing import List, Optional, Tuple

from .cleanup import cache_root, cache_subdir
from .i18n import tr
from .models import MediaSource, StreamInfo


# 不弹出控制台窗口（Windows）
NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0

# 所有取消路径共享的 proc_box 锁：扫描线程、广告 8 线程池、stop() 快照
# 可能同时读写同一个列表，必须统一加锁避免并发修改异常或漏杀子进程。
PROC_BOX_LOCK = threading.Lock()


def kill_proc_box(proc_box: Optional[list]) -> None:
    """线程安全地快照并终止 proc_box 中的全部子进程。"""
    if proc_box is None:
        return
    with PROC_BOX_LOCK:
        procs = list(proc_box)
    for proc in procs:
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 工具定位
# ---------------------------------------------------------------------------

def _candidate_dirs() -> List[str]:
    dirs = []
    # 打包后随程序附带的 ffmpeg（可选）
    base = getattr(sys, "_MEIPASS", os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))))
    dirs.append(os.path.join(base, "ffmpeg"))
    dirs.append(os.path.join(base, "bin"))
    # 打包后 EXE 所在目录（方便把 ffmpeg.exe / ffprobe.exe 放在旁边）
    dirs.append(os.path.join(os.path.dirname(os.path.abspath(sys.executable)), "ffmpeg"))
    dirs.append(os.path.dirname(os.path.abspath(sys.executable)))
    # 常见安装位置：只在对应平台加入，避免在 Mac 上搜 Windows 目录
    if os.name == "nt":
        dirs.extend([
            r"C:\ffmpeg\bin",
            r"C:\ProgramData\chocolatey\bin",
            r"C:\Program Files\ffmpeg\bin",
            r"C:\tools\ffmpeg\bin",
            r"C:\chenxu\tools\ffmpeg-5.1-full_build\bin",
        ])
    elif sys.platform == "darwin":
        dirs.extend([
            "/opt/homebrew/bin",
            "/usr/local/bin",
            os.path.join(os.path.expanduser("~"), ".local", "bin"),
        ])
    else:
        dirs.extend(["/usr/local/bin", "/usr/bin"])
    return [d for d in dirs if d and os.path.isdir(d)]


def find_tool(name: str) -> str:
    """查找 ffmpeg / ffprobe；打包版优先使用随 EXE 附带的精简二进制。"""
    exe = name + (".exe" if os.name == "nt" else "")
    dirs = _candidate_dirs()
    if getattr(sys, "frozen", False):
        # 打包后前四个目录是 _MEIPASS 与 EXE 同目录，优先于系统 PATH
        for d in dirs[:4]:
            p = os.path.join(d, exe)
            if os.path.isfile(p):
                return p
    found = shutil.which(name)
    if found:
        return found
    for d in dirs:
        p = os.path.join(d, exe)
        if os.path.isfile(p):
            return p
    return name  # 交给系统报错，提示更直观


FFMPEG = find_tool("ffmpeg")
FFPROBE = find_tool("ffprobe")


# ---------------------------------------------------------------------------
# 时间格式化
# ---------------------------------------------------------------------------

def format_time(seconds: float, milliseconds: bool = True) -> str:
    """秒 -> HH:MM:SS.mmm（或 HH:MM:SS）。"""
    if seconds is None or seconds < 0:
        seconds = 0.0
    ms = int(round(seconds * 1000))
    h, ms = divmod(ms, 3600000)
    m, ms = divmod(ms, 60000)
    s, ms = divmod(ms, 1000)
    if milliseconds:
        return f"{h:02d}:{m:02d}:{s:02d}.{ms:03d}"
    return f"{h:02d}:{m:02d}:{s:02d}"


def parse_time(text: str) -> float:
    """HH:MM:SS.mmm / MM:SS.mmm / 秒数 -> 秒。"""
    text = (text or "").strip().replace(",", ".")
    if not text:
        return 0.0
    try:
        parts = text.split(":")
        if len(parts) == 1:
            return float(parts[0])
        if len(parts) == 2:
            return int(parts[0]) * 60 + float(parts[1])
        if len(parts) == 3:
            return int(parts[0]) * 3600 + int(parts[1]) * 60 + float(parts[2])
    except ValueError:
        return 0.0
    return 0.0


def _float(value, default: float = 0.0) -> float:
    try:
        return float(value)
    except (TypeError, ValueError):
        return default


def _int(value, default: int = 0) -> int:
    try:
        return int(float(value))
    except (TypeError, ValueError):
        return default


# ---------------------------------------------------------------------------
# ffprobe
# ---------------------------------------------------------------------------

# MPEG audio 帧头 layer 字段 -> ffprobe codec_name。
# 内置 ffprobe 9.1 缺少 MPEG audio 解码描述，常把 layer 2 误报成 mp3（且
# codec_long_name=unknown）；官方 ffprobe 也可能把 layer 1 误读成 mp3。
# 唯一可靠依据是帧头里的 layer 位（与 MediaInfo 的 "Format profile: Layer 2"
# 一致）：01=Layer III(mp3)，10=Layer II(mp2)，11=Layer I(mp1)。
_MPEG_LAYER_CODEC = {1: "mp3", 2: "mp2", 3: "mp1"}
_MPEG_AUDIO_CODECS = frozenset(("mp1", "mp2", "mp3"))

# ffprobe -show_data 的 hexdump：偏移后跟若干 4 位十六进制字节组，再跟 ASCII 列。
_HEXDUMP_LINE = re.compile(r"^\s*[0-9a-fA-F]{8}:\s+((?:[0-9a-fA-F]{2,4}\s+)*[0-9a-fA-F]{2,4})")


def _layer_from_frame_header(header: bytes) -> str:
    """解析 3 字节 MPEG audio 帧头，返回 mp1/mp2/mp3；非 MPEG 帧返回空。

    帧头：11 位同步字(0xFFE) + 2 位版本 + 2 位 layer + 1 位 CRC + 4 位码率
    + 2 位采样率 + ...。版本=01 是保留值；码率 0000/1111 与采样率=11 非法。
    """
    if len(header) < 3 or header[0] != 0xFF or (header[1] & 0xE0) != 0xE0:
        return ""
    b1, b2 = header[1], header[2]
    version = (b1 >> 3) & 0x03
    layer = (b1 >> 1) & 0x03
    bitrate = (b2 >> 4) & 0x0F
    sr_idx = (b2 >> 2) & 0x03
    if version == 1 or layer == 0 or bitrate in (0, 15) or sr_idx == 3:
        return ""
    return _MPEG_LAYER_CODEC.get(layer, "")


def _detect_mpeg_audio_layer(path: str, audio_stream: int = 0) -> str:
    """读取音频流首个包的真实帧头，按 layer 判定 mp1/mp2/mp3。

    直接从 ffprobe 已解复用的音频包取数据，避开 TS 流里大量伪同步字：
    扫描原始文件字节会把 PES/TS 头或视频数据里的 0xFFE 误判为音频帧头
    （例如同一批 MP2 文件里有的被判成 mp1、有的判成 mp3）。
    """
    cmd = [
        FFPROBE, "-v", "error", "-select_streams", f"a:{audio_stream}",
        "-read_intervals", "%+1", "-show_entries", "packet=data",
        "-show_data", "-of", "json", path,
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=30, creationflags=NO_WINDOW)
        if proc.returncode != 0:
            return ""
        payload = json.loads(proc.stdout)
    except (subprocess.TimeoutExpired, OSError, ValueError):
        return ""
    for packet in payload.get("packets", []) or []:
        hexdump = packet.get("data", "") or ""
        raw = bytearray()
        for line in hexdump.splitlines():
            match = _HEXDUMP_LINE.match(line)
            if match:
                try:
                    raw.extend(bytes.fromhex(match.group(1)))
                except ValueError:
                    pass
        # 音频包首字节就是 MPEG 帧头；再向后找几个位置兼容 PES 前缀。
        for i in range(min(len(raw) - 2, 64)):
            codec = _layer_from_frame_header(raw[i:i + 3])
            if codec:
                return codec
    return ""


def probe_raw_json(path: str, timeout: int = 60) -> dict:
    """单次 ffprobe -show_format -show_streams，返回原始 JSON。

    probe_media 与录文件体检使用完全相同的探测命令；打开视频时先取一次
    raw_json，再分别传给两者，可避免对同一文件重复解复用。
    必须设超时：损坏文件、卡住的网络盘或挂起的 ffprobe 会永久阻塞调用线程；
    在拖放打开路径上还会连带冻结 Windows 资源管理器的 OLE 拖放会话。
    """
    cmd = [FFPROBE, "-v", "error", "-show_format", "-show_streams", "-of", "json", path]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=timeout, creationflags=NO_WINDOW)
    except subprocess.TimeoutExpired as exc:
        raise RuntimeError(f"读取媒体信息超时（{timeout} 秒）：{path}") from exc
    if proc.returncode != 0 or not proc.stdout.strip():
        raise RuntimeError(f"无法读取媒体信息：{proc.stderr.strip() or path}")
    return json.loads(proc.stdout)


def probe_media(path: str, input_index: int = 0, raw_json: Optional[dict] = None) -> MediaSource:
    """探测文件信息，返回 MediaSource。失败时抛出异常。

    raw_json 为可选的同文件 probe_raw_json 结果，传入时不再重复调用 ffprobe；
    不传时行为与旧版本完全一致。
    """
    data = raw_json if raw_json is not None else probe_raw_json(path)

    fmt = data.get("format", {}) or {}
    duration = _float(fmt.get("duration"))

    streams: List[StreamInfo] = []
    audio_index = -1
    for st in data.get("streams", []) or []:
        tags = st.get("tags", {}) or {}
        disp = st.get("disposition", {}) or {}
        codec_name = str(st.get("codec_name", "") or "")
        if st.get("codec_type") == "audio":
            audio_index += 1
            # 所有 MPEG audio 一律按帧头 layer 判定（MediaInfo 的
            # "Format profile: Layer N"）：Layer 1=MP1、2=MP2、3=MP3。
            # 不依赖 codec_name / codec_long_name，内置 ffprobe 9.1 对这批
            # MPEG 音轨统一报 mp3+unknown，官方 ffprobe 也可能误报。
            if codec_name.lower() in _MPEG_AUDIO_CODECS:
                layer_codec = _detect_mpeg_audio_layer(path, audio_index)
                if layer_codec:
                    codec_name = layer_codec
        streams.append(StreamInfo(
            index=_int(st.get("index")),
            input_index=input_index,
            codec_type=st.get("codec_type", ""),
            codec_name=codec_name,
            width=_int(st.get("width")),
            height=_int(st.get("height")),
            r_frame_rate=st.get("r_frame_rate", ""),
            channels=_int(st.get("channels")),
            sample_rate=str(st.get("sample_rate", "") or ""),
            language=str(tags.get("language", "") or ""),
            title=str(tags.get("title", "") or ""),
            is_default=bool(disp.get("default")),
            forced=bool(disp.get("forced")),
            source_path=path,
        ))
        if duration <= 0:
            duration = _float(st.get("duration"))

    ext = os.path.splitext(path)[1].lower().lstrip(".")
    return MediaSource(
        path=path,
        input_index=input_index,
        duration=duration,
        format_name=fmt.get("format_name", ""),
        ext=ext,
        streams=streams,
    )


def _run_cancellable(
    cmd: List[str],
    timeout: int,
    should_stop,
    proc_box: Optional[list],
    line_cb=None,
    status_box: Optional[dict] = None,
) -> str:
    """启动子进程并逐行读取 stdout，支持协作式取消。

    Windows 上直接 terminate() 正在跑 ffprobe/ffmpeg 的 QThread 会破坏
    CRT 内部结构导致进程崩溃；改为把 Popen 暴露给调用方，取消时先 kill
    子进程，线程自然退出。should_stop 为 None 时行为等同 subprocess.run。
    """
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            text=True, encoding="utf-8", errors="replace",
            creationflags=NO_WINDOW,
        )
    except OSError:
        return ""
    if proc_box is not None:
        with PROC_BOX_LOCK:
            proc_box.append(proc)
    lines: List[str] = []
    deadline = time.monotonic() + timeout
    timed_out = [False]
    done = threading.Event()
    line_q: "queue.Queue[Optional[str]]" = queue.Queue(maxsize=4096)

    def _reader() -> None:
        """在守护线程中阻塞读 stdout，使主线程能准确执行 deadline。"""
        try:
            assert proc.stdout is not None
            for line in proc.stdout:
                while not done.is_set():
                    try:
                        line_q.put(line, timeout=0.1)
                        break
                    except queue.Full:
                        continue
                if done.is_set():
                    return
        except (OSError, ValueError):
            pass
        finally:
            try:
                line_q.put_nowait(None)
            except queue.Full:
                pass

    reader = threading.Thread(target=_reader, daemon=True)
    reader.start()
    try:
        while True:
            if should_stop is not None and should_stop():
                break
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                timed_out[0] = True
                break
            try:
                line = line_q.get(timeout=min(0.1, remaining))
            except queue.Empty:
                continue
            if line is None:
                break
            lines.append(line)
            if line_cb is not None:
                line_cb(line)
    finally:
        done.set()
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        try:
            proc.wait(timeout=5)
        except (subprocess.TimeoutExpired, OSError):
            pass
        try:
            proc.stdout.close()
        except (OSError, AttributeError):
            pass
        if proc_box is not None:
            with PROC_BOX_LOCK:
                if proc in proc_box:
                    proc_box.remove(proc)
    # 超时返回空串：绝不把截断结果当作完整关键帧表写入缓存
    if timed_out[0] or (should_stop is not None and should_stop()):
        if status_box is not None:
            status_box["timed_out"] = timed_out[0]
            if should_stop is not None and should_stop():
                status_box["cancelled"] = True
        return ""
    return "".join(lines)


def _probe_keyframes_from_packets(
    path: str, should_stop=None, proc_box=None, progress_cb=None, duration: float = 0.0,
    start_time: float = 0.0, on_keyframe=None, status_box: Optional[dict] = None,
) -> List[float]:
    """方式一：通过 packet flags 读取关键帧（最快）。

    progress_cb 按已扫描到的 pts 相对跨度 / duration 上报 0~1 进度；
    on_keyframe 在顺序读到每个关键帧时立即回调归一化后的时间点，供下游
    流水线（如广告检测）边扫边用，无需等待全片扫描结束。
    """
    cmd = [
        FFPROBE, "-v", "error", "-select_streams", "v:0",
        "-show_entries", "packet=pts_time,flags",
        "-of", "csv=p=0", path,
    ]
    first_pts: List[float] = []
    last_report = [0.0]

    def on_line(line: str) -> None:
        parts = line.strip().split(",")
        if not parts:
            return
        t = _float(parts[0], -1)
        if t < 0:
            return
        if on_keyframe is not None:
            flags = next((p.strip() for p in parts[1:] if "K" in p and len(p.strip()) <= 8), "")
            if "K" in flags:
                nt = round(t - start_time, 6)
                if nt >= 0:
                    on_keyframe(nt)
        if progress_cb is None or duration <= 0:
            return
        if not first_pts:
            first_pts.append(t)
        now = time.monotonic()
        if now - last_report[0] < 0.05:
            return
        last_report[0] = now
        frac = (t - first_pts[0]) / duration
        progress_cb(max(0.0, min(1.0, frac)))

    # 冷扫描大文件（20GB+）并与其他读盘任务重叠时可能超过 180s，
    # 超时只作兜底；取消由 should_stop 协作式完成，故给足 600s。
    output = _run_cancellable(cmd, 600, should_stop, proc_box,
                              line_cb=on_line, status_box=status_box)
    times: List[float] = []
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        parts = line.split(",")
        if len(parts) < 2:
            continue
        # 某些版本会输出 side_data 等额外字段，flags 可能不在第二列
        flags = next((p.strip() for p in parts[1:] if "K" in p and len(p.strip()) <= 8), "")
        if "K" in flags:
            t = _float(parts[0], -1)
            if t >= 0:
                times.append(t)
    return times


def _probe_keyframes_from_frames(path: str, should_stop=None, proc_box=None,
                                 status_box: Optional[dict] = None) -> List[float]:
    """方式二：只解码关键帧，兼容 packet 中无 flags 的容器。"""
    cmd = [
        FFPROBE, "-v", "error", "-select_streams", "v:0",
        "-skip_frame", "nokey",
        "-show_entries", "frame=best_effort_timestamp_time,pts_time,pkt_dts_time",
        "-of", "csv=p=0", path,
    ]
    output = _run_cancellable(cmd, 300, should_stop, proc_box, status_box=status_box)
    times: List[float] = []
    for line in output.splitlines():
        line = line.strip()
        if not line:
            continue
        # 各 ffprobe 版本列顺序不同，取第一个合法时间
        for field in line.split(","):
            t = _float(field.strip(), -1)
            if t >= 0:
                times.append(t)
                break
    return times


def probe_stream_start_time(path: str) -> float:
    """读取视频流的起始时间戳（秒）。

    广播 TS 的 PTS 常从一个很大的非零基准开始（如 78826.3s），而播放器
    与 ffmpeg -ss 都按从 0 开始的相对时间定位。关键帧必须减去这个基准
    才能与播放头/剪辑选段对齐。
    """
    cmd = [FFPROBE, "-v", "error", "-select_streams", "v:0",
           "-show_entries", "stream=start_time", "-of",
           "default=nw=1:nk=1", path]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=30, creationflags=NO_WINDOW)
        for line in proc.stdout.splitlines():
            value = _float(line.strip(), -1)
            if value >= 0:
                return value
    except (subprocess.TimeoutExpired, OSError):
        pass
    return 0.0


_KEYFRAME_CACHE_DIR = os.path.join(cache_root(), "keyframes")
_KEYFRAME_CACHE_VERSION = 3  # v3：缓存元数据加入 ffprobe 版本，换工具后自动失效

_ffprobe_version_cache: Optional[str] = None


def _ffprobe_version() -> str:
    """ffprobe 版本串（进程内只取一次），用于让换工具后的旧缓存失效。"""
    global _ffprobe_version_cache
    if _ffprobe_version_cache is not None:
        return _ffprobe_version_cache
    version = "unknown"
    try:
        proc = subprocess.run([FFPROBE, "-version"], capture_output=True, text=True,
                              encoding="utf-8", errors="replace",
                              creationflags=NO_WINDOW, timeout=10)
        first = (proc.stdout or "").splitlines()[0] if proc.stdout else ""
        m = re.search(r"version\s+([\w.\-]+)", first)
        if m:
            version = m.group(1)
    except (OSError, ValueError, subprocess.SubprocessError):
        pass
    _ffprobe_version_cache = version
    return version


def _keyframe_cache_path(path: str) -> str:
    """缓存键：文件绝对路径 + 大小 + 修改时间；内容变了自动失效。"""
    import hashlib
    try:
        stat = os.stat(path)
        ident = f"{os.path.abspath(path)}|{stat.st_size}|{int(stat.st_mtime * 1000)}"
    except OSError:
        ident = os.path.abspath(path)
    digest = hashlib.md5(ident.encode("utf-8")).hexdigest()
    return os.path.join(_KEYFRAME_CACHE_DIR, f"{digest}.json")


def _load_keyframe_cache(path: str) -> Optional[List[float]]:
    """读取完整关键帧缓存；命中返回归一化后的时间列表。"""
    cache_file = _keyframe_cache_path(path)
    try:
        with open(cache_file, "r", encoding="utf-8") as fh:
            data = json.load(fh)
        if data.get("version") != _KEYFRAME_CACHE_VERSION:
            return None
        # 换了 ffprobe（探测结果可能变化）则丢弃旧缓存
        if data.get("ffprobe") != _ffprobe_version():
            return None
        frames = data.get("keyframes")
        if not isinstance(frames, list) or not frames:
            return None
        return [float(t) for t in frames]
    except (OSError, ValueError, TypeError):
        return None


def _save_keyframe_cache(path: str, times: List[float]) -> None:
    """写入完整关键帧缓存（原子替换，避免半成品）。"""
    try:
        os.makedirs(cache_subdir("keyframes"), exist_ok=True)
        cache_file = _keyframe_cache_path(path)
        tmp = cache_file + f".{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"version": _KEYFRAME_CACHE_VERSION,
                       "ffprobe": _ffprobe_version(),
                       "size": os.path.getsize(path),
                       "keyframes": times}, fh)
        os.replace(tmp, cache_file)
    except (OSError, ValueError):
        pass


def get_keyframes(path: str, should_stop=None, proc_box=None,
                  max_count: int = 0, progress_cb=None,
                  duration: float = 0.0,
                  on_partial=None,
                  on_error=None) -> List[float]:
    """读取视频流关键帧时间点（升序），带多种探测方式兜底。

    should_stop 返回 True 时立即 kill 子进程并返回空列表；proc_box 用于
    暴露当前 Popen 供外部取消。max_count > 0 时按间隔均匀抽样，避免长片
    返回上万个点拖慢时间轴绘制（无损切割仍用完整列表，不受此参数影响）。
    返回的时间已减去视频流 start_time，与播放器/-ss 的 0 基时间轴对齐。

    完整列表按文件路径+大小+mtime 缓存；命中时直接返回（进度直接报 100），
    第二次打开同一文件无需再解复用整个视频。
    """
    cached = _load_keyframe_cache(path)
    if cached is not None:
        if progress_cb is not None:
            progress_cb(1.0)
        if on_partial is not None:
            on_partial(list(cached))
        if max_count > 0 and len(cached) > max_count:
            if max_count == 1:
                return [cached[0]]
            step = (len(cached) - 1) / float(max_count - 1)
            return [cached[int(round(i * step))] for i in range(max_count)]
        return cached

    if should_stop is not None and should_stop():
        return []
    # 归一化基准提前取得：TS 广播流的 PTS 可能从很大的非零基准开始，
    # 扫描期间流式吐出的关键帧也必须是减掉 start_time 后的 0 基时间。
    start = probe_stream_start_time(path)
    partial = {"last": -1.0, "buf": []}

    def _emit_partial(t: float) -> None:
        if t <= partial["last"]:
            return
        partial["last"] = t
        partial["buf"].append(t)
        if len(partial["buf"]) >= 128:
            on_partial(partial["buf"])
            partial["buf"] = []

    status: dict = {}
    times = _probe_keyframes_from_packets(
        path, should_stop, proc_box, progress_cb=progress_cb, duration=duration,
        start_time=start, on_keyframe=_emit_partial if on_partial is not None else None,
        status_box=status,
    )
    # 超时或取消时先前已通过 on_partial 吐出的关键帧只是半截结果，
    # 绝不能再进入 300s 帧级兜底扫描，也不能把两套结果混合喂给下游。
    if status.get("timed_out"):
        if on_error is not None:
            on_error("关键帧扫描超时")
        return []
    if should_stop is not None and should_stop():
        if on_error is not None:
            on_error("关键帧扫描已取消")
        return []
    if not times:
        times = _probe_keyframes_from_frames(path, should_stop, proc_box,
                                             status_box=status)
    if status.get("timed_out"):
        if on_error is not None:
            on_error("关键帧扫描超时")
        return []
    if should_stop is not None and should_stop():
        return []
    if start > 0:
        times = [t - start for t in times if t >= start - 1e-6]
    times = sorted(set(round(t, 6) for t in times if t >= 0))
    # 首帧通常为关键帧；若探测结果缺失则补上，保证能定位到开头
    if times and times[0] > 0.02:
        times.insert(0, 0.0)
    if on_partial is not None:
        tail = [t for t in times if t > partial["last"]]
        if tail:
            on_partial(tail)
    if times:
        _save_keyframe_cache(path, times)
    if max_count > 0 and len(times) > max_count:
        if max_count == 1:
            return [times[0]]
        step = (len(times) - 1) / float(max_count - 1)
        times = [times[int(round(i * step))] for i in range(max_count)]
    return times


def probe_video_duration(path: str) -> float:
    """读取首个视频流的时长（秒）；失败返回 0。

    concat 清单的 duration 必须用视频流时长：容器时长可能包含更长的音频
    尾巴，用它做下一段的起点会在拼接处留下可见的空帧。
    """
    cmd = [FFPROBE, "-v", "error", "-select_streams", "v:0",
           "-show_entries", "stream=duration", "-of", "default=nw=1:nk=1", path]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=30, creationflags=NO_WINDOW)
        return _float(proc.stdout.strip()) if proc.returncode == 0 else 0.0
    except (subprocess.TimeoutExpired, OSError):
        return 0.0


def probe_video_span(path: str) -> float:
    """按视频包时间戳计算实际跨度（秒），兼容无 stream duration 的 TS。"""
    cmd = [FFPROBE, "-v", "error", "-select_streams", "v:0",
           "-show_entries", "packet=pts_time", "-of", "csv=p=0", path]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=60, creationflags=NO_WINDOW)
        times = []
        for line in proc.stdout.splitlines():
            value = _float(line.strip().rstrip(","), -1)
            if value >= 0:
                times.append(value)
        return max(times) - min(times) if len(times) >= 2 else 0.0
    except (subprocess.TimeoutExpired, OSError):
        return 0.0


def probe_duration(path: str) -> float:
    """读取容器时长（秒）；失败返回 0。"""
    cmd = [FFPROBE, "-v", "error", "-show_entries", "format=duration",
           "-of", "default=nw=1:nk=1", path]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                              errors="replace", timeout=30, creationflags=NO_WINDOW)
        return _float(proc.stdout.strip()) if proc.returncode == 0 else 0.0
    except (subprocess.TimeoutExpired, OSError):
        return 0.0


def extract_frame(path: str, time: float, output_path: str, width: int = 320,
                  proc_box: Optional[list] = None) -> bool:
    """抽取指定时间点的画面缩略图。"""
    os.makedirs(os.path.dirname(output_path) or ".", exist_ok=True)
    cmd = [
        FFMPEG, "-v", "error", "-y",
        "-ss", f"{max(0.0, time):.3f}", "-i", path,
        "-frames:v", "1",
    ]
    if width > 0:
        cmd += ["-vf", f"scale={width}:-2"]
    cmd += ["-q:v", "4", output_path]
    if proc_box is None:
        try:
            proc = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
                                  timeout=60, creationflags=NO_WINDOW)
            return proc.returncode == 0 and os.path.isfile(output_path)
        except (subprocess.TimeoutExpired, OSError):
            return False
    # 可取消模式：把 Popen 放进 proc_box 供 stop() kill
    try:
        proc = subprocess.Popen(
            cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            creationflags=NO_WINDOW,
        )
    except OSError:
        return False
    with PROC_BOX_LOCK:
        proc_box.append(proc)
    try:
        proc.wait(timeout=60)
        return proc.returncode == 0 and os.path.isfile(output_path)
    except (subprocess.TimeoutExpired, OSError):
        if proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
        return False
    finally:
        try:
            proc.wait(timeout=2)
        except (subprocess.TimeoutExpired, OSError):
            pass
        with PROC_BOX_LOCK:
            if proc in proc_box:
                proc_box.remove(proc)


def extract_frame_window(
    path: str,
    start: float,
    count: int,
    out_dir: str,
    prefix: str = "win",
    width: int = 240,
) -> List[str]:
    """用一个 ffmpeg 进程连续抽取 count 帧，返回按时间排序的图片路径。

    相比逐帧调用 extract_frame，省去 N-1 次进程启动，帧预览刷新从约 1 秒
    降到 0.1 秒左右。start 使用 6 位小数，保证与逐帧定位同一帧。
    """
    count = max(1, int(count))
    os.makedirs(out_dir, exist_ok=True)
    pattern = os.path.join(out_dir, f"{prefix}_%04d.jpg")
    cmd = [
        FFMPEG, "-v", "error", "-y",
        "-ss", f"{max(0.0, start):.6f}", "-i", path,
        "-fps_mode", "vfr", "-frames:v", str(count),
    ]
    if width > 0:
        cmd += ["-vf", f"scale={width}:-2"]
    cmd += ["-q:v", "4", pattern]

    def _run() -> subprocess.CompletedProcess:
        return subprocess.run(
            cmd, capture_output=True, text=True, encoding="utf-8", errors="replace",
            timeout=120, creationflags=NO_WINDOW,
        )

    try:
        proc = _run()
        if proc.returncode != 0 and "fps_mode" in (proc.stderr or ""):
            # 兼容旧版 ffmpeg：去掉 fps_mode 再试一次
            i = cmd.index("-fps_mode")
            del cmd[i:i + 2]
            proc = _run()
        if proc.returncode != 0:
            return []
    except (subprocess.TimeoutExpired, OSError):
        return []

    return sorted(
        os.path.join(out_dir, f) for f in os.listdir(out_dir)
        if f.startswith(f"{prefix}_") and f.endswith(".jpg")
    )[:count]


def extract_frames_at(
    path: str,
    times: List[float],
    out_dir: str,
    prefix: str = "at",
    width: int = 240,
    should_stop=None,
    proc_box=None,
) -> List[str]:
    """用单个 ffmpeg 进程按给定时间点抽取缩略图，返回与 times 对齐的路径列表。

    关键帧模式下每格时间点互不连续，逐个调用 extract_frame 会启动 N 个
    ffmpeg 进程；大文件上并发解码会拖垮界面甚至崩溃。这里一次传入多个
    输入、用 filter_complex 分别缩放后输出，进程数从 N 降为 1。

    返回列表与 times 等长，抽帧失败的格子为空字符串。
    """
    valid = [i for i, t in enumerate(times) if t >= 0]
    results: List[str] = ["" for _ in times]
    count = len(valid)
    if count == 0:
        return results
    os.makedirs(out_dir, exist_ok=True)
    # 先清掉本次将写出的旧文件，避免 ffmpeg 失败/超时时把过期缩略图当成新帧
    for i in valid:
        old = os.path.join(out_dir, f"{prefix}_{i:03d}.jpg")
        if os.path.isfile(old):
            try:
                os.remove(old)
            except OSError:
                pass
    cmd: List[str] = [FFMPEG, "-v", "error", "-y"]
    for i in valid:
        cmd += ["-ss", f"{max(0.0, times[i]):.6f}", "-i", path]
    filters = ";".join(f"[{k}:v]scale={width}:-2[v{k}]" for k in range(count))
    cmd += ["-filter_complex", filters]
    for k in range(count):
        cmd += ["-map", f"[v{k}]", "-frames:v", "1", "-q:v", "4",
                os.path.join(out_dir, f"{prefix}_{valid[k]:03d}.jpg")]
    try:
        # 复用可取消执行：把 stderr 丢弃、stdout 也需要读取完毕
        status: dict = {}
        _run_cancellable(cmd, 180, should_stop, proc_box, status_box=status)
        if status.get("timed_out"):
            return results
    except (subprocess.TimeoutExpired, OSError):
        pass
    if should_stop is not None and should_stop():
        return results
    for i in valid:
        p = os.path.join(out_dir, f"{prefix}_{i:03d}.jpg")
        if os.path.isfile(p):
            results[i] = p
    return results


def extract_keyframes_parallel(
    path: str,
    times: List[float],
    out_dir: str,
    prefix: str = "kf",
    width: int = 240,
    should_stop=None,
    proc_box=None,
) -> List[str]:
    """并行按真实时间点逐帧抽取关键帧缩略图，返回与 times 对齐的路径列表。

    关键帧模式每格时间点互不连续，无法用一个 -ss 连续解码。原实现用单个
    ffmpeg 多输入 + filter_complex，实测 9 格约 1.4 秒；这里改为并行单帧
    抽取（每格一次 -ss 精确定位，帧与逐帧模式完全一致），9 个 worker 实测
    约 0.4 秒，且不依赖 select/showinfo 滤镜（精简版 ffmpeg 不带）。

    并发上限用小线程池控制，避免大 video 上无节制并发拖垮界面；每个子进程
    都登记到 proc_box，取消时立即 kill。返回的列表与 times 等长，失败格为空。
    """
    valid = [i for i, t in enumerate(times) if t >= 0]
    results: List[str] = ["" for _ in times]
    if not valid:
        return results
    os.makedirs(out_dir, exist_ok=True)
    max_workers = min(9, len(valid))

    def _remove_stale(p: str) -> None:
        """抽帧前清掉上一轮残留文件，防止「存在且非空」误判为本次成功。"""
        try:
            os.remove(p)
        except OSError:
            pass

    def extract_one(idx: int, t: float):
        if should_stop is not None and should_stop():
            return idx, ""
        out = os.path.join(out_dir, f"{prefix}_{idx:03d}.jpg")
        _remove_stale(out)
        cmd = [
            FFMPEG, "-v", "error", "-y",
            "-ss", f"{max(0.0, t):.6f}", "-i", path,
            "-frames:v", "1",
        ]
        if width > 0:
            cmd += ["-vf", f"scale={width}:-2"]
        cmd += ["-q:v", "4", out]
        try:
            proc = subprocess.Popen(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                creationflags=NO_WINDOW,
            )
        except OSError:
            return idx, ""
        with PROC_BOX_LOCK:
            if proc_box is not None:
                proc_box.append(proc)
        try:
            proc.wait(timeout=60)
            # 有些流解码时会输出 "co located POCs unavailable" 之类的警告，
            # ffmpeg 仍返回 0；个别精简版在警告下返回非 0 但图片已正确写出。
            # 只要文件存在且非空就认为成功，避免误判成空格。
            ok = os.path.isfile(out) and os.path.getsize(out) > 0
        except (subprocess.TimeoutExpired, OSError):
            if proc.poll() is None:
                try:
                    proc.kill()
                except OSError:
                    pass
            ok = False
        finally:
            with PROC_BOX_LOCK:
                if proc_box is not None and proc in proc_box:
                    proc_box.remove(proc)
        return idx, out if ok else ""

    failed: List[int] = []
    with ThreadPoolExecutor(max_workers=max_workers) as pool:
        futures = [pool.submit(extract_one, i, times[i]) for i in valid]
        for future in as_completed(futures):
            try:
                idx, out = future.result()
                if out:
                    results[idx] = out
                else:
                    failed.append(idx)
            except Exception:
                pass

    # 串行兜底：一次打开多个并发 ffmpeg 进程时，在 onefile 解压目录 /
    # 杀软实时扫描 / 文件句柄竞争下会有个别进程启动失败，直接留下空白格。
    # 失败的格子逐个串行重试，保证每格都有画面（速度略慢但只在异常时触发）。
    for idx in failed:
        if should_stop is not None and should_stop():
            break
        t = times[idx]
        out = os.path.join(out_dir, f"{prefix}_{idx:03d}.jpg")
        _remove_stale(out)
        cmd = [
            FFMPEG, "-v", "error", "-y",
            "-ss", f"{max(0.0, t):.6f}", "-i", path, "-frames:v", "1",
        ]
        if width > 0:
            cmd += ["-vf", f"scale={width}:-2"]
        cmd += ["-q:v", "4", out]
        try:
            subprocess.run(
                cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
                timeout=90, creationflags=NO_WINDOW,
            )
        except (subprocess.TimeoutExpired, OSError):
            pass
        if os.path.isfile(out) and os.path.getsize(out) > 0:
            results[idx] = out
    return results


def probe_version() -> str:
    try:
        proc = subprocess.run([FFMPEG, "-version"], capture_output=True, text=True,
                              encoding="utf-8", errors="replace", timeout=10,
                              creationflags=NO_WINDOW)
        return proc.stdout.splitlines()[0] if proc.stdout else tr("未知")
    except Exception:
        return tr("未知")
