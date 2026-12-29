"""msgbox 模态询问返回值回归测试（P0：必须在 exec 之后读取 clickedButton）。"""

from __future__ import annotations

import os
import sys
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from PySide6.QtCore import QTimer  # noqa: E402
from PySide6.QtWidgets import QApplication, QMessageBox  # noqa: E402

from app.core.i18n import tr  # noqa: E402
from app.ui import msgbox  # noqa: E402


class TestMsgBox(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def _patch_click(self, button_text: str) -> None:
        """在 exec() 进入事件循环后模拟点击指定文字的按钮，测试结束自动还原。"""
        original = msgbox._exec_and_destroy

        def patched(box: QMessageBox):
            def click():
                target = next((b for b in box.buttons() if b.text() == button_text), None)
                self.assertIsNotNone(target, f"按钮不存在：{button_text}")
                target.click()
            QTimer.singleShot(0, click)
            return original(box)

        msgbox._exec_and_destroy = patched
        self.addCleanup(setattr, msgbox, "_exec_and_destroy", original)

    def test_ask_yes_no_yes(self):
        self._patch_click(tr("是"))
        self.assertTrue(msgbox.ask_yes_no(None, "确认？", "标题"))

    def test_ask_yes_no_no(self):
        self._patch_click(tr("否"))
        self.assertFalse(msgbox.ask_yes_no(None, "确认？", "标题"))

    def test_ask_download(self):
        self._patch_click(tr("立即下载"))
        self.assertEqual(msgbox.ask_download_or_skip(None, "v9.9.9"), "download")

    def test_ask_skip(self):
        self._patch_click(tr("跳过此版本"))
        self.assertEqual(msgbox.ask_download_or_skip(None, "v9.9.9"), "skip")

    def test_ask_later(self):
        self._patch_click(tr("暂不下载"))
        self.assertEqual(msgbox.ask_download_or_skip(None, "v9.9.9"), "later")

    def test_all_msgbox_buttons_centered_during_exec(self):
        """回归：setWindowModality 会重置 centerButtons，exec 期间必须仍为居中。"""
        from PySide6.QtWidgets import QDialogButtonBox

        observed = []

        original = msgbox._exec_and_destroy

        def patched(box: QMessageBox):
            def inspect_and_click():
                button_box = box.findChild(QDialogButtonBox)
                observed.append(bool(button_box and button_box.centerButtons()))
                target = box.buttons()[0] if box.buttons() else None
                self.assertIsNotNone(target)
                target.click()

            QTimer.singleShot(0, inspect_and_click)
            return original(box)

        msgbox._exec_and_destroy = patched
        self.addCleanup(setattr, msgbox, "_exec_and_destroy", original)

        msgbox.show_info(None, "提示", "请先打开视频文件")
        msgbox.show_warning(None, "警告", "测试")
        msgbox.show_about(None, "关于", "测试")
        msgbox.ask_yes_no(None, "确认？", "标题")
        msgbox.ask_download_or_skip(None, "v9.9.9")
        self.assertEqual(observed, [True] * 5)

    def test_export_done_dialog_centered(self):
        """回归：QMessageBox 在 exec 前尺寸未定，长文本导出完成弹窗必须居中到父窗口。"""
        from PySide6.QtWidgets import QWidget
        parent = QWidget()
        parent.resize(1000, 700)
        parent.move(80, 60)
        parent.show()
        self.addCleanup(lambda: (parent.hide(), parent.deleteLater()))
        holder = {"delta": None}
        original = msgbox._exec_and_destroy

        def patched(box: QMessageBox):
            def inspect_and_click():
                pc = parent.frameGeometry().center()
                bc = box.frameGeometry().center()
                holder["delta"] = (abs(bc.x() - pc.x()), abs(bc.y() - pc.y()))
                box.buttons()[0].click()

            QTimer.singleShot(0, inspect_and_click)
            return original(box)

        msgbox._exec_and_destroy = patched
        self.addCleanup(setattr, msgbox, "_exec_and_destroy", original)
        text = "导出完成：\n" + "\n".join(f"D:\\videos\\export_{i:02d}.ts" for i in range(4))
        msgbox.show_info(parent, "完成", text)
        self.assertIsNotNone(holder["delta"])
        self.assertLessEqual(holder["delta"][0], 3)
        self.assertLessEqual(holder["delta"][1], 3)


if __name__ == "__main__":
    unittest.main()
