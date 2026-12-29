"""广告起点检测与标记条回归测试（不依赖真实视频文件）。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from PySide6.QtCore import QEvent, QPointF, Qt  # noqa: E402
from PySide6.QtGui import QMouseEvent  # noqa: E402
from PySide6.QtWidgets import QApplication  # noqa: E402

from app.core import ad_detect  # noqa: E402
from app.ui.ad_marker_bar import AdMarkerBar  # noqa: E402
from app.ui.timeline import _Canvas  # noqa: E402


class TestAdDetectCore(unittest.TestCase):
    def test_template_and_highpass(self):
        self.assertEqual(len(ad_detect._TEMPLATES), len(ad_detect._TEMPLATE_KEEP))
        for tpl, tw, th, sparse, st, st2 in ad_detect._TEMPLATES:
            self.assertEqual(len(tpl), (tw - 2) * (th - 2))
            self.assertEqual(len(sparse), min(ad_detect.SPARSE_POINTS, len(tpl)))
            self.assertEqual(ad_detect._correlation(tpl, tpl), 1.0)
        gray = bytes([120] * (ad_detect.ROI_W * ad_detect.ROI_H))
        self.assertEqual(len(ad_detect.roi_highpass(gray)), ad_detect.ROI_FEATURE_LEN)
        self.assertEqual(ad_detect.roi_highpass(b""), [])
        self.assertEqual(ad_detect.badge_score_detail(gray), (0.0, -1, -1, -1))
        self.assertEqual(ad_detect.badge_score(gray), 0.0)

    def test_multiscale_templates_and_temporal_constants(self):
        """跨台字号变化由 0.7/1.0/1.3 三尺度覆盖，并启用时序稳定性判据。"""
        self.assertEqual(ad_detect.TEMPLATE_SCALES, (0.7, 1.0, 1.3))
        self.assertEqual(ad_detect.ROI_REF, (1400, 0, 520, 320))
        self.assertEqual((ad_detect.ROI_W, ad_detect.ROI_H), (208, 128))
        self.assertEqual(ad_detect.THRESHOLD, 0.51)
        self.assertGreaterEqual(ad_detect.TEMPORAL_MIN_HITS, 2)
        base = ad_detect._decode_template(ad_detect._TEMPLATE_SPECS[0][3],
                                          ad_detect._TEMPLATE_SPECS[0][1],
                                          ad_detect._TEMPLATE_SPECS[0][2])
        small, sw, sh = ad_detect._resize_template(
            base, ad_detect._TEMPLATE_SPECS[0][1], ad_detect._TEMPLATE_SPECS[0][2], 0.7)
        self.assertLess(sw, ad_detect._TEMPLATE_SPECS[0][1])
        self.assertLess(sh, ad_detect._TEMPLATE_SPECS[0][2])
        self.assertEqual(len(small), (sw - 2) * (sh - 2))

    def test_sliding_window_tolerates_position_shift(self):
        """同一模板在搜索范围不同位置都应获得满相关，确保角标偏移不漏检。"""
        tpl, tw, th, _, _, _ = ad_detect._TEMPLATES[0]
        bw = ad_detect.ROI_W - 2
        for ox, oy in [(64, 8), (80, 20), (96, 40), (120, 16)]:
            big = [0.0] * ad_detect.ROI_FEATURE_LEN
            for y in range(1, th - 1):
                br = (oy + y - 1) * bw + ox
                tr = (y - 1) * (tw - 2)
                for x in range(1, tw - 1):
                    big[br + x - 1] = tpl[tr + x - 1]
            self.assertAlmostEqual(
                ad_detect._window_correlation(big, tpl, tw, th, ox, oy), 1.0, places=5)

    def test_fast_best_finds_shifted_template(self):
        """积分图粗筛 + 精算在 ±1px 偏移下应接近满相关。"""
        tpl, tw, th, sparse, st, st2 = ad_detect._TEMPLATES[2]  # 小号「广告」
        bw = ad_detect.ROI_W - 2
        for ox, oy in [(64, 8), (104, 22), (110, 26), (130, 40)]:
            big = [0.0] * ad_detect.ROI_FEATURE_LEN
            for y in range(1, th - 1):
                br = (oy + y - 1) * bw + ox
                tr = (y - 1) * (tw - 2)
                for x in range(1, tw - 1):
                    big[br + x - 1] = tpl[tr + x - 1]
            i1, i2 = ad_detect._build_integral(big)
            s, got_x, got_y = ad_detect._fast_best(
                big, tpl, tw, th, sparse, st, st2, i1, i2)
            self.assertAlmostEqual(s, 1.0, places=5)
            self.assertLessEqual(abs(got_x - ox), ad_detect.FINE_RADIUS)
            self.assertLessEqual(abs(got_y - oy), ad_detect.FINE_RADIUS)

    def test_crop_filter_scaling(self):
        self.assertEqual(ad_detect._crop_filter(1920, 1080),
                         "crop=520:320:1400:0,scale=208:128")
        self.assertEqual(ad_detect._crop_filter(960, 540),
                         "crop=260:160:700:0,scale=208:128")

    def test_cache_roundtrip_and_invalidation(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "sample.ts")
            with open(src, "wb") as fh:
                fh.write(b"0" * 1024)
            self.assertIsNone(ad_detect.cached_ad_starts(src))
            ad_detect.save_ad_starts(src, [12.5, 30.0])
            self.assertEqual(ad_detect.cached_ad_starts(src), [12.5, 30.0])
            st = os.stat(src)
            os.utime(src, (st.st_atime, st.st_mtime + 10))
            self.assertIsNone(ad_detect.cached_ad_starts(src))

    def test_step25_sampling_backtrack_and_chunk_boundary(self):
        """验证步长 25 命中后往前逐个回退找起点，且 8 线程分片相位一致。"""
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "sample.ts")
            with open(src, "wb") as fh:
                fh.write(b"0" * 1024)
            frames = [float(i) for i in range(200)]
            ad_set = set(range(20, 31)) | set(range(145, 155))

            def fake_extract(path, t, crop_filter, proc_box=None):
                return bytes([255]) if int(t) in ad_set else bytes([0])

            def fake_score(gray):
                return 1.0 if gray[0] == 255 else 0.0

            orig_extract, orig_score = ad_detect.extract_roi_gray, ad_detect.badge_score_detail
            ad_detect.extract_roi_gray = fake_extract
            ad_detect.badge_score_detail = lambda gray, near=None: (fake_score(gray), 100, 20, 0)
            self.addCleanup(setattr, ad_detect, "extract_roi_gray", orig_extract)
            self.addCleanup(setattr, ad_detect, "badge_score_detail", orig_score)
            starts = ad_detect.detect_ad_starts(src, frames, workers=8, step=25)
            self.assertEqual(starts, [20.0, 145.0])
            self.assertEqual(ad_detect.cached_ad_starts(src), [20.0, 145.0])

    def test_stream_feed_matches_batch_result(self):
        """增量分片喂入与一次性喂入的结果必须逐项一致（步长/回退/去重不变）。"""
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "sample.ts")
            with open(src, "wb") as fh:
                fh.write(b"0" * 1024)
            frames = [float(i) for i in range(300)]
            ad_set = set(range(20, 31)) | set(range(145, 155)) | set(range(240, 255))
            orig_extract, orig_score = ad_detect.extract_roi_gray, ad_detect.badge_score_detail
            ad_detect.extract_roi_gray = lambda p, t, cf, proc_box=None: (
                bytes([255]) if int(t) in ad_set else bytes([0]))
            ad_detect.badge_score_detail = lambda gray, near=None: (
                (1.0, 100, 20, 0) if gray[0] == 255 else (0.0, -1, -1, -1))
            self.addCleanup(setattr, ad_detect, "extract_roi_gray", orig_extract)
            self.addCleanup(setattr, ad_detect, "badge_score_detail", orig_score)

            batch = ad_detect.detect_ad_starts(src, frames, workers=8, step=25)
            ad_detect.save_ad_starts(src, [])
            detector = ad_detect.AdStreamDetector(src, workers=8, step=25)
            for i in range(0, len(frames), 17):
                detector.feed(frames[i:i + 17])
            streamed = detector.finish()
            self.assertEqual(streamed, batch)
            self.assertEqual(ad_detect.cached_ad_starts(src), batch)

    def test_stream_cancel_returns_empty(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "sample.ts")
            with open(src, "wb") as fh:
                fh.write(b"0" * 1024)
            orig_extract, orig_score = ad_detect.extract_roi_gray, ad_detect.badge_score_detail
            ad_detect.extract_roi_gray = lambda *a, **k: bytes([255])
            ad_detect.badge_score_detail = lambda gray, near=None: (1.0, 100, 20, 0)
            self.addCleanup(setattr, ad_detect, "extract_roi_gray", orig_extract)
            self.addCleanup(setattr, ad_detect, "badge_score_detail", orig_score)
            detector = ad_detect.AdStreamDetector(src, workers=2, step=25,
                                                  should_stop=lambda: True)
            detector.feed([float(i) for i in range(100)])
            self.assertEqual(detector.finish(), [])

    def test_temporal_stability_rejects_single_frame_false_positive(self):
        """通用时序判据：单帧偶发命中必须被拒绝，稳定角标才确认起点。"""
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "sample.ts")
            with open(src, "wb") as fh:
                fh.write(b"0" * 1024)
            frames = [float(i) for i in range(100)]
            orig_extract, orig_score = ad_detect.extract_roi_gray, ad_detect.badge_score_detail
            # 仅 t=25 一帧出现角标 -> 时序复核失败，不应标记
            ad_detect.extract_roi_gray = lambda p, t, cf, proc_box=None: (
                bytes([255]) if abs(t - 25) < 0.01 else bytes([0]))
            ad_detect.badge_score_detail = lambda gray, near=None: (
                (1.0, 100, 20, 0) if gray[0] == 255 else (0.0, -1, -1, -1))
            self.addCleanup(setattr, ad_detect, "extract_roi_gray", orig_extract)
            self.addCleanup(setattr, ad_detect, "badge_score_detail", orig_score)
            self.assertEqual(ad_detect.detect_ad_starts(src, frames, workers=2, step=25), [])

            # t=23..27 连续出现 -> 稳定角标，确认起点 23
            ad_detect.extract_roi_gray = lambda p, t, cf, proc_box=None: (
                bytes([255]) if 23 <= t <= 27 else bytes([0]))
            self.assertEqual(ad_detect.detect_ad_starts(src, frames, workers=2, step=25), [23.0])

    def test_cancel_returns_empty_and_no_cache(self):
        import tempfile
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "sample.ts")
            with open(src, "wb") as fh:
                fh.write(b"0" * 1024)
            orig_extract, orig_score = ad_detect.extract_roi_gray, ad_detect.badge_score_detail
            ad_detect.extract_roi_gray = lambda *a, **k: bytes([255])
            ad_detect.badge_score_detail = lambda gray, near=None: (1.0, 100, 20, 0)
            self.addCleanup(setattr, ad_detect, "extract_roi_gray", orig_extract)
            self.addCleanup(setattr, ad_detect, "badge_score_detail", orig_score)
            cp = ad_detect._cache_path(src)
            if os.path.exists(cp):
                os.remove(cp)
            frames = [float(i) for i in range(100)]
            starts = ad_detect.detect_ad_starts(src, frames, workers=2, step=25,
                                                should_stop=lambda: True)
            self.assertEqual(starts, [])


class TestAdMarkerBar(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    def test_click_marker_requests_seek(self):
        canvas = _Canvas()
        canvas.duration = 3600.0
        canvas.zoom = 1.0
        bar = AdMarkerBar(canvas)
        bar.setStarts([120.0, 1800.0])
        self.assertTrue(bar.isVisible())
        got = []
        bar.adSeekRequested.connect(got.append)
        x = canvas.t_to_x(1800.0)
        ev = QMouseEvent(QEvent.Type.MouseButtonPress, QPointF(x, 8),
                         Qt.MouseButton.LeftButton, Qt.MouseButton.LeftButton,
                         Qt.KeyboardModifier.NoModifier)
        bar.mousePressEvent(ev)
        self.assertEqual(got, [1800.0])
        bar.clear()
        self.assertFalse(bar.isVisible())


if __name__ == "__main__":
    unittest.main()
