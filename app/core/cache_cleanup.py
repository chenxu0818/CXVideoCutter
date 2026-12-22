"""启动时清理长期未使用的临时缓存文件。

只处理本软件自己写入的临时目录/文件，且只删除修改时间超过指定天数的条目。
缓存失效后会在下次使用时自动重建，不影响功能；清理失败也不会阻断启动。
缓存目录名、单文件前缀和过期判定统一复用 cleanup.py，避免两套枚举规则漂移。
"""

from __future__ import annotations

import os
import tempfile
import time

from .cleanup import CACHE_DIR_NAMES, CACHE_FILE_PREFIXES, is_expired

DEFAULT_MAX_AGE_DAYS = 7


def cleanup_stale_cache(max_age_days: int = DEFAULT_MAX_AGE_DAYS) -> int:
    """删除超过 max_age_days 天未修改的缓存文件，返回删除数量。"""
    days = max(1, int(max_age_days))
    cutoff = time.time() - days * 86400
    tmp = tempfile.gettempdir()
    removed = 0

    for name in CACHE_DIR_NAMES:
        directory = os.path.join(tmp, name)
        if not os.path.isdir(directory):
            continue
        # 自底向上：先删过期文件，再顺手删掉已经空了的子目录（保留顶层目录）
        for root, dirs, files in os.walk(directory, topdown=False):
            for filename in files:
                path = os.path.join(root, filename)
                if is_expired(path, cutoff):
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
        if os.path.isfile(path) and is_expired(path, cutoff):
            try:
                os.remove(path)
                removed += 1
            except OSError:
                pass

    return removed
