"""统一消息框：按钮文字显式跟随界面语言，并居中显示。

Qt 的 QMessageBox.information()/warning()/about() 静态方法会使用 Qt 自带的
按钮文字（通常为英文 OK），不受本程序 i18n 控制；同时按钮默认靠右。这里统一
用 NoButton + 手动添加本地化按钮，并开启 QDialogButtonBox 的居中布局。
"""

from __future__ import annotations

from PySide6.QtCore import QEvent, QObject, Qt, QTimer
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QMessageBox, QWidget

from ..core.i18n import tr


def _center_buttons(box: QMessageBox) -> None:
    """确保 QMessageBox 的按钮盒居中。

    关键：Qt 的 QMessageBox.setWindowModality() 会把 buttonBox 的 centerButtons
    重置为 False（即使设置为 WindowModal 或 NonModal 都会触发），因此必须在
    设置模态之后、进入 exec() 之前再次调用本函数；否则 Windows 上「确定 /
    是 / 否」仍会靠右显示。
    """
    button_box = box.findChild(QDialogButtonBox)
    if button_box is not None:
        button_box.setCenterButtons(True)


def _make_box(
    parent: QWidget | None, icon: QMessageBox.Icon, title: str, text: str
) -> QMessageBox:
    box = QMessageBox(icon, title, text, QMessageBox.StandardButton.NoButton, parent)
    # 必须先设模态，再开居中；顺序反了会被 setWindowModality 覆盖。
    box.setWindowModality(Qt.WindowModality.WindowModal)
    _center_buttons(box)
    return box


def center_dialog(dialog: QWidget) -> None:
    """将弹窗几何居中到父窗口；无可见父窗口时居中到当前屏幕可用区域。

    Qt 默认只对部分对话框自动居中，多屏或父窗口移动后容易偏移。统一在
    exec()/show() 之前显式居中，并限制在屏幕可用区域内。
    """
    # 关键：QMessageBox 在未 show() 前 frameGeometry() 仍是默认 100x30，
    # 直接用它算中心会在 exec() 展开为真实尺寸后向右下偏移（长文本尤明显）。
    # 先按布局调整尺寸，再由 Show 事件后的 _CenterOnShowFilter 精确复核一次。
    if not dialog.isVisible():
        dialog.ensurePolished()
        dialog.adjustSize()
    parent = dialog.parentWidget()
    screen = dialog.screen() or QApplication.primaryScreen()
    if parent is not None and parent.isVisible():
        center = parent.frameGeometry().center()
    elif screen is not None:
        center = screen.availableGeometry().center()
    else:
        return
    rect = dialog.frameGeometry()
    rect.moveCenter(center)
    if screen is not None:
        area = screen.availableGeometry()
        rect.moveLeft(max(area.left(), min(rect.left(), area.right() - rect.width())))
        rect.moveTop(max(area.top(), min(rect.top(), area.bottom() - rect.height())))
    dialog.move(rect.topLeft())


class CenterOnShow:
    """QDialog mixin：每次显示前居中到父窗口，保证所有弹窗位置一致。"""

    def showEvent(self, event) -> None:  # noqa: N802 - Qt 回调
        super().showEvent(event)
        center_dialog(self)


class _CenterOnShowFilter(QObject):
    """QMessageBox 显示事件后的二次居中：此时 frameGeometry 已含标题栏与真实尺寸。"""

    def eventFilter(self, obj, event) -> bool:
        if event.type() == QEvent.Type.Show:
            def _recenter():
                try:
                    center_dialog(obj)
                except RuntimeError:
                    pass
            QTimer.singleShot(0, _recenter)
        return False


def _exec_and_destroy(box: QMessageBox):
    """运行模态框并立即销毁，返回用户点击的按钮。

    QMessageBox.exec() 结束只是隐藏对话框，对象仍挂在 parent 上；连续弹窗
    时上一次的模态状态可能干扰下一次显示。统一限定为窗口模态并在 exec 返回后
    强制 hide + deleteLater + processEvents。

    必须在 ``box.exec()`` 之后读取 ``clickedButton()`` —— exec 之前它恒为 None，
    返回值必须在这里取出后再销毁对象。
    """
    # 所有按钮已添加完毕，再兜底居中一次（防止 addButton/模态切换重置布局）
    _center_buttons(box)
    center_dialog(box)
    box.installEventFilter(_CenterOnShowFilter(box))
    box.exec()
    clicked = box.clickedButton()
    box.hide()
    box.deleteLater()
    QApplication.processEvents()
    return clicked


def show_info(parent: QWidget | None, title: str, text: str) -> None:
    box = _make_box(parent, QMessageBox.Icon.Information, title, text)
    ok = box.addButton(tr("确定"), QMessageBox.ButtonRole.AcceptRole)
    box.setDefaultButton(ok)
    _exec_and_destroy(box)


def show_warning(parent: QWidget | None, title: str, text: str) -> None:
    box = _make_box(parent, QMessageBox.Icon.Warning, title, text)
    ok = box.addButton(tr("确定"), QMessageBox.ButtonRole.AcceptRole)
    box.setDefaultButton(ok)
    _exec_and_destroy(box)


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
    clicked = _exec_and_destroy(box)
    return clicked is btn_yes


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
    clicked = _exec_and_destroy(box)
    return "download" if clicked is btn_download else ("skip" if clicked is btn_skip else "later")


def show_about(parent: QWidget | None, title: str, text: str) -> None:
    """关于对话框：本地化「确定」按钮并居中。

    用 NoIcon 而非 Information：Windows 上带标准图标的 QMessageBox 弹出时会
    触发系统声音方案里的提示音（Information → Asterisk），这里不需要提示音。
    """
    box = _make_box(parent, QMessageBox.Icon.NoIcon, title, text)
    ok = box.addButton(tr("确定"), QMessageBox.ButtonRole.AcceptRole)
    box.setDefaultButton(ok)
    _exec_and_destroy(box)
