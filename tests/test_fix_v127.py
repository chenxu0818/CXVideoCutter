"""v1.2.7 修复回归测试：P1-A/B/C/D、P2 与导出设置模态性。"""

from __future__ import annotations

import os
import sys
import tempfile
import threading
import unittest

os.environ.setdefault("QT_QPA_PLATFORM", "offscreen")

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from PySide6.QtCore import QCoreApplication, Qt  # noqa: E402
from PySide6.QtWidgets import QApplication, QDialogButtonBox, QLabel  # noqa: E402

from app.core import ad_detect, exporter, ffmpeg, i18n, repair  # noqa: E402
from app.core.models import ExportSettings  # noqa: E402
from app.core.repair import DetectResult, Issue  # noqa: E402
from app.ui.export_dialog import ExportDialog  # noqa: E402
from app.ui.repair_dialog import RepairProgressDialog, RepairReportDialog  # noqa: E402
from app.ui.timeline import Timeline  # noqa: E402


class TestV127Fixes(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = QApplication.instance() or QApplication([])

    # ---------------- P1-A ----------------
    def test_export_workers_default_not_locked_to_one(self):
        self.assertEqual(exporter.export_workers(None), exporter.DEFAULT_EXPORT_WORKERS)
        self.assertEqual(exporter.export_workers(0), 1)
        self.assertEqual(exporter.resolve_export_workers(ExportSettings()),
                         exporter.DEFAULT_EXPORT_WORKERS)
        self.assertEqual(exporter.resolve_export_workers(ExportSettings(max_workers=0)),
                         exporter.DEFAULT_EXPORT_WORKERS)
        self.assertEqual(exporter.resolve_export_workers(ExportSettings(max_workers=3)), 3)

    # ---------------- P1-B ----------------
    def test_run_cancellable_marks_timeout_in_status_box(self):
        status = {}
        out = ffmpeg._run_cancellable(
            [sys.executable, "-c", "import time; time.sleep(10)"], 1, None, None,
            status_box=status,
        )
        self.assertEqual(out, "")
        self.assertTrue(status.get("timed_out"))

    def test_get_keyframes_timeout_skips_fallback_and_cache(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "sample.ts")
            with open(src, "wb") as fh:
                fh.write(b"0" * 1024)
            orig_packets = ffmpeg._probe_keyframes_from_packets
            orig_frames = ffmpeg._probe_keyframes_from_frames
            orig_cache = ffmpeg._load_keyframe_cache
            orig_save = ffmpeg._save_keyframe_cache
            orig_start = ffmpeg.probe_stream_start_time
            ffmpeg._load_keyframe_cache = lambda path: None
            ffmpeg._save_keyframe_cache = lambda path, times: self.fail("不应写缓存")
            ffmpeg.probe_stream_start_time = lambda path: 0.0
            fallback_called = []
            errors = []
            partial = []

            def packets(*a, **k):
                k["status_box"]["timed_out"] = True
                k["on_keyframe"](1.0)   # 超时前已吐出半截数据
                return []

            ffmpeg._probe_keyframes_from_packets = packets
            ffmpeg._probe_keyframes_from_frames = lambda *a, **k: fallback_called.append(1) or [1.0]
            self.addCleanup(setattr, ffmpeg, "_probe_keyframes_from_packets", orig_packets)
            self.addCleanup(setattr, ffmpeg, "_probe_keyframes_from_frames", orig_frames)
            self.addCleanup(setattr, ffmpeg, "_load_keyframe_cache", orig_cache)
            self.addCleanup(setattr, ffmpeg, "_save_keyframe_cache", orig_save)
            self.addCleanup(setattr, ffmpeg, "probe_stream_start_time", orig_start)

            result = ffmpeg.get_keyframes(
                src, on_partial=partial.extend, on_error=errors.append)
            self.assertEqual(result, [])
            self.assertEqual(partial, [])
            self.assertEqual(fallback_called, [])
            self.assertEqual(errors, ["关键帧扫描超时"])

    # ---------------- P1-C ----------------
    def test_extract_frame_proc_box_locked(self):
        from types import SimpleNamespace
        box = []
        errors = []

        def churn():
            try:
                for _ in range(40):
                    with ffmpeg.PROC_BOX_LOCK:
                        box.append(SimpleNamespace(poll=lambda: 0))
                    ffmpeg.kill_proc_box(box)
            except Exception as exc:
                errors.append(exc)

        threads = [threading.Thread(target=churn) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        self.assertEqual(errors, [])

    # ---------------- P1-D ----------------
    def test_repair_worker_failed_emits(self):
        from app.ui.repair_worker import RepairWorker
        w = RepairWorker("detect", r"D:\__cxvc_missing__.ts")
        fired = []
        w.failed.connect(fired.append)
        w.run()
        self.assertEqual(len(fired), 1)

    def test_probe_streams_na_duration(self):
        duration, streams, fmt = repair._probe_streams(
            "fake.ts", raw_json={"format": {"duration": "N/A", "format_name": "mpegts"},
                                 "streams": [{"codec_type": "video", "start_time": "N/A"}]})
        self.assertEqual(duration, 0.0)
        self.assertEqual(fmt, "mpegts")

    # ---------------- P2 ----------------
    def test_no_video_issue_not_fixable(self):
        result = repair.detect_issues(
            "fake.ts", raw_json={"format": {"duration": "10", "format_name": "mpegts"},
                                 "streams": [{"codec_type": "audio"}]})
        self.assertEqual(len(result.issues), 1)
        self.assertFalse(result.issues[0].fixable)
        self.assertEqual(result.fixable_issues, [])

    def test_get_keyframes_max_count_one(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "sample.ts")
            with open(src, "wb") as fh:
                fh.write(b"0" * 1024)
            orig_cache = ffmpeg._load_keyframe_cache
            ffmpeg._load_keyframe_cache = lambda path: [0.0, 1.0, 2.0]
            self.addCleanup(setattr, ffmpeg, "_load_keyframe_cache", orig_cache)
            self.assertEqual(ffmpeg.get_keyframes(src, max_count=1), [0.0])

    def test_timeline_wheel_offset_syncs_scrollbar(self):
        t = Timeline()
        t.setMedia(1000.0, [])
        t.canvas.set_zoom(2.0)
        t.canvas.set_offset(300.0)
        self.assertEqual(t.scroll.value(), 300000)

    def test_report_checked_issues_by_object(self):
        res = DetectResult(path="fake.ts")
        a = Issue("a", "相同标题", "详情 A", True, "warn")
        b = Issue("b", "相同标题", "详情 B", True, "warn")
        res.issues = [a, b]
        dlg = RepairReportDialog(res)
        dlg._checks[0][0].setChecked(True)
        dlg._checks[1][0].setChecked(False)
        self.assertEqual(dlg.checked_issues, [a])

    def test_repair_progress_stop_emits_once(self):
        dlg = RepairProgressDialog("fake.ts", "detect")
        fired = []
        dlg.stopped.connect(lambda: fired.append(1))
        buttons = dlg.findChild(QDialogButtonBox)
        stop = next(b for b in buttons.buttons()
                    if b.text() == "停止" and b in buttons.buttons())
        # QDialogButtonBox.RejectRole 按钮点击通过 buttons.rejected 触发一次
        stop.click()
        self.assertEqual(len(fired), 1)

    def test_export_dialog_is_window_modal(self):
        dlg = ExportDialog(QLabel("panel"))
        self.assertEqual(dlg.windowModality(), Qt.WindowModality.WindowModal)
        dlg.setBusy(True)
        self.assertEqual(dlg.windowModality(), Qt.WindowModality.WindowModal)
        dlg.setBusy(False)
        self.assertEqual(dlg.windowModality(), Qt.WindowModality.WindowModal)

    def test_i18n_no_missing_translations(self):
        import ast
        keys = set(i18n.TRANSLATIONS["zh_CN"]) | set(i18n.TRANSLATIONS["zh_TW"]) | set(i18n.TRANSLATIONS["en"])
        missing = []
        for root, _, files in os.walk(os.path.join(ROOT, "app")):
            for name in files:
                if not name.endswith(".py"):
                    continue
                with open(os.path.join(root, name), encoding="utf-8") as fh:
                    tree = ast.parse(fh.read())
                for node in ast.walk(tree):
                    if (isinstance(node, ast.Call) and isinstance(node.func, ast.Name)
                            and node.func.id == "tr" and node.args
                            and isinstance(node.args[0], ast.Constant)
                            and isinstance(node.args[0].value, str)):
                        text = node.args[0].value
                        if text not in keys:
                            missing.append((name, text))
        self.assertEqual(missing, [])
        self.assertEqual(set(i18n.TRANSLATIONS["zh_TW"]), set(i18n.TRANSLATIONS["en"]))
        self.assertTrue(all(i18n.TRANSLATIONS[lang].values()) for lang in ("zh_TW", "en"))


if __name__ == "__main__":
    unittest.main()
