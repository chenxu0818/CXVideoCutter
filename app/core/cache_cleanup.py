"""启动时清理长期未使用的临时缓存文件。

v1.2.2 起只处理专属缓存根 ``<TEMP>/cx-video-cutter/cache`` 下的固定子目录，
且只删除修改时间超过指定天数的条目。缓存失效后会在下次使用时自动重建，
清理失败也不会阻断启动；目录名、过期判定统一复用 cleanup.py。

旧版本散落在 <TEMP> 根的残留由 cleanup_legacy_temp_cache() 单独处理。
"""

from __future__ import annotations

import os
import time

from .cleanup import CACHE_DIR_NAMES, cache_root, is_expired

DEFAULT_MAX_AGE_DAYS = 7


def cleanup_stale_cache(max_age_days: int = DEFAULT_MAX_AGE_DAYS) -> int:
    """删除超过 max_age_days 天未修改的缓存文件，返回删除数量。"""
    days = max(1, int(max_age_days))
    cutoff = time.time() - days * 86400
    root = cache_root()
    removed = 0

    for name in CACHE_DIR_NAMES:
        directory = os.path.join(root, name)
        if not os.path.isdir(directory):
            continue
        # 自底向上：先删过期文件，再顺手删掉已经空了的子目录（保留固定子目录）
        for cur, dirs, files in os.walk(directory, topdown=False):
            for filename in files:
                path = os.path.join(cur, filename)
                if is_expired(path, cutoff):
                    try:
                        os.remove(path)
                        removed += 1
                    except OSError:
                        pass
            if os.path.normcase(os.path.abspath(cur)) == os.path.normcase(os.path.abspath(directory)):
                continue
            for dirname in dirs:
                path = os.path.join(cur, dirname)
                try:
                    if not os.listdir(path):
                        os.rmdir(path)
                except OSError:
                    pass

    return removed
