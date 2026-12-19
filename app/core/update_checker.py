"""在线更新检查与下载（v1.1.5）。

参考 CXPurePlayer 的同名模块：GitHub Releases API 取最新版，比较版本后
下载 Windows x64 EXE 到 EXE 同目录，再询问是否退出并启动新版。网络操作
全部放到 QThread，绝不阻塞 UI；TLS 校验始终开启，证书失败时仅绕过系统
代理重试一次（不关闭校验）。
"""

from __future__ import annotations

import json
import os
import re
import ssl
import sys
import urllib.request

from PySide6.QtCore import QThread, Signal

from .i18n import tr
from .logger import log_error, log_info
from ..version import APP_VERSION_TAG

# 项目仓库固定为 CXVideoCutter，无需用户配置。
_REPO_OWNER = "chenxu0818"
_REPO_NAME = "CXVideoCutter"
_RELEASES_URL = (
    f"https://api.github.com/repos/{_REPO_OWNER}/{_REPO_NAME}/releases/latest"
)
REPO_URL = f"https://github.com/{_REPO_OWNER}/{_REPO_NAME}"


def version_tuple(text: str) -> tuple:
    """把 v1.1.5 这类标签转成可比较的数字元组 (1, 1, 1)。"""
    parts = re.findall(r"\d+", text or "")
    return tuple(int(part) for part in parts[:3]) if parts else (0,)


def download_dir() -> str:
    """更新包下载目录：打包版为 EXE 同目录，源码版为项目根。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def is_cert_error(exc: BaseException) -> bool:
    """识别嵌套在 urllib 异常里的 TLS 校验失败。"""
    current = exc
    seen: set[int] = set()
    while current is not None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, ssl.SSLCertVerificationError):
            return True
        if "CERTIFICATE_VERIFY_FAILED" in str(current):
            return True
        current = current.__cause__ or current.__context__
    return False


def build_opener(use_proxy: bool):
    """仅控制是否使用系统代理；从不关闭 TLS 校验。"""
    handlers = []
    if not use_proxy:
        handlers.append(urllib.request.ProxyHandler({}))
    return urllib.request.build_opener(*handlers)


def request(url: str) -> urllib.request.Request:
    return urllib.request.Request(url, headers={"User-Agent": "CXVideoCutter"})


def windows_asset(data: dict) -> tuple[str, str]:
    """从 Release 数据中挑出 Windows x64 EXE 资产。"""
    for asset in data.get("assets") or []:
        name = str(asset.get("name") or "")
        lowered = name.lower()
        if lowered.endswith(".exe") and (
            "win-x64" in lowered or "win64" in lowered or "windows" in lowered
        ):
            return str(asset.get("browser_download_url") or ""), name
    return "", ""


class UpdateChecker(QThread):
    """检查最新版本。result: (kind, text)；found: (tag, url, asset_name)。"""

    result = Signal(str, str)
    found = Signal(str, str, str)

    def _fetch(self, use_proxy: bool) -> dict:
        with build_opener(use_proxy).open(request(_RELEASES_URL), timeout=12) as response:
            return json.loads(response.read().decode("utf-8"))

    def run(self) -> None:
        try:
            try:
                data = self._fetch(True)
            except Exception as exc:
                if not is_cert_error(exc):
                    raise
                log_info("[更新] 证书校验失败，绕过系统代理重试一次（不关闭校验）")
                data = self._fetch(False)
            latest = str(data.get("tag_name") or "").strip()
            if not latest:
                raise ValueError("no release found")
            if version_tuple(latest) > version_tuple(APP_VERSION_TAG):
                url, asset_name = windows_asset(data)
                self.result.emit("warning", tr("发现新版本") + f"：{latest}")
                self.found.emit(latest, url, asset_name)
            else:
                self.result.emit("success", tr("已是最新版本"))
        except Exception as exc:
            log_error(f"[更新] 检查失败：{exc}")
            if is_cert_error(exc):
                self.result.emit("cert", tr("证书验证失败"))
            else:
                self.result.emit("error", tr("检查更新失败").format(error=str(exc)))


class UpdateDownloader(QThread):
    """把新版 EXE 下载到同目录。进度 0-100，完成后给出保存路径。"""

    progress = Signal(int)
    finished_ok = Signal(str)
    failed = Signal(str)

    def __init__(self, url: str, target: str, parent=None):
        super().__init__(parent)
        self.url = url
        self.target = target
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def _open(self, use_proxy: bool):
        return build_opener(use_proxy).open(request(self.url), timeout=60)

    def run(self) -> None:
        temp = self.target + ".part"
        try:
            try:
                response = self._open(True)
            except Exception as exc:
                if not is_cert_error(exc):
                    raise
                log_info("[更新] 下载证书校验失败，绕过系统代理重试一次")
                response = self._open(False)
            with response:
                total = int(response.headers.get("Content-Length") or 0)
                received = 0
                with open(temp, "wb") as handle:
                    while not self._cancelled:
                        chunk = response.read(256 * 1024)
                        if not chunk:
                            break
                        handle.write(chunk)
                        received += len(chunk)
                        if total > 0:
                            self.progress.emit(min(100, int(received * 100 / total)))
            if self._cancelled:
                self._cleanup(temp)
                return
            os.replace(temp, self.target)
            log_info(f"[更新] 下载完成：{self.target}")
            self.finished_ok.emit(self.target)
        except Exception as exc:
            self._cleanup(temp)
            log_error(f"[更新] 下载失败：{exc}")
            if is_cert_error(exc):
                self.failed.emit(tr("证书验证失败"))
            else:
                self.failed.emit(tr("下载失败").format(error=str(exc)))

    @staticmethod
    def _cleanup(path: str) -> None:
        try:
            if os.path.exists(path):
                os.remove(path)
        except OSError:
            pass
