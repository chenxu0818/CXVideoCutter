"""导出核心逻辑回归测试：关键帧吸附、章节重映射、FFmetadata、命令行与命名。"""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app.core.exporter import (  # noqa: E402
    ExportWorker, _align_segment, _concat_line, _copy_trailing_trim,
    _nearest_keyframe, _target_ext_value, export_workers, inputs_overlap_outputs,
    output_target, predicted_output_paths, remap_chapters, segment_output_name,
    write_ffmetadata,
)
from app.core.ffmpeg import FFMPEG  # noqa: E402
from app.core.i18n import set_language, tr  # noqa: E402
from app.core.models import Chapter, ExportSettings, MediaSource, Segment, StreamInfo  # noqa: E402


def _source(path: str = r"D:\fake\movie.ts", ext: str = "ts") -> MediaSource:
    return MediaSource(
        path=path, input_index=0, duration=600.0, ext=ext,
        streams=[StreamInfo(input_index=0, index=0, codec_type="video",
                            codec_name="mpeg2video", enabled=True,
                            r_frame_rate="25/1")],
    )


class TestKeyframeAlignment(unittest.TestCase):
    def test_nearest_keyframe(self):
        frames = [0.0, 4.0, 8.0, 12.0]
        self.assertEqual(_nearest_keyframe(frames, 5.0), 4.0)
        self.assertEqual(_nearest_keyframe(frames, 6.0), 4.0)   # 等距取较早关键帧
        self.assertEqual(_nearest_keyframe(frames, 6.1), 8.0)
        self.assertEqual(_nearest_keyframe(frames, 20.0), 12.0)
        self.assertIsNone(_nearest_keyframe([], 1.0))

    def test_align_segment_snaps_both_ends(self):
        seg = Segment(start=5.0, end=10.0, id="s1")
        aligned = _align_segment(seg, [0.0, 4.0, 8.0, 12.0])
        self.assertEqual((aligned.start, aligned.end), (4.0, 8.0))
        self.assertEqual(aligned.id, "s1")

    def test_align_segment_keeps_original_when_too_short(self):
        seg = Segment(start=4.0, end=4.02, id="s1")
        self.assertIs(_align_segment(seg, [0.0, 4.0, 8.0]), seg)

    def test_trailing_trim_from_fps(self):
        trim = _copy_trailing_trim(_source())
        self.assertAlmostEqual(trim, 0.04, places=5)
        self.assertGreaterEqual(trim, 0.02)
        self.assertLessEqual(trim, 0.2)


class TestChapters(unittest.TestCase):
    def test_remap_chapters(self):
        segments = [Segment(start=10.0, end=30.0), Segment(start=50.0, end=70.0)]
        chapters = [Chapter(5.0, "before"), Chapter(15.0, "A"),
                    Chapter(25.0, "B"), Chapter(55.0, "C"), Chapter(80.0, "after")]
        mapped = remap_chapters(chapters, segments)
        self.assertEqual([(c.time, c.title) for c in mapped],
                         [(5.0, "A"), (15.0, "B"), (25.0, "C")])

    def test_write_ffmetadata_filters_and_numbers(self):
        with tempfile.TemporaryDirectory() as td:
            path = os.path.join(td, "chapters.ffmeta")
            chapters = [Chapter(1.0, "Intro"), Chapter(5.0, "")]
            self.assertTrue(write_ffmetadata(path, chapters, 0.0, 10.0))
            with open(path, encoding="utf-8") as fh:
                text = fh.read()
            self.assertIn(";FFMETADATA1", text)
            self.assertIn("START=1000", text)
            self.assertIn("END=5000", text)
            self.assertIn("title=Intro", text)
            self.assertIn("title=章节 2", text)
            # 超出 limit 的章节不写入
            self.assertFalse(write_ffmetadata(path, [Chapter(20.0, "Out")], 0.0, 10.0))


class TestCommandAndNaming(unittest.TestCase):
    def setUp(self):
        set_language("zh_CN")

    def tearDown(self):
        set_language("zh_CN")

    def test_target_ext(self):
        src = _source()
        self.assertEqual(_target_ext_value(ExportSettings(), src), "ts")
        self.assertEqual(_target_ext_value(ExportSettings(container="mkv"), src), "mkv")
        self.assertEqual(_target_ext_value(ExportSettings(container="mp4"), src), "mp4")

    def test_build_segment_cmd_copy_and_trim(self):
        src = _source()
        settings = ExportSettings()
        worker = ExportWorker(ExportSettings(), [src], [Segment(10.0, 30.0)], [])
        cmd = worker._build_segment_cmd(
            Segment(start=10.0, end=30.0), r"D:\out\seg.ts", "ts",
            [src.streams[0]], None, trailing_trim=0.04,
        )
        self.assertEqual(cmd[cmd.index("-ss") + 1], "10.000000")
        self.assertEqual(cmd[cmd.index("-t") + 1], "19.960000")
        self.assertIn("-c:v", cmd)
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "copy")
        self.assertEqual(cmd[cmd.index("-c:a") + 1], "copy")
        self.assertEqual(cmd[-1], r"D:\out\seg.ts")

    def test_build_segment_cmd_mp4_always_stream_copy(self):
        src = _source()
        worker = ExportWorker(ExportSettings(), [src], [Segment(1.0, 11.0)], [])
        cmd = worker._build_segment_cmd(
            Segment(start=1.0, end=11.0), r"D:\out\seg.mp4", "mp4",
            [src.streams[0]], None, 0.0,
        )
        self.assertEqual(cmd[cmd.index("-c:v") + 1], "copy")
        self.assertEqual(cmd[cmd.index("-c:a") + 1], "copy")
        self.assertEqual(cmd[cmd.index("-c:s") + 1], "mov_text")
        self.assertNotIn("-vf", cmd)
        self.assertIn("+faststart", cmd)

    def test_concat_line(self):
        self.assertTrue(_concat_line(r"D:\tmp\seg_1.ts").startswith("file 'D:/tmp/seg_1.ts'\n"))

    def test_segment_output_name_localized(self):
        set_language("zh_CN")
        self.assertEqual(segment_output_name("movie", 1, "ts"), "movie_片段01.ts")
        set_language("en")
        self.assertEqual(segment_output_name("movie", 1, "ts"), "movie_part01.ts")
        set_language("zh_TW")
        self.assertEqual(segment_output_name("movie", 2, "ts"), "movie_片段02.ts")

    def test_predicted_output_paths(self):
        src = _source()
        settings = ExportSettings(output_file=r"D:\out\custom.ts", mode="separate")
        paths = predicted_output_paths(settings, src, [Segment(0, 5), Segment(5, 10)])
        self.assertEqual(len(paths), 2)
        self.assertTrue(all(p.startswith("D:\\out\\custom_片段") for p in paths))
        settings.mode = "merge"
        self.assertEqual(predicted_output_paths(settings, src, [Segment(0, 5)]),
                         [r"D:\out\custom.ts"])

    def test_output_target_timestamp_fallback(self):
        src = _source()
        out_dir, stem, ext = output_target(ExportSettings(output_dir=r"D:\out"), src, "20260101_000000")
        self.assertEqual((out_dir, stem, ext), (r"D:\out", "movie_20260101_000000", "ts"))

    def test_export_workers_bounds(self):
        self.assertEqual(export_workers(0), 1)
        self.assertEqual(export_workers(99), 4)
        self.assertEqual(export_workers(3), 3)


@unittest.skipUnless(os.path.isfile(FFMPEG), "bundled ffmpeg unavailable")
class TestLosslessFramemd5(unittest.TestCase):
    """用内置 ffmpeg 生成测试源并导出，以 framemd5 验证真无损（复制流）。"""

    def test_copy_preserves_video_frames(self):
        def _has_muxer(name: str) -> bool:
            r = subprocess.run([FFMPEG, "-hide_banner", "-muxers"],
                               capture_output=True, text=True, errors="replace")
            return name in (r.stdout + r.stderr)
        if not _has_muxer("framemd5"):
            self.skipTest("bundled ffmpeg has no framemd5 muxer")

        with tempfile.TemporaryDirectory() as td:
            src_path = os.path.join(td, "src.ts")
            gen = subprocess.run(
                [FFMPEG, "-hide_banner", "-loglevel", "error", "-y",
                 "-f", "lavfi", "-i", "testsrc=size=160x120:rate=25:duration=2",
                 "-c:v", "mpeg2video", "-g", "25", "-f", "mpegts", src_path],
                capture_output=True, text=True, errors="replace",
            )
            if gen.returncode != 0:
                self.skipTest("bundled ffmpeg cannot generate mpeg2video TS: " + gen.stderr[-200:])
            source = MediaSource(path=src_path, input_index=0, duration=2.0, ext="ts", streams=[])
            keyframes = [0.0, 1.0, 2.0]
            settings = ExportSettings(mode="merge", output_dir=td)
            out_path = os.path.join(td, "out.ts")
            worker = ExportWorker(settings, [source], [Segment(start=0.0, end=2.0)],
                                  [], keyframes=keyframes)
            # 直接复用命令构造与执行，避免 QThread 事件循环依赖
            cmd = worker._build_segment_cmd(
                _align_segment(Segment(start=0.0, end=2.0), keyframes),
                out_path, "ts", [StreamInfo(0, 0, "video", "mpeg2video", enabled=True)],
                None, 0.0,
            )
            run = subprocess.run(cmd, capture_output=True, text=True, errors="replace")
            self.assertEqual(run.returncode, 0, run.stderr[-500:])

            def _framemd5(path: str) -> list[str]:
                r = subprocess.run(
                    [FFMPEG, "-hide_banner", "-loglevel", "error", "-i", path,
                     "-map", "0:v:0", "-f", "framemd5", "-"],
                    capture_output=True, text=True, errors="replace",
                )
                self.assertEqual(r.returncode, 0, r.stderr[-300:])
                return [line.split(",")[-1].strip()
                        for line in r.stdout.splitlines()
                        if line and not line.startswith("#")]

            src_hashes = _framemd5(src_path)
            out_hashes = _framemd5(out_path)
            # 流复制不改变任何一帧内容；输出帧序列是源帧序列的前缀
            self.assertGreaterEqual(len(out_hashes), len(src_hashes) - 2)
            self.assertEqual(out_hashes, src_hashes[:len(out_hashes)])


class TestV120Fixes(unittest.TestCase):
    def test_fixed_stamp_shared_by_precheck_and_worker(self):
        set_language("zh_CN")
        settings = ExportSettings(output_file=r"D:\out\movie.ts", mode="split")
        main = _source()
        segments = [Segment(start=0.0, end=1.0), Segment(start=1.0, end=2.0)]
        stamp = "20261222_180000"
        predicted = predicted_output_paths(settings, main, segments, stamp=stamp)
        worker = ExportWorker(settings, [main], segments, [], stamp=stamp)
        self.assertEqual(worker.stamp, stamp)
        out_dir, out_stem, _ = output_target(settings, main, stamp)
        self.assertEqual(predicted, [
            os.path.join(out_dir, f"{out_stem}_片段01.ts"),
            os.path.join(out_dir, f"{out_stem}_片段02.ts"),
        ])

    def test_remap_chapters_uses_actual_durations(self):
        segments = [Segment(start=10.0, end=30.0), Segment(start=50.0, end=70.0)]
        chapters = [Chapter(15.0, "A"), Chapter(55.0, "C")]
        mapped = remap_chapters(chapters, segments, [7.5, 12.25])
        self.assertEqual([(round(c.time, 3), c.title) for c in mapped],
                         [(5.0, "A"), (12.5, "C")])


class TestV121Fixes(unittest.TestCase):
    def test_inputs_overlap_outputs(self):
        set_language("zh_CN")
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "movie.ts")
            open(src, "wb").close()
            main = _source(src)
            self.assertTrue(inputs_overlap_outputs([src], [main]))
            self.assertFalse(inputs_overlap_outputs([src + "_片段01.ts"], [main]))
            # 路径字符串不同但指向同一文件（硬链接）也应检出
            alias = os.path.join(td, "alias.ts")
            try:
                os.link(src, alias)
            except OSError:
                pass
            else:
                self.assertTrue(inputs_overlap_outputs([alias], [main]))


if __name__ == "__main__":
    unittest.main()
