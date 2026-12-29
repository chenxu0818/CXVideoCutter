"""关键帧流式产出与广告 pipeline 增量喂入回归测试。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from PySide6.QtCore import QCoreApplication, QEventLoop, QTimer  # noqa: E402

from app.core import ad_detect, ffmpeg  # noqa: E402
from app.ui.ad_worker import AdDetectWorker  # noqa: E402


class TestKeyframeStream(unittest.TestCase):
    def test_partial_emission_matches_final_keyframes(self):
        """流式吐出的关键帧并集应等于最终归一化后的完整列表。"""
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "sample.ts")
            with open(src, "wb") as fh:
                fh.write(b"0" * 1024)
            raw = [1000.0 + i * 0.5 for i in range(400)]
            lines = []
            for i, t in enumerate(raw):
                flag = "K_" if i % 2 == 0 else "__"
                lines.append(f"{t:.6f},{flag}\n")

            orig_cache = ffmpeg._load_keyframe_cache
            orig_save = ffmpeg._save_keyframe_cache
            orig_start = ffmpeg.probe_stream_start_time
            orig_run = ffmpeg._run_cancellable
            ffmpeg._load_keyframe_cache = lambda path: None
            ffmpeg._save_keyframe_cache = lambda path, times: None
            ffmpeg.probe_stream_start_time = lambda path: 1000.0
            ffmpeg._run_cancellable = lambda *a, **k: "".join(lines)
            self.addCleanup(setattr, ffmpeg, "_load_keyframe_cache", orig_cache)
            self.addCleanup(setattr, ffmpeg, "_save_keyframe_cache", orig_save)
            self.addCleanup(setattr, ffmpeg, "probe_stream_start_time", orig_start)
            self.addCleanup(setattr, ffmpeg, "_run_cancellable", orig_run)

            emitted = []
            final = ffmpeg.get_keyframes(src, on_partial=emitted.extend)
            self.assertEqual(final, [float(i) for i in range(200)])
            self.assertEqual(emitted, final)

    def test_cache_hit_emits_partial(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "sample.ts")
            with open(src, "wb") as fh:
                fh.write(b"0" * 1024)
            orig_cache = ffmpeg._load_keyframe_cache
            ffmpeg._load_keyframe_cache = lambda path: [0.0, 1.0, 2.0]
            self.addCleanup(setattr, ffmpeg, "_load_keyframe_cache", orig_cache)
            emitted = []
            ffmpeg.get_keyframes(src, on_partial=emitted.extend)
            self.assertEqual(emitted, [0.0, 1.0, 2.0])


class TestAdDetectWorker(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def test_feed_and_finish_emits_start(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "sample.ts")
            with open(src, "wb") as fh:
                fh.write(b"0" * 1024)
            ad_set = set(range(20, 31))
            orig_extract, orig_score = ad_detect.extract_roi_gray, ad_detect.badge_score_detail
            ad_detect.extract_roi_gray = lambda p, t, cf, proc_box=None: (
                bytes([255]) if int(t) in ad_set else bytes([0]))
            ad_detect.badge_score_detail = lambda gray, near=None: (
                (1.0, 100, 20, 0) if gray[0] == 255 else (0.0, -1, -1, -1))
            self.addCleanup(setattr, ad_detect, "extract_roi_gray", orig_extract)
            self.addCleanup(setattr, ad_detect, "badge_score_detail", orig_score)

            worker = AdDetectWorker(src)
            got = []
            loop = QEventLoop()
            worker.finished_detect.connect(lambda starts: (got.append(starts), loop.quit()))
            worker.failed.connect(lambda msg: (got.append(msg), loop.quit()))
            worker.start()
            frames = [float(i) for i in range(100)]
            for i in range(0, len(frames), 7):
                worker.feed(frames[i:i + 7])
            worker.finish()
            QTimer.singleShot(10000, loop.quit)
            loop.exec()
            worker.stop()
            worker.wait(3000)
            self.assertEqual(got, [[20.0]])


if __name__ == "__main__":
    unittest.main()
