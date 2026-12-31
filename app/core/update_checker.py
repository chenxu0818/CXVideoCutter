"""在线更新检查与下载（v1.1.6）。

参考 CXPurePlayer 的同名模块：GitHub Releases API 取最新版，比较版本后按
当前操作系统与 CPU 架构挑选对应平台的安装包（Windows x64 / Windows ARM64 /
macOS Apple Silicon），校验官方 SHA256（Release 资产 digest）后下载到 EXE
同目录，再询问是否退出并启动新版。网络操作全部放到 QThread，绝不阻塞 UI；
TLS 校验始终开启，证书失败时仅绕过系统代理重试一次（不关闭校验）。
"""

from __future__ import annotations

import hashlib
import json
import os
import platform
import re
import shutil
import ssl
import sys
import urllib.request
import zipfile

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
    """把 v1.1.6 这类标签转成可比较的数字元组 (1, 1, 6)。"""
    parts = re.findall(r"\d+", text or "")
    return tuple(int(part) for part in parts[:3]) if parts else (0,)


def download_dir() -> str:
    """更新包下载目录：打包版为 EXE 同目录，源码版为项目根。"""
    if getattr(sys, "frozen", False):
        return os.path.dirname(os.path.abspath(sys.executable))
    return os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))


def platform_key() -> tuple[str, str] | None:
    """返回当前平台对应的 (系统标识, 架构标识)，无匹配时返回 None。"""
    machine = platform.machine().lower()
    if sys.platform == "win32":
        if machine in ("amd64", "x86_64", "x64"):
            return "win", "x64"
        if machine in ("arm64", "aarch64"):
            return "win", "arm64"
    elif sys.platform == "darwin":
        if machine in ("arm64", "aarch64"):
            return "macos", "arm64"
        if machine in ("x86_64", "amd64"):
            return "macos", "x64"
    return None


def asset_sha256(asset: dict) -> str:
    """从 GitHub Release 资产的 digest 字段提取 sha256 十六进制串。"""
    digest = str(asset.get("digest") or "").strip().lower()
    if digest.startswith("sha256:"):
        value = digest.split(":", 1)[1].strip()
        if re.fullmatch(r"[0-9a-f]{64}", value):
            return value
    return ""


def platform_asset(data: dict) -> dict | None:
    """按当前平台从 Release 数据中挑出对应资产；找不到返回 None。"""
    key = platform_key()
    if key is None:
        return None
    os_name, arch = key
    is_windows = os_name == "win"
    ext = ".exe" if is_windows else ".zip"
    assets = data.get("assets") or []

    # 精确匹配：<os>-<arch>，例如 win-x64 / win-arm64 / macos-arm64
    for asset in assets:
        name = str(asset.get("name") or "").lower()
        if name.endswith(ext) and f"{os_name}-{arch}" in name:
            return asset
    # 回退：名字同时包含系统与架构标识
    for asset in assets:
        name = str(asset.get("name") or "").lower()
        if (name.endswith(ext) and os_name in name and arch in name
                and (not is_windows or "arm64" not in name or arch == "arm64")):
            return asset
    return None


def extract_macos_zip(zip_path: str) -> str:
    """安全解压 macOS 更新包（.zip），返回解压后的 .app 绝对路径。"""
    target_dir = os.path.dirname(os.path.abspath(zip_path))
    app_name = ""
    with zipfile.ZipFile(zip_path) as zf:
        top_level = {name.split("/", 1)[0] for name in zf.namelist() if name}
        apps = [name for name in top_level if name.endswith(".app")]
        if not apps:
            raise ValueError("zip does not contain a .app bundle")
        app_name = apps[0]
        # 防止 Zip Slip 路径穿越
        for info in zf.infolist():
            norm = os.path.normpath(info.filename)
            if os.path.isabs(norm) or norm.startswith("..") or norm.startswith(".." + os.sep):
                raise ValueError("unsafe path in zip: " + info.filename)
        app_path = os.path.join(target_dir, app_name)
        if os.path.isdir(app_path):
            shutil.rmtree(app_path)
        zf.extractall(target_dir)
    return app_path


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


class UpdateChecker(QThread):
    """检查最新版本。result: (kind, text)；found: (tag, url, asset_name, sha256)。"""

    result = Signal(str, str)
    found = Signal(str, str, str, str)

    def __init__(self, parent=None):
        super().__init__(parent)
        self._cancelled = False

    def cancel(self) -> None:
        self._cancelled = True

    def _fetch(self, use_proxy: bool) -> dict:
        with build_opener(use_proxy).open(request(_RELEASES_URL), timeout=12) as response:
            return json.loads(response.read().decode("utf-8"))

    def run(self) -> None:
        try:
            try:
                data = self._fetch(True)
            except Exception as exc:
                if self._cancelled:
                    return
                if not is_cert_error(exc):
                    raise
                log_info("[更新] 证书校验失败，绕过系统代理重试一次（不关闭校验）")
                data = self._fetch(False)
            if self._cancelled:
                return
            latest = str(data.get("tag_name") or "").strip()
            if not latest:
                raise ValueError("no release found")
            if version_tuple(latest) > version_tuple(APP_VERSION_TAG):
                asset = platform_asset(data)
                url = str(asset.get("browser_download_url") or "") if asset else ""
                name = str(asset.get("name") or "") if asset else ""
                digest = asset_sha256(asset) if asset else ""
                log_info(f"[更新] 发现新版本 {latest}，平台资产={name or '(无)'}，sha256={digest[:12] or '(无)'}")
                self.result.emit("warning", tr("发现新版本") + f"：{latest}")
                self.found.emit(latest, url, name, digest)
            else:
                self.result.emit("success", tr("已是最新版本"))
        except Exception as exc:
            if self._cancelled:
                return
            log_error(f"[更新] 检查失败：{exc}")
            if is_cert_error(exc):
                self.result.emit("cert", tr("证书验证失败"))
            else:
                self.result.emit("error", tr("检查更新失败").format(error=str(exc)))


class UpdateDownloader(QThread):
    """把对应平台的新版安装包下载到同目录，并校验官方 SHA256。"""

    progress = Signal(int)
    finished_ok = Signal(str)
    failed = Signal(str)

    def __init__(self, url: str, target: str, expected_sha256: str = "", parent=None):
        super().__init__(parent)
        self.url = url
        self.target = target
        self.expected_sha256 = (expected_sha256 or "").strip().lower()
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
                hasher = hashlib.sha256()
                with open(temp, "wb") as handle:
                    while not self._cancelled:
                        chunk = response.read(256 * 1024)
                        if not chunk:
                            break
                        handle.write(chunk)
                        hasher.update(chunk)
                        received += len(chunk)
                        if total > 0:
                            self.progress.emit(min(100, int(received * 100 / total)))
            if self._cancelled:
                self._cleanup(temp)
                return
            if total > 0 and received != total:
                raise IOError(f"incomplete download: {received} / {total} bytes")
            actual = hasher.hexdigest()
            # 官方 Release 资产必须提供 digest；缺少摘要时不再静默放行，
            # 否则下载到错误或被替换的安装包也无法察觉。
            if not self.expected_sha256:
                log_error("[更新] 官方未提供 SHA256 摘要，拒绝安装下载包")
                self._cleanup(temp)
                self.failed.emit(tr("下载缺少摘要"))
                return
            if actual != self.expected_sha256:
                log_error(f"[更新] SHA256 不匹配：期望 {self.expected_sha256}，实际 {actual}")
                self._cleanup(temp)
                self.failed.emit(tr("下载校验失败"))
                return
            os.replace(temp, self.target)
            log_info(f"[更新] 下载完成（SHA256 校验通过）：{self.target}")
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
