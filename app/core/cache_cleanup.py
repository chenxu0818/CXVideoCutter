"""启动时清理长期未使用的临时缓存文件。

只处理本软件自己写入的临时目录/文件，且只删除修改时间超过指定天数的条目。
缓存失效后会在下次使用时自动重建，不影响功能；清理失败也不会阻断启动。
"""

from __future__ import annotations

import os
import tempfile
import time

# 持久化的缓存目录：关键帧列表、帧预览条图片、片段缩略图
CACHE_DIRS = (
    "cxvc-keyframes",
    "cxvc-detect",
    "cxvc-filmstrip",
    "cx-video-cutter-thumbs",
)

# 临时目录根下本软件生成的单文件缓存：主预览帧、主题星空图、勾选标记图
CACHE_FILE_PREFIXES = (
    "cxvc_preview_frame",
    "cxvc_starfield",
    "cxvc_indicator_",
)

DEFAULT_MAX_AGE_DAYS = 7


def _is_expired(path: str, cutoff: float) -> bool:
    try:
        mtime = os.path.getmtime(path)
    except OSError:
        return False
    # 未来时间（时钟异常）不删，避免误伤刚写入的缓存
    return 0 < mtime < cutoff


def cleanup_stale_cache(max_age_days: int = DEFAULT_MAX_AGE_DAYS) -> int:
    """删除超过 max_age_days 天未修改的缓存文件，返回删除数量。"""
    days = max(1, int(max_age_days))
    cutoff = time.time() - days * 86400
    tmp = tempfile.gettempdir()
    removed = 0

    for name in CACHE_DIRS:
        directory = os.path.join(tmp, name)
        if not os.path.isdir(directory):
            continue
        # 自底向上：先删过期文件，再顺手删掉已经空了的子目录（保留顶层目录）
        for root, dirs, files in os.walk(directory, topdown=False):
            for filename in files:
                path = os.path.join(root, filename)
                if _is_expired(path, cutoff):
                    try:
                        os.remove(path)
                        removed += 1
                    except OSError:
                        pass
            for dirname in dirs:
                path = os.path.join(root, dirname)
                try:
                    if not os.listdir(path):
                        os.rmdir(path)
                except OSError:
                    pass

    try:
        names = os.listdir(tmp)
    except OSError:
        names = []
    for name in names:
        if not name.startswith(CACHE_FILE_PREFIXES):
            continue
        path = os.path.join(tmp, name)
        if os.path.isfile(path) and _is_expired(path, cutoff):
            try:
                os.remove(path)
                removed += 1
            except OSError:
                pass

    return removed
