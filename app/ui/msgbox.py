"""统一消息框：按钮文字显式跟随界面语言，并居中显示。

Qt 的 QMessageBox.information()/warning()/about() 静态方法会使用 Qt 自带的
按钮文字（通常为英文 OK），不受本程序 i18n 控制；同时按钮默认靠右。这里统一
用 NoButton + 手动添加本地化按钮，并开启 QDialogButtonBox 的居中布局。
"""

from __future__ import annotations

from PySide6.QtCore import Qt
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QMessageBox, QWidget

from ..core.i18n import tr


def _make_box(
    parent: QWidget | None, icon: QMessageBox.Icon, title: str, text: str
) -> QMessageBox:
    box = QMessageBox(icon, title, text, QMessageBox.StandardButton.NoButton, parent)
    button_box = box.findChild(QDialogButtonBox)
    if button_box is not None:
        button_box.setCenterButtons(True)
    return box


def show_info(parent: QWidget | None, title: str, text: str) -> None:
    box = _make_box(parent, QMessageBox.Icon.Information, title, text)
    ok = box.addButton(tr("确定"), QMessageBox.ButtonRole.AcceptRole)
    box.setDefaultButton(ok)
    box.exec()


def show_warning(parent: QWidget | None, title: str, text: str) -> None:
    box = _make_box(parent, QMessageBox.Icon.Warning, title, text)
    ok = box.addButton(tr("确定"), QMessageBox.ButtonRole.AcceptRole)
    box.setDefaultButton(ok)
    box.exec()


def ask_yes_no(
    parent: QWidget | None, text: str, title: str | None = None,
    default_yes: bool = False,
) -> bool:
    box = _make_box(
        parent, QMessageBox.Icon.Question, title or tr("提示"), text
    )
    btn_yes = box.addButton(tr("是"), QMessageBox.ButtonRole.YesRole)
    btn_no = box.addButton(tr("否"), QMessageBox.ButtonRole.NoRole)
    box.setDefaultButton(btn_yes if default_yes else btn_no)
    # 连续打开视频时，前一次模态框 exec() 结束只是隐藏、并未销毁，仍挂在
    # parent 上。第二次 exec() 新框时若焦点/模态栈残留，新框可能不显示。
    # 这里限制为窗口模态、并强制销毁本次对象，保证每次问询都是干净的模态循环。
    box.setWindowModality(Qt.WindowModality.WindowModal)
    box.exec()
    clicked = box.clickedButton() is btn_yes
    box.hide()
    box.deleteLater()
    QApplication.processEvents()
    return clicked


def ask_download_or_skip(
    parent: QWidget | None, version: str
) -> str:
    """发现新版本时的三选一询问：返回 download / skip / later。"""
    box = _make_box(
        parent, QMessageBox.Icon.Question, tr("发现新版本"),
        tr("发现新版本下载询问").format(version=version),
    )
    btn_download = box.addButton(tr("立即下载"), QMessageBox.ButtonRole.YesRole)
    btn_skip = box.addButton(tr("跳过此版本"), QMessageBox.ButtonRole.NoRole)
    box.addButton(tr("暂不下载"), QMessageBox.ButtonRole.RejectRole)
    box.setDefaultButton(btn_download)
    box.setWindowModality(Qt.WindowModality.WindowModal)
    box.exec()
    clicked = box.clickedButton()
    result = "download" if clicked is btn_download else ("skip" if clicked is btn_skip else "later")
    box.hide()
    box.deleteLater()
    QApplication.processEvents()
    return result


def show_about(parent: QWidget | None, title: str, text: str) -> None:
    """关于对话框：本地化「确定」按钮并居中。

    用 NoIcon 而非 Information：Windows 上带标准图标的 QMessageBox 弹出时会
    触发系统声音方案里的提示音（Information → Asterisk），这里不需要提示音。
    """
    box = _make_box(parent, QMessageBox.Icon.NoIcon, title, text)
    ok = box.addButton(tr("确定"), QMessageBox.ButtonRole.AcceptRole)
    box.setDefaultButton(ok)
    box.exec()
