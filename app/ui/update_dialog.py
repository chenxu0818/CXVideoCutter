"""更新弹窗：显示当前版本与 GitHub 地址，并在弹窗内检查 / 下载新版。

参考 CXPurePlayer 的同名弹窗：仓库地址 + 检查更新按钮 + 状态提示。
检查与下载全部在 QThread 中完成，状态直接显示在本弹窗内；支持按平台选择
安装包、SHA256 校验，以及「跳过此版本」。
"""

from __future__ import annotations

import os
import sys

from PySide6.QtCore import QProcess, QTimer
from PySide6.QtWidgets import (
    QDialog, QDialogButtonBox, QFormLayout, QLabel, QLineEdit,
    QPushButton, QVBoxLayout,
)

from ..core.i18n import tr
from ..core.settings import AppSettings
from ..core.ui_scale import ui_px
from ..core.update_checker import (
    REPO_URL, UpdateChecker, UpdateDownloader, download_dir, extract_macos_zip,
)
from ..version import APP_VERSION_TAG
from .msgbox import CenterOnShow, ask_download_or_skip, ask_yes_no, show_warning

# closeEvent 时若网络线程仍阻塞在 socket 上，脱离 parent 并保活到自然结束，
# 避免销毁仍在运行的 QThread 触发崩溃。
_LINGERING_THREADS: list = []


def _keep_alive_until_finished(thread) -> None:
    thread.setParent(None)
    _LINGERING_THREADS.append(thread)
    thread.finished.connect(lambda: _LINGERING_THREADS.remove(thread)
                            if thread in _LINGERING_THREADS else None)


class UpdateDialog(CenterOnShow, QDialog):
    """帮助 → 更新：当前版本 / GitHub 地址 / 检查更新。"""

    def __init__(self, parent=None):
        super().__init__(parent)
        self.setWindowTitle(tr("更新"))
        # 固定大小：不随内容或用户拖动拉伸
        self.setFixedSize(ui_px(420), ui_px(176))

        self.app_settings = AppSettings()
        self._checker: UpdateChecker | None = None
        self._downloader: UpdateDownloader | None = None

        layout = QVBoxLayout(self)
        layout.setContentsMargins(24, 20, 24, 18)
        layout.setSpacing(10)

        fields = QFormLayout()
        fields.setContentsMargins(0, 0, 0, 0)
        fields.setSpacing(6)
        fields.addRow(tr("当前版本"), QLabel(APP_VERSION_TAG))
        repo_edit = QLineEdit(REPO_URL)
        repo_edit.setReadOnly(True)
        repo_edit.setCursorPosition(0)
        repo_edit.setToolTip(REPO_URL)
        fields.addRow(tr("GitHub 地址"), repo_edit)
        layout.addLayout(fields)

        self.status = QLabel("")
        self.status.setWordWrap(True)
        self.status.setMinimumHeight(46)
        layout.addWidget(self.status)

        check = QPushButton(tr("检查更新"))
        check.setObjectName("primaryButton")
        check.clicked.connect(self._check)
        close = QPushButton(tr("关闭"))
        close.clicked.connect(self.reject)
        box = QDialogButtonBox()
        box.addButton(check, QDialogButtonBox.ButtonRole.AcceptRole)
        box.addButton(close, QDialogButtonBox.ButtonRole.RejectRole)
        box.setCenterButtons(True)
        layout.addWidget(box)

    def retranslate(self) -> None:
        self.setWindowTitle(tr("更新"))

    # ---------- 检查 ----------
    def _check(self) -> None:
        if self._checker is not None and self._checker.isRunning():
            return
        self.status.setText(tr("正在检查更新"))
        checker = UpdateChecker(self)
        checker.result.connect(self._on_result)
        checker.found.connect(self._on_found)
        self._checker = checker
        checker.start()

    def _on_result(self, kind: str, message: str) -> None:
        self.status.setText(message)
        if kind in ("cert", "error"):
            show_warning(self, tr("更新"), message)

    # ---------- 下载 ----------
    def _on_found(self, version: str, url: str, asset_name: str, digest: str) -> None:
        if version == self.app_settings.skipped_update():
            self.status.setText(tr("已跳过此版本") + f"：{version}")
            return
        # 先确认当前平台有可用资产，再弹下载询问，避免 Intel Mac 先被问一遍再报不支持
        if not url or not asset_name:
            show_warning(self, tr("更新"), tr("不支持的更新平台"))
            return
        choice = ask_download_or_skip(self, version)
        if choice == "skip":
            self.app_settings.set_skipped_update(version)
            self.status.setText(tr("已跳过此版本") + f"：{version}")
            return
        if choice != "download":
            return

        target = os.path.join(download_dir(), asset_name)
        self.status.setText(tr("正在下载更新"))
        downloader = UpdateDownloader(url, target, digest, self)
        downloader.progress.connect(
            lambda percent: self.status.setText(
                tr("正在下载更新百分比").format(percent=percent)
            )
        )
        downloader.finished_ok.connect(self._on_downloaded)
        downloader.failed.connect(self._on_download_failed)
        self._downloader = downloader
        downloader.start()

    def _on_download_failed(self, message: str) -> None:
        self.status.setText(message)
        show_warning(self, tr("更新"), message)

    def _on_downloaded(self, path: str) -> None:
        if path.lower().endswith(".zip"):
            try:
                app_path = extract_macos_zip(path)
            except Exception as exc:
                message = tr("更新包解压失败").format(error=str(exc))
                self.status.setText(message)
                show_warning(self, tr("更新"), message)
                return
            self.status.setText(tr("更新已下载").format(path=app_path))
            if not ask_yes_no(self, tr("macOS 更新包已解压"), tr("打开新版本"), default_yes=True):
                return
            started = QProcess.startDetached("open", ["-a", app_path])
            launched_path = app_path
        else:
            self.status.setText(tr("更新已下载").format(path=path))
            if not ask_yes_no(self, tr("打开新版本询问"), tr("打开新版本"), default_yes=True):
                return
            started = QProcess.startDetached(path, [], os.path.dirname(path))
            launched_path = path
        if not started:
            message = tr("新版启动失败").format(path=launched_path)
            self.status.setText(message)
            show_warning(self, tr("更新"), message)
            return
        # 新版已成功拉起后延迟一小段时间再退出旧版：既避免文件占用，
        # 又不会在新版启动失败时把旧版一并关掉。
        from PySide6.QtWidgets import QApplication
        QTimer.singleShot(1500, QApplication.instance().quit)

    # ---------- 生命周期 ----------
    def closeEvent(self, event) -> None:  # noqa: N802 - Qt 回调
        downloader = self._downloader
        if downloader is not None and downloader.isRunning():
            downloader.cancel()
            downloader.wait(3000)
            if downloader.isRunning():
                _keep_alive_until_finished(downloader)
        checker = self._checker
        if checker is not None and checker.isRunning():
            checker.cancel()
            checker.wait(3000)
            if checker.isRunning():
                _keep_alive_until_finished(checker)
        super().closeEvent(event)
