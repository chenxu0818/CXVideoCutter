"""v1.2.2 缓存 / 日志手动清理：枚举目标、统计大小、删除、打开文件/目录。

只负责数据与文件操作，不涉及 UI。条目统一为 CleanupEntry：
- name：展示名（文件名或目录名）
- path：绝对路径
- is_dir：是否为目录
- size：字节数（目录为其下所有文件累计）

目录隔离（v1.2.2 起）：
    <TEMP>/cx-video-cutter/
    ├─ _MEIxxxxxxxx/     ← PyInstaller 解压目录（由 spec 的 runtime_tmpdir 指定）
    └─ cache/            ← 本软件全部持久缓存，清理界面只枚举这一层
       ├─ frames/        ← 帧预览条图片、主预览帧、片段缩略图
       ├─ keyframes/     ← 关键帧索引 JSON
       ├─ detect/        ← 体检结果缓存 JSON
       ├─ theme/         ← 主题星空图 / 勾选标记 PNG
       └─ tmp/           ← 导出临时目录

因此清理列表里不会再出现任何不属于本项目的 _MEI 目录，也不可能清理掉
正在运行的解压目录。旧版本散落在 <TEMP> 根目录的 cxvc* / cx-video-cutter-*
与历史 _MEI* 由 legacy_cache_entries() / cleanup_legacy_temp_cache() 在启动时
一次性清理（严格归属判定，排除 CXPurePlayer 与当前 sys._MEIPASS）。

日志 = ``<app_root>/log`` 下的 ``*.log`` 文件。
"""
from __future__ import annotations

import os
import shutil
import sys
import tempfile
import time
from dataclasses import dataclass

# 系统 TEMP 下本项目的专属根目录名（与 Windows spec runtime_tmpdir 保持一致）
APP_TEMP_DIRNAME = "cx-video-cutter"
CACHE_DIRNAME = "cache"

# 专属缓存根下的固定子目录名（启动自动清理 / 手动清理 / 各写入点的唯一来源）
CACHE_DIR_NAMES = (
    "frames",
    "keyframes",
    "detect",
    "theme",
    "tmp",
)

# 兼容别名：v1.2.2 起单文件缓存已全部归入上述子目录，不再散落在 TEMP 根
CACHE_FILE_PREFIXES = ()

# 旧版本散落在 <TEMP> 根的单文件缓存前缀（仅用于过渡清理）
LEGACY_CACHE_FILE_PREFIXES = (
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


def app_temp_root() -> str:
    """<TEMP>/cx-video-cutter：_MEI 与 cache 的共同父目录。"""
    return os.path.join(tempfile.gettempdir(), APP_TEMP_DIRNAME)


def cache_root() -> str:
    """本项目全部持久缓存的根目录，也是清理界面唯一允许操作的缓存目录。"""
    return os.path.join(app_temp_root(), CACHE_DIRNAME)


def cache_subdir(name: str) -> str:
    """获取并确保某个缓存子目录存在；缓存目录被手动清理后自动重建。"""
    if name not in CACHE_DIR_NAMES:
        raise ValueError(f"未知缓存目录: {name}")
    path = os.path.join(cache_root(), name)
    os.makedirs(path, exist_ok=True)
    return path


def log_root() -> str:
    # 延迟导入：settings → theme → cleanup 会形成循环依赖
    from .settings import app_root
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
    """旧版本（v1.2.1 及以前）散落在 <TEMP> 根的本项目缓存名。

    必须排除另一项目 CXPurePlayer 的 ``cxp_*`` 与历史 ``cx_*`` 残留，
    以及 v1.2.2 的专属根目录 ``cx-video-cutter``（项目隔离硬规则）。
    """
    if name == APP_TEMP_DIRNAME:
        return False
    return name.startswith(("cxvc", "cx-video-cutter"))


def _is_mei_cache(name: str, path: str) -> bool:
    """PyInstaller onefile 的 _MEI* 解压目录：仅用于旧版本残留清理。

    归属判定必须严格（不能只凭 ffmpeg/ffmpeg.exe 一个条件，避免误列其他
    PyInstaller 软件）：同时要求
    - ``base_library.zip``（PyInstaller 解包标记）；
    - ``ffmpeg/ffmpeg[.exe]`` + ``ffmpeg/ffprobe[.exe]``（本项目 spec 的 datas，
      兼容 Windows 与 macOS 二进制命名）；
    - ``app/resources/icon.ico`` 或 ``icon.icns``（本项目独有图标资源）；
    - 不含 CXPurePlayer 的 ``bin/libmpv-2.dll``；
    - 排除 ``sys._MEIPASS``——当前正在运行的这个版本的解压目录。
    """
    if not name.upper().startswith("_MEI") or not os.path.isdir(path):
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
    """专属缓存根下的固定子目录：frames / keyframes / detect / theme / tmp。

    只列顶层条目本身；目录只显示一条，不递归展示内部文件。
    _MEI* 位于 cache/ 之外，永不出现在清理列表。
    """
    return _entries_in(cache_root(), lambda name, path: name in CACHE_DIR_NAMES)


def legacy_cache_entries() -> list[CleanupEntry]:
    """旧版本残留：TEMP 根下的 cxvc* / cx-video-cutter-* 与历史 _MEI*。"""
    return _entries_in(tempfile.gettempdir(), _is_cache_entry)


def orphan_mei_entries() -> list[CleanupEntry]:
    """专属根下的历史 _MEI*（异常退出/强杀后 bootloader 未能删除的解压目录）。"""
    return _entries_in(
        app_temp_root(),
        lambda name, path: name.upper().startswith("_MEI") and _is_mei_cache(name, path),
    )


def cleanup_legacy_temp_cache() -> int:
    """启动时清理旧版 TEMP 根残留与专属根内的历史 _MEI，返回删除条目数。

    只删严格判定属于本项目的条目；当前运行的 sys._MEIPASS 与 CXPurePlayer
    的缓存一律跳过。任何失败都不影响启动。
    """
    removed = 0
    # _MEI* 只清理 1 小时前的历史残留：若用户同时还在运行旧版 EXE，
    # 其解压目录刚刚创建，不能删（否则会破坏正在运行的旧版进程）。
    mei_cutoff = time.time() - 3600
    for entry in legacy_cache_entries() + orphan_mei_entries():
        if entry.name.upper().startswith("_MEI") and not is_expired(entry.path, mei_cutoff):
            continue
        try:
            remove_entry(entry, allow_legacy=True)
            removed += 1
        except (OSError, RuntimeError):
            continue
    return removed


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


def _validate_removable(entry: CleanupEntry, allow_legacy: bool = False) -> str:
    """删除前二次校验：只允许删缓存根/日志根的直接子项，且仍属于本项目。

    allow_legacy=True 仅供启动过渡清理旧版 TEMP 根残留使用；界面 manual
    清理一律为 False，绝不触及 <TEMP> 根或 _MEI 目录。
    """
    raw_path = os.path.abspath(entry.path)
    path = os.path.normcase(raw_path)
    cache = os.path.normcase(os.path.abspath(cache_root()))
    logs = os.path.normcase(os.path.abspath(log_root()))
    parent = os.path.dirname(path)
    # Windows 上 normcase 会把整条路径转小写；归属判定用原始大小写的文件名
    name = os.path.basename(raw_path)
    if not name or name in (".", ".."):
        raise RuntimeError("拒绝清理：路径不在允许的缓存/日志目录内")
    if parent == cache:
        if name not in CACHE_DIR_NAMES or not entry.is_dir:
            raise RuntimeError("拒绝清理：不是本项目的缓存子目录")
    elif parent == logs:
        if not name.lower().endswith(".log"):
            raise RuntimeError("拒绝清理：不是日志文件")
    elif allow_legacy and parent in (
            os.path.normcase(os.path.abspath(tempfile.gettempdir())),
            os.path.normcase(os.path.abspath(app_temp_root()))):
        current = getattr(sys, "_MEIPASS", "") or ""
        if current and path == os.path.normcase(os.path.abspath(current)):
            raise RuntimeError("拒绝清理：正在运行的解压目录")
        if parent == os.path.normcase(os.path.abspath(app_temp_root())):
            if not (name.upper().startswith("_MEI") and _is_mei_cache(name, path)):
                raise RuntimeError("拒绝清理：不是本项目的解压目录")
        elif not _is_cache_entry(name, path):
            raise RuntimeError("拒绝清理：不是本项目的缓存条目")
    else:
        raise RuntimeError("拒绝清理：路径不在允许的缓存/日志目录内")
    if not (os.path.isfile(path) or os.path.isdir(path)):
        return ""  # 已被其他进程删除，视为完成
    if os.path.isdir(path) != entry.is_dir:
        raise RuntimeError("拒绝清理：条目类型已变化")
    return path


def remove_entry(entry: CleanupEntry, allow_legacy: bool = False) -> None:
    """删除单个条目；删除前重新校验归属与路径，文件用 os.remove，目录用 shutil.rmtree。"""
    path = _validate_removable(entry, allow_legacy=allow_legacy)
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
