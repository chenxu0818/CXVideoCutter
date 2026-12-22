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
    CleanupEntry, CACHE_DIR_NAMES, CACHE_FILE_PREFIXES, _is_our_cache_name,
    cache_entries, can_open_file, format_size, is_expired,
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


if __name__ == "__main__":
    unittest.main()
