"""v1.1.5 缓存 / 日志手动清理：枚举目标、统计大小、删除、打开文件/目录。

只负责数据与文件操作，不涉及 UI。条目统一为 CleanupEntry：
- name：展示名（文件名或目录名）
- path：绝对路径
- is_dir：是否为目录
- size：字节数（目录为其下所有文件累计）

缓存 = 系统临时目录下本项目的残留文件/目录（``cxvc*`` 与 ``cx-video-cutter-*``：
关键帧、体检结果、帧预览条、缩略图、预览帧、主题 PNG），以及 PyInstaller
onefile **历史版本**残留的 ``_MEI*`` 解压目录（以目录内 ffmpeg/ffprobe 与本项目
图标资源共同判定归属，兼容 Windows/macOS 二进制命名，排除含 libmpv 的
CXPurePlayer；**只排除当前正在运行的 sys._MEIPASS 自身版本**）。CXPurePlayer
的 ``cxp_*`` / ``cx_*`` 一律排除，避免误列误删（项目隔离硬规则）。
日志 = ``<app_root>/log`` 下的 ``*.log`` 文件。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass

from .settings import app_root

# 本软件在临时目录写入的持久缓存目录名（启动自动清理 / 手动清理的唯一来源）
CACHE_DIR_NAMES = (
    "cxvc-keyframes",
    "cxvc-detect",
    "cxvc-filmstrip",
    "cx-video-cutter-thumbs",
)

# 临时目录根下本软件生成的单文件缓存前缀（主预览帧、主题星空图、勾选标记图）
CACHE_FILE_PREFIXES = (
    "cxvc_preview_frame",
    "cxvc_starfield",
    "cxvc_indicator_",
)

# 打开文件上限：超过 5 MB 不允许用记事本打开（避免卡死 / 大文本）。
OPEN_FILE_LIMIT = 5 * 1024 * 1024

# 可用记事本打开的纯文本扩展名（小写）。图片 / 音视频 / 二进制文件不在白名单内，
# 界面上直接隐藏「打开文件」按钮，而不是点了再提示。
TEXT_EXTENSIONS = frozenset({
    ".log", ".txt", ".md", ".json", ".xml", ".ini", ".cfg", ".conf",
    ".csv", ".yaml", ".yml",
})


@dataclass
class CleanupEntry:
    name: str
    path: str
    is_dir: bool
    size: int


def cache_root() -> str:
    return tempfile.gettempdir()


def log_root() -> str:
    return os.path.join(app_root(), "log")


def _tree_size(path: str) -> int:
    if os.path.isfile(path):
        try:
            return os.path.getsize(path)
        except OSError:
            return 0
    total = 0
    for root, _dirs, files in os.walk(path):
        for name in files:
            try:
                total += os.path.getsize(os.path.join(root, name))
            except OSError:
                pass
    return total


def _entries_in(directory: str, predicate) -> list[CleanupEntry]:
    result: list[CleanupEntry] = []
    if not os.path.isdir(directory):
        return result
    try:
        names = os.listdir(directory)
    except OSError:
        return result
    for name in names:
        path = os.path.join(directory, name)
        try:
            # predicate 同时拿到 name 和 path：_MEI* 目录需要读目录内容才能判定归属。
            if not predicate(name, path):
                continue
        except Exception:
            continue
        if not (os.path.isfile(path) or os.path.isdir(path)):
            continue
        result.append(CleanupEntry(
            name=name, path=path, is_dir=os.path.isdir(path),
            size=_tree_size(path),
        ))
    # 按最后修改时间升序（最旧在前），时间相同用名称兜底保证稳定。
    result.sort(key=lambda e: (_entry_mtime(e), e.name.lower()))
    return result


def _entry_mtime(entry: CleanupEntry) -> float:
    """条目最后修改时间戳；读取失败排到最前。"""
    try:
        return os.path.getmtime(entry.path)
    except OSError:
        return 0.0


def _is_our_cache_name(name: str) -> bool:
    """本项目的缓存名：cxvc*（cxvc-keyframes / cxvc_preview_frame_* 等）与
    cx-video-cutter-*（cx-video-cutter-thumbs）。

    必须排除另一项目 CXPurePlayer 的 ``cxp_*`` 与历史 ``cx_*`` 残留，
    否则会误列 / 误删别人的缓存（项目隔离硬规则）。
    """
    return name.startswith(("cxvc", "cx-video-cutter"))


def _is_mei_cache(name: str, path: str) -> bool:
    """PyInstaller onefile 的 _MEI* 解压目录：纳入历史版本残留，排除当前运行版本。

    归属判定必须严格（不能只凭 ffmpeg/ffmpeg.exe 一个条件，避免误列其他
    PyInstaller 软件）：同时要求
    - ``base_library.zip``（PyInstaller 解包标记）；
    - ``ffmpeg/ffmpeg[.exe]`` + ``ffmpeg/ffprobe[.exe]``（本项目 spec 的 datas，
      兼容 Windows 与 macOS 二进制命名）；
    - ``app/resources/icon.ico`` 或 ``icon.icns``（本项目独有图标资源）；
    - 不含 CXPurePlayer 的 ``bin/libmpv-2.dll``；
    - 排除 ``sys._MEIPASS``——当前正在运行的这个版本的解压目录。
    """
    if not name.startswith("_MEI") or not os.path.isdir(path):
        return False
    current = getattr(sys, "_MEIPASS", "") or ""
    if current and os.path.normcase(os.path.abspath(path)) == os.path.normcase(os.path.abspath(current)):
        return False
    # 含 libmpv 的是 CXPurePlayer 的解压目录，一律不碰。
    if os.path.isfile(os.path.join(path, "bin", "libmpv-2.dll")):
        return False
    if not os.path.isfile(os.path.join(path, "base_library.zip")):
        return False
    ffmpeg_dir = os.path.join(path, "ffmpeg")
    has_ffmpeg = (os.path.isfile(os.path.join(ffmpeg_dir, "ffmpeg.exe"))
                  or os.path.isfile(os.path.join(ffmpeg_dir, "ffmpeg")))
    has_ffprobe = (os.path.isfile(os.path.join(ffmpeg_dir, "ffprobe.exe"))
                   or os.path.isfile(os.path.join(ffmpeg_dir, "ffprobe")))
    if not (has_ffmpeg and has_ffprobe):
        return False
    res_dir = os.path.join(path, "app", "resources")
    return (os.path.isfile(os.path.join(res_dir, "icon.ico"))
            or os.path.isfile(os.path.join(res_dir, "icon.icns")))


def _is_cache_entry(name: str, path: str) -> bool:
    return _is_our_cache_name(name) or _is_mei_cache(name, path)


def cache_entries() -> list[CleanupEntry]:
    """系统临时目录下的 CXVideoCutter 缓存残留：cxvc* + cx-video-cutter-* +
    历史版本 _MEI*。只列顶层条目本身；目录只显示一条，不递归展示内部文件。
    """
    return _entries_in(cache_root(), _is_cache_entry)


def log_entries() -> list[CleanupEntry]:
    """用户数据 log 目录下的所有 .log 文件。"""
    return _entries_in(log_root(), lambda name, path: name.lower().endswith(".log"))


def is_expired(path: str, cutoff: float) -> bool:
    """最后修改时间早于 cutoff（且大于 0）视为过期；未来时间不删。"""
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return False
    return 0 < mtime < cutoff


def format_date(entry: CleanupEntry) -> str:
    """条目最后修改时间，格式 YYYY-MM-DD HH:MM（缓存弹窗日期列用）。"""
    try:
        return time.strftime("%Y-%m-%d %H:%M", time.localtime(os.path.getmtime(entry.path)))
    except (OSError, ValueError, OverflowError):
        return ""


def format_size(size: int) -> str:
    """人类可读大小：B / KB / MB / GB，保留 1 位小数（B 为整数）。"""
    size = max(0, int(size))
    if size < 1024:
        return f"{size} B"
    if size < 1024 ** 2:
        return f"{size / 1024:.1f} KB"
    if size < 1024 ** 3:
        return f"{size / 1024 ** 2:.1f} MB"
    return f"{size / 1024 ** 3:.1f} GB"


def _validate_removable(entry: CleanupEntry) -> str:
    """删除前二次校验：只允许删缓存根/日志根的直接子项，且仍属于本项目。

    防止条目构造后目录被替换、路径穿越、或误删当前运行中的 _MEIPASS。
    """
    path = os.path.normcase(os.path.abspath(entry.path))
    cache = os.path.normcase(os.path.abspath(cache_root()))
    logs = os.path.normcase(os.path.abspath(log_root()))
    parent = os.path.dirname(path)
    name = os.path.basename(path)
    if parent not in (cache, logs) or not name or name in (".", ".."):
        raise RuntimeError("拒绝清理：路径不在允许的缓存/日志目录内")
    if parent == cache:
        current = getattr(sys, "_MEIPASS", "") or ""
        if current and path == os.path.normcase(os.path.abspath(current)):
            raise RuntimeError("拒绝清理：正在运行的解压目录")
        if not _is_cache_entry(name, path):
            raise RuntimeError("拒绝清理：不是本项目的缓存条目")
    elif not name.lower().endswith(".log"):
        raise RuntimeError("拒绝清理：不是日志文件")
    if not (os.path.isfile(path) or os.path.isdir(path)):
        return ""  # 已被其他进程删除，视为完成
    if os.path.isdir(path) != entry.is_dir:
        raise RuntimeError("拒绝清理：条目类型已变化")
    return path


def remove_entry(entry: CleanupEntry) -> None:
    """删除单个条目；删除前重新校验归属与路径，文件用 os.remove，目录用 shutil.rmtree。"""
    path = _validate_removable(entry)
    if not path:
        return
    if entry.is_dir:
        shutil.rmtree(path)
    else:
        os.remove(path)


def parent_dir(entry: CleanupEntry) -> str:
    """条目所在的目录（打开文件按钮定位用）。"""
    return entry.path if entry.is_dir else os.path.dirname(entry.path)


def can_open_file(entry: CleanupEntry) -> bool:
    """只有纯文本（白名单扩展名）且不超过大小上限的文件才允许用记事本打开。

    图片 / 音视频 / 二进制文件返回 False，界面据此隐藏「打开文件」按钮。
    """
    if entry.is_dir:
        return False
    ext = os.path.splitext(entry.name)[1].lower()
    return ext in TEXT_EXTENSIONS and entry.size <= OPEN_FILE_LIMIT
