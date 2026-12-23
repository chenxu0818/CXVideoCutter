"""缓存/日志清理与统一缩放/缓存规则回归测试。"""

from __future__ import annotations

import os
import sys
import tempfile
import time
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app.core import cache_cleanup, cleanup, ui_scale  # noqa: E402
from app.core.cleanup import (  # noqa: E402
    CleanupEntry, CACHE_DIR_NAMES, CACHE_FILE_PREFIXES, _is_mei_cache,
    _is_our_cache_name, _validate_removable, cache_entries, cache_root,
    can_open_file, format_size, is_expired, log_root, remove_entry,
)


class TestSingleSourceRules(unittest.TestCase):
    def test_auto_cleanup_reuses_manual_cleanup_constants(self):
        self.assertIs(cache_cleanup.CACHE_DIR_NAMES, CACHE_DIR_NAMES)
        self.assertIs(cache_cleanup.CACHE_FILE_PREFIXES, CACHE_FILE_PREFIXES)
        self.assertIs(cache_cleanup.is_expired, is_expired)

    def test_cache_name_isolation(self):
        self.assertTrue(_is_our_cache_name("cxvc-keyframes"))
        self.assertTrue(_is_our_cache_name("cxvc_preview_frame_1.png"))
        self.assertTrue(_is_our_cache_name("cx-video-cutter-thumbs"))
        # CXPurePlayer 的缓存绝不误列
        self.assertFalse(_is_our_cache_name("cxp_cache"))
        self.assertFalse(_is_our_cache_name("cx_cache"))
        self.assertFalse(_is_our_cache_name("cxp_recent"))

    def test_is_expired(self):
        now = time.time()
        with tempfile.TemporaryDirectory() as td:
            old = os.path.join(td, "old")
            new = os.path.join(td, "new")
            open(old, "wb").close()
            open(new, "wb").close()
            os.utime(old, (now - 10 * 86400, now - 10 * 86400))
            os.utime(new, (now + 3600, now + 3600))
            self.assertTrue(is_expired(old, now - 7 * 86400))
            self.assertFalse(is_expired(new, now - 7 * 86400))


class TestCleanupHelpers(unittest.TestCase):
    def test_cache_entries_no_cxpureplayer(self):
        entries = cache_entries()
        bad = [e.name for e in entries
               if e.name.startswith(("cxp_", "cx_"))]
        self.assertEqual(bad, [])

    def test_can_open_file(self):
        with tempfile.TemporaryDirectory() as td:
            log = CleanupEntry("a.log", os.path.join(td, "a.log"), False, 100)
            png = CleanupEntry("a.png", os.path.join(td, "a.png"), False, 100)
            big = CleanupEntry("big.log", os.path.join(td, "big.log"), False,
                               cleanup.OPEN_FILE_LIMIT + 1)
            folder = CleanupEntry("cxvc-keyframes", td, True, 100)
            self.assertTrue(can_open_file(log))
            self.assertFalse(can_open_file(png))
            self.assertFalse(can_open_file(big))
            self.assertFalse(can_open_file(folder))

    def test_format_size(self):
        self.assertEqual(format_size(0), "0 B")
        self.assertEqual(format_size(1024), "1.0 KB")
        self.assertEqual(format_size(1024 ** 2), "1.0 MB")

    def test_mei_cache_strict_ownership(self):
        with tempfile.TemporaryDirectory() as td:
            base = os.path.join(td, "_MEI000001")
            os.makedirs(os.path.join(base, "ffmpeg"))
            os.makedirs(os.path.join(base, "app", "resources"))
            open(os.path.join(base, "base_library.zip"), "wb").close()
            open(os.path.join(base, "ffmpeg", "ffmpeg.exe"), "wb").close()
            open(os.path.join(base, "ffmpeg", "ffprobe.exe"), "wb").close()
            open(os.path.join(base, "app", "resources", "icon.ico"), "wb").close()
            self.assertTrue(_is_mei_cache("_MEI000001", base))
            # 只有 ffmpeg 而无项目图标/ffprobe 的其他 PyInstaller 软件不得误判
            os.remove(os.path.join(base, "app", "resources", "icon.ico"))
            self.assertFalse(_is_mei_cache("_MEI000001", base))
            os.makedirs(os.path.join(base, "bin"), exist_ok=True)
            open(os.path.join(base, "bin", "libmpv-2.dll"), "wb").close()
            open(os.path.join(base, "app", "resources", "icon.ico"), "wb").close()
            self.assertFalse(_is_mei_cache("_MEI000001", base))

    def test_remove_entry_rejects_foreign_and_traversal(self):
        foreign = CleanupEntry("cxp_cache", os.path.join(cache_root(), "cxp_cache"), True, 0)
        with self.assertRaises(RuntimeError):
            remove_entry(foreign)
        traversal = CleanupEntry("x", os.path.join(cache_root(), "..", "important.txt"), False, 0)
        with self.assertRaises(RuntimeError):
            remove_entry(traversal)
        outside = CleanupEntry("a.log", os.path.join(tempfile.gettempdir(), "a.log"), False, 0)
        with self.assertRaises(RuntimeError):
            remove_entry(outside)
        # 真正的日志条目可通过校验（不存在时返回空串，视为已删除）
        entry = CleanupEntry("a.log", os.path.join(log_root(), "a.log"), False, 0)
        self.assertEqual(_validate_removable(entry), "")


class TestUiScaleSingleEntry(unittest.TestCase):
    def test_factor_and_ui_px_share_metrics(self):
        from PySide6.QtWidgets import QApplication
        _app = QApplication.instance() or QApplication([])

        class _StubSettings:
            def ui_scale_mode(self) -> str:
                return ui_scale.MANUAL
            def ui_scale_percent(self) -> int:
                return 125

        m = ui_scale.init_metrics(_StubSettings())
        self.assertIs(ui_scale.ensure_metrics(), m)
        self.assertEqual(ui_scale.factor(), 1.25)
        self.assertEqual(ui_scale.ui_px(100), 125)
        self.assertEqual(ui_scale.scale_stylesheet("width: 10px;"), "width: 12px;")


class TestMeiCacheCrossPlatform(unittest.TestCase):
    def test_macos_style_mei_recognized(self):
        with tempfile.TemporaryDirectory() as td:
            base = os.path.join(td, "_MEI123456")
            os.makedirs(os.path.join(base, "ffmpeg"))
            os.makedirs(os.path.join(base, "app", "resources"))
            for rel in ("base_library.zip", "ffmpeg/ffmpeg", "ffmpeg/ffprobe",
                        "app/resources/icon.icns"):
                open(os.path.join(base, rel), "wb").close()
            self.assertTrue(_is_mei_cache("_MEI123456", base))
            # 缺 ffprobe 时拒绝（避免误列其他 PyInstaller 软件）
            os.remove(os.path.join(base, "ffmpeg", "ffprobe"))
            self.assertFalse(_is_mei_cache("_MEI123456", base))


if __name__ == "__main__":
    unittest.main()
