"""跨平台路径归一化。

Mac 版收到 Windows 风格路径（例如从 Windows 复制的 `D:\\video\\a.mp4`，
或旧 settings.ini 里保存的反斜杠目录）时，Qt / FFmpeg 都不会把它当成
本机路径。这里在所有外部输入边界统一转成当前系统的原生路径：
  - Windows：正斜杠转成反斜杠；
  - macOS / Linux：盘符和反斜杠转成以 / 开头的 POSIX 路径。
内部传递一律使用 os.path.join / os.path.normpath，不再硬编码分隔符。
"""

from __future__ import annotations

import os
import re
from typing import Union

PathLike = Union[str, os.PathLike, None]

_WIN_DRIVE = re.compile(r"^([A-Za-z]):[\\/]")


def native_path(value: PathLike) -> str:
    """把外部路径转成当前平台的原生形式；空值返回空串。"""
    if value is None:
        return ""
    text = os.fspath(value).strip()
    if not text:
        return ""

    if os.name == "nt":
        # Windows 下统一成反斜杠，兼容从配置文件/命令行传入的正斜杠
        return os.path.normpath(text.replace("/", "\\"))

    # POSIX：识别 C:\foo\bar / C:/foo/bar 形式的 Windows 绝对路径
    match = _WIN_DRIVE.match(text)
    if match:
        rest = text[match.end():].lstrip("\\/")
        text = "/" + rest
    # UNC：\\server\share\file -> /server/share/file
    elif text.startswith("\\\\") or text.startswith("//"):
        text = "/" + text.lstrip("\\/")

    # 相对路径里的反斜杠也一并转换（Windows 复制过来的相对路径）
    if "\\" in text:
        text = text.replace("\\", "/")
    if text.startswith("~"):
        text = os.path.expanduser(text)
    return os.path.normpath(text)


def ffconcat_path(path: str) -> str:
    """生成 concat 清单里的 `file '...'` 路径部分。

    FFmpeg 的 concat demuxer 要求用正斜杠，且单引号需按 shell 规则转义。
    Windows 上把反斜杠转成 /；POSIX 上保留原生 / 路径，避免误改文件名中
    合法的反斜杠字符。
    """
    value = native_path(path)
    if os.name == "nt":
        value = value.replace("\\", "/")
    return value.replace("'", "'\\''")
