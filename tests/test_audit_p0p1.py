"""P0/P1 审计修复回归测试（体检模态卡死、扫描超时缓存、过期抽帧、线程池与取消竞态）。"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import time
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from PySide6.QtCore import QCoreApplication  # noqa: E402

from app.core import ad_detect, ffmpeg, repair  # noqa: E402
from app.ui.repair_worker import RepairWorker  # noqa: E402


class TestP0DetectRepairFailure(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QCoreApplication.instance() or QCoreApplication([])

    def test_probe_streams_na_duration(self):
        raw = {"format": {"duration": "N/A", "format_name": "mpegts"},
               "streams": [{"codec_type": "video", "codec_name": "mpeg2video",
                            "start_time": "N/A", "duration": "N/A"},
                           {"codec_type": "audio", "start_time": "N/A", "duration": "N/A"}]}
        declared, streams, fmt = repair._probe_streams("fake.ts", raw_json=raw)
        self.assertEqual(declared, 0.0)
        self.assertEqual(len(streams), 2)
        self.assertEqual(fmt, "mpegts")
        # 完整体检链路也不应因 N/A 抛 ValueError
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "fake.ts")
            with open(src, "wb") as fh:
                fh.write(b"0" * 1024)
            result = repair.detect_issues(src, raw_json=raw)
            self.assertEqual(result.declared_duration, 0.0)
            self.assertEqual(result.video_start, 0.0)

    def test_repair_worker_emits_failed_on_exception(self):
        w = RepairWorker("repair", "no_such_file.ts", result=repair.DetectResult(path="no_such_file.ts"))
        got = []
        w.failed.connect(got.append)
        w.run()
        self.assertEqual(len(got), 1)
        self.assertTrue(got[0])


class TestP1ScanTimeout(unittest.TestCase):
    def test_run_cancellable_timeout_returns_empty_quickly(self):
        script = "import sys,time;print('partial',flush=True);time.sleep(10)"
        cmd = [sys.executable, "-c", script]
        t0 = time.monotonic()
        out = ffmpeg._run_cancellable(cmd, 1, None, None)
        elapsed = time.monotonic() - t0
        self.assertEqual(out, "")
        self.assertLess(elapsed, 5.0, "deadline 应在 stdout 阻塞时仍然生效")

    def test_get_keyframes_does_not_cache_timeout_result(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "sample.ts")
            with open(src, "wb") as fh:
                fh.write(b"0" * 1024)
            orig_load = ffmpeg._load_keyframe_cache
            orig_save = ffmpeg._save_keyframe_cache
            orig_start = ffmpeg.probe_stream_start_time
            orig_packets = ffmpeg._probe_keyframes_from_packets
            orig_frames = ffmpeg._probe_keyframes_from_frames
            saved = []
            ffmpeg._load_keyframe_cache = lambda path: None
            ffmpeg._save_keyframe_cache = lambda path, times: saved.append((path, times))
            ffmpeg.probe_stream_start_time = lambda path: 0.0
            ffmpeg._probe_keyframes_from_packets = lambda *a, **k: []
            ffmpeg._probe_keyframes_from_frames = lambda *a, **k: []
            for name, value in (("_load_keyframe_cache", orig_load),
                                ("_save_keyframe_cache", orig_save),
                                ("probe_stream_start_time", orig_start),
                                ("_probe_keyframes_from_packets", orig_packets),
                                ("_probe_keyframes_from_frames", orig_frames)):
                self.addCleanup(setattr, ffmpeg, name, value)
            self.assertEqual(ffmpeg.get_keyframes(src), [])
            self.assertEqual(saved, [])


class TestP1StaleFrame(unittest.TestCase):
    def test_stale_thumbnail_is_removed_and_not_returned(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "missing.ts")
            stale = os.path.join(td, "kf_000.jpg")
            with open(stale, "wb") as fh:
                fh.write(b"STALE_JPEG_BYTES")
            out = ffmpeg.extract_keyframes_parallel(src, [1.0], td, prefix="kf")
            self.assertEqual(out, [""])
            self.assertFalse(os.path.exists(stale), "过期缩略图必须被清除")


class TestP1ThreadPoolAndCancelRace(unittest.TestCase):
    def test_finish_shuts_down_executor_on_exception(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "sample.ts")
            with open(src, "wb") as fh:
                fh.write(b"0" * 1024)
            orig = ad_detect.extract_roi_gray
            ad_detect.extract_roi_gray = lambda *a, **k: (_ for _ in ()).throw(
                RuntimeError("simulated decode failure"))
            self.addCleanup(setattr, ad_detect, "extract_roi_gray", orig)
            d = ad_detect.AdStreamDetector(src, step=1, workers=2)
            d.feed([0.0, 1.0, 2.0, 3.0])
            with self.assertRaises(RuntimeError):
                d.finish()
            self.assertTrue(d.executor._shutdown)

    def test_proc_box_concurrent_access_and_kill(self):
        """模拟 8 线程频繁 append/remove 与 stop() 快照并发，不得抛异常或残留进程。"""
        class FakeProc:
            def __init__(self):
                self.killed = False

            def poll(self):
                return None if not self.killed else 0

            def kill(self):
                self.killed = True

            def communicate(self, timeout=None):
                return b"", b""

        orig_popen = ad_detect.subprocess.Popen
        ad_detect.subprocess.Popen = lambda *a, **k: FakeProc()
        self.addCleanup(setattr, ad_detect.subprocess, "Popen", orig_popen)

        box = []
        errors = []
        stop = threading.Event()

        def worker():
            try:
                for _ in range(200):
                    ad_detect.extract_roi_gray("fake.ts", 1.0, "crop=1:1:0:0", box)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=worker) for _ in range(8)]
        for t in threads:
            t.start()
        for _ in range(50):
            ffmpeg.kill_proc_box(box)
            stop.set()
        for t in threads:
            t.join(timeout=10)
        self.assertEqual(errors, [])
        self.assertEqual(box, [])


if __name__ == "__main__":
    unittest.main()
