"""录制文件体检与修复回归测试：TS 时间戳字段、PCR 偏移、缓存、字节一致性。"""

from __future__ import annotations

import os
import sys
import tempfile
import unittest

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if ROOT not in sys.path:
    sys.path.insert(0, ROOT)

from app.core import repair  # noqa: E402
from app.core.ffmpeg import (  # noqa: E402
    _load_keyframe_cache, _save_keyframe_cache, probe_media,
)
from app.core.repair import (  # noqa: E402
    DetectResult, Issue, _fast_parse_packet, _load_detect_cache, _parse_packet,
    _pcr_position, _read_ts_field, _save_detect_cache, _write_pcr,
    _write_ts_field, available_output, cached_detect_result, detect_issues,
    log_detect_result,
    remap_keyframes_after_repair, repair_video, save_repaired_detect_cache,
)

TS_PACKET_SIZE = 188


def _encode_ts_field(value: int, prefix: int) -> bytes:
    buf = bytearray(5)
    _write_ts_field(buf, 0, value, prefix)
    return bytes(buf)


def _encode_pcr(value: int) -> bytes:
    buf = bytearray(8)
    _write_pcr(buf, 0, value)  # 写入 buf[2:8]
    return bytes(buf[2:8])


def make_ts_packet(pid: int, pcr_tick: int, pts_tick: int, dts_tick: int,
                   payload_byte: int = 0xAA) -> bytes:
    """构造带 PCR + PES PTS/DTS 的 188 字节 MPEG-TS 包。"""
    pkt = bytearray([0xFF] * TS_PACKET_SIZE)
    pkt[0] = 0x47
    pkt[1] = 0x40 | ((pid >> 8) & 0x1F)
    pkt[2] = pid & 0xFF
    pkt[3] = 0x30  # adaptation_field_control = 11 (AF + payload)
    pkt[4] = 7     # AF length: 1 flags + 6 PCR bytes
    pkt[5] = 0x10  # PCR flag（必须保留，防止修复覆盖标志位）
    pkt[6:12] = _encode_pcr(pcr_tick * 300)
    start = 12
    pkt[start:start + 3] = b"\x00\x00\x01"
    pkt[start + 3] = 0xE0
    pkt[start + 4] = 0x00
    pkt[start + 5] = 0x00
    pkt[start + 6] = 0x80  # PES header flags: PTS + DTS
    pkt[start + 7] = 0xC0  # flags = 3 (PTS + DTS)
    pkt[start + 8] = 10    # PES header data length
    pkt[start + 9:start + 14] = _encode_ts_field(pts_tick, 3)
    pkt[start + 14:start + 19] = _encode_ts_field(dts_tick, 1)
    for idx in range(start + 19, TS_PACKET_SIZE):
        pkt[idx] = payload_byte
    return bytes(pkt)


class TestTSFields(unittest.TestCase):
    def test_ts_field_roundtrip(self):
        for value in (0, 1, 90000, 27000000, 95426123):
            for prefix in (1, 2, 3):
                raw = _encode_ts_field(value, prefix)
                got, got_prefix = _read_ts_field(raw, 0)
                self.assertEqual((got, got_prefix), (value, prefix))

    def test_pcr_position_and_preserves_flag(self):
        pkt = make_ts_packet(0x100, 90000, 90000, 90000)
        pos = _pcr_position(pkt)
        self.assertIsNotNone(pos)
        self.assertEqual(pos[0], 4)
        self.assertEqual(pos[1], 90000 * 300)
        buf = bytearray(pkt)
        _write_pcr(buf, pos[0], 12345 * 300)
        self.assertEqual(buf[5], 0x10, "PCR 标志位不能被覆盖")
        self.assertEqual(_pcr_position(bytes(buf))[1], 12345 * 300)

    def test_parse_packet(self):
        pkt = make_ts_packet(0x101, 1000, 1000, 999)
        pid, pts_off, pts, dts_off, dts, pcr, stream_id = _parse_packet(pkt)
        self.assertEqual(pid, 0x101)
        self.assertEqual((pts, dts), (1000, 999))
        self.assertEqual((pts_off, dts_off), (21, 26))
        self.assertEqual(pcr, (4, 1000 * 300))
        self.assertEqual(stream_id, 0xE0)


class TestRepairVideo(unittest.TestCase):
    def test_gap_compression_and_non_timestamp_bytes_unchanged(self):
        """空洞 10s 被压缩，PCR 标志位与其余码流字节完全不变。"""
        packets = [
            make_ts_packet(0x100, 0, 0, 0, payload_byte=0xAA),
            make_ts_packet(0x100, 900000, 900000, 900000, payload_byte=0xBB),
            make_ts_packet(0x100, 900360, 900360, 900360, payload_byte=0xCC),
        ]
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "in.ts")
            out = os.path.join(td, "out.ts")
            with open(src, "wb") as fh:
                fh.write(b"".join(packets))
            result = DetectResult(
                path=src, issues=[Issue("gap", "时间戳空洞", "10s", True)],
                gaps=[(2, 900000)], min_tick=0, is_ts=True,
            )
            self.assertTrue(result.has_fixable)
            self.assertEqual(repair_video(src, result, out), out)
            with open(out, "rb") as fh:
                data = fh.read()
            self.assertEqual(len(data), TS_PACKET_SIZE * 3)
            repaired = [data[i:i + TS_PACKET_SIZE] for i in range(0, len(data), TS_PACKET_SIZE)]
            for idx, pkt in enumerate(repaired):
                self.assertEqual(pkt[0], 0x47)
                self.assertEqual(pkt[5], 0x10, "PCR 标志位必须保留")
                _pid, _po, pts, _do, dts, pcr, _sid = _parse_packet(pkt)
                expected = (0, 0, 360)[idx]  # 10s 空洞被压缩，仅保留 0.004s 自然帧间隔
                self.assertEqual((pts, dts), (expected, expected))
                self.assertEqual(pcr[1], expected * 300)
                # PES 头之后（时间戳之外）的载荷字节逐字节相等
                self.assertEqual(pkt[31:], packets[idx][31:])
                self.assertEqual(pkt[0:6], packets[idx][0:6])   # TS 头 + AF flags
                self.assertEqual(pkt[12:21], packets[idx][12:21])  # PES 头

    def test_no_fixable_issues_rejected(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "in.ts")
            with open(src, "wb") as fh:
                fh.write(make_ts_packet(0x100, 0, 0, 0))
            with self.assertRaises(RuntimeError):
                repair_video(src, DetectResult(path=src, is_ts=True))

    def test_cancel_raises_and_cleans_tmp(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "in.ts")
            out = os.path.join(td, "out.ts")
            with open(src, "wb") as fh:
                fh.write(b"".join(make_ts_packet(0x100, i * 360, i * 360, i * 360)
                                  for i in range(300)))
            result = DetectResult(path=src, issues=[Issue("gap", "x", "x", True)],
                                  gaps=[(1, 900000)], min_tick=0, is_ts=True)
            with self.assertRaises(InterruptedError):
                repair_video(src, result, out, should_stop=lambda: True)
            self.assertFalse(os.path.exists(out))
            self.assertEqual([n for n in os.listdir(td) if n.endswith(".tmp")], [])


class TestDetectCache(unittest.TestCase):
    def test_cache_roundtrip_and_version_guard(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "video.ts")
            with open(src, "wb") as fh:
                fh.write(b"\x00" * 1024)
            result = DetectResult(
                path=src, issues=[Issue("gap", "gap", "d", True)],
                gaps=[(10, 9000)], min_tick=1234, is_ts=True,
                audio_info=[(1, 0.1, 5.0)],
            )
            self.assertIsNone(cached_detect_result(src))
            _save_detect_cache(src, result)
            cached = cached_detect_result(src)
            self.assertIsNotNone(cached)
            self.assertEqual(cached.gaps, [(10, 9000)])
            self.assertEqual(cached.audio_info, [(1, 0.1, 5.0)])
            self.assertEqual(cached.path, src)
            # 版本号不匹配时视为未命中
            cache_file = repair._detect_cache_path(src)
            import json
            with open(cache_file, encoding="utf-8") as fh:
                data = json.load(fh)
            data["version"] = -1
            with open(cache_file, "w", encoding="utf-8") as fh:
                json.dump(data, fh)
            self.assertIsNone(_load_detect_cache(src))

    def test_detect_issues_uses_cache(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "video.ts")
            with open(src, "wb") as fh:
                fh.write(b"\x00" * 1024)
            result = DetectResult(path=src, is_ts=False)
            _save_detect_cache(src, result)
            progress = []
            cached = detect_issues(src, lambda v: progress.append(v))
            self.assertEqual(progress, [100])
            self.assertEqual(cached.path, src)
            self.assertEqual(cached.issues, result.issues)


class TestAvailableOutput(unittest.TestCase):
    def test_avoids_overwriting_existing_repair(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "rec.ts")
            open(src, "wb").close()
            first = available_output(src)
            self.assertEqual(first, os.path.join(td, "rec_已修复.ts"))
            open(first, "wb").close()
            second = available_output(src)
            self.assertEqual(second, os.path.join(td, "rec_已修复_2.ts"))
            open(second, "wb").close()
            self.assertEqual(available_output(src), os.path.join(td, "rec_已修复_3.ts"))


class TestFastParse(unittest.TestCase):
    def test_fast_parse_matches_parse_packet(self):
        """块内零切片快筛解析与逐包 _parse_packet 语义完全一致。"""
        pts_only = bytearray([0xFF] * TS_PACKET_SIZE)
        pts_only[0:4] = b"\x47\x40\x01\x10"  # PUSI + payload only
        pts_only[4:7] = b"\x00\x00\x01"
        pts_only[7] = 0xE0
        pts_only[11] = 0x80  # PTS only
        pts_only[12] = 0x40  # flags = 2
        _write_ts_field(pts_only, 13, 54321, 2)

        pcr_only = bytearray([0xFF] * TS_PACKET_SIZE)
        pcr_only[0:6] = b"\x47\x40\x02\x20\x07\x10"  # AF only + PCR flag
        pcr_only[6:12] = _encode_pcr(12345 * 300)

        plain = bytearray([0xFF] * TS_PACKET_SIZE)
        plain[0:4] = b"\x47\x11\x03\x10"
        cases = [
            make_ts_packet(0x100, 1000, 1000, 999),
            bytes(pts_only),
            bytes(pcr_only),
            bytes(plain),
            b"\x00" * TS_PACKET_SIZE,
        ]
        for pkt in cases:
            block = b"\x00" * TS_PACKET_SIZE + pkt + b"\x00" * TS_PACKET_SIZE
            off = TS_PACKET_SIZE
            got = _fast_parse_packet(block, off, len(block))
            expected = list(_parse_packet(pkt))
            got_adj = list(got)
            for idx in (1, 3):
                if got_adj[idx] is not None:
                    got_adj[idx] -= off
            if got_adj[5] is not None:
                got_adj[5] = (got_adj[5][0] - off, got_adj[5][1])
            self.assertEqual(got_adj, expected, "快筛解析与逐包解析不一致")


class TestP1Reuse(unittest.TestCase):
    def test_save_repaired_detect_cache_clears_fixable(self):
        with tempfile.TemporaryDirectory() as td:
            repaired = os.path.join(td, "fixed.ts")
            open(repaired, "wb").close()
            result = DetectResult(
                path=os.path.join(td, "orig.ts"), is_ts=True,
                issues=[Issue("time_gap", "空洞", "d", True),
                        Issue("audio_short_0", "音轨不完整", "d", False)],
                gaps=[(2, 900000)], gap_tick_positions=[900000],
                video_min_key=126000, min_tick=126000,
            )
            save_repaired_detect_cache(result, repaired)
            cached = cached_detect_result(repaired)
            self.assertIsNotNone(cached)
            self.assertEqual(cached.path, repaired)
            self.assertFalse(cached.has_fixable)
            self.assertEqual(cached.gaps, [])
            self.assertEqual([i.code for i in cached.issues], ["audio_short_0"])

    def test_remap_keyframes_after_repair(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "orig.ts")
            repaired = os.path.join(td, "fixed.ts")
            open(src, "wb").close()
            open(repaired, "wb").close()
            _save_keyframe_cache(src, [0.0, 1.0, 10.0, 16.0, 20.0])
            result = DetectResult(
                path=src, is_ts=True,
                gaps=[(2, 10 * 90000)], gap_tick_positions=[15 * 90000],
                video_min_key=90000,
            )
            self.assertTrue(remap_keyframes_after_repair(src, repaired, result))
            self.assertEqual(_load_keyframe_cache(repaired), [0.0, 1.0, 6.0, 10.0])

    def test_remap_keyframes_requires_source_cache_and_positions(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "orig.ts")
            repaired = os.path.join(td, "fixed.ts")
            open(src, "wb").close()
            open(repaired, "wb").close()
            result = DetectResult(path=src, is_ts=True, gaps=[(2, 90000)])
            self.assertFalse(remap_keyframes_after_repair(src, repaired, result))
            _save_keyframe_cache(src, [0.0, 5.0])
            self.assertFalse(remap_keyframes_after_repair(src, repaired, result))
            self.assertIsNone(_load_keyframe_cache(repaired))

    def test_detect_cancel_does_not_write_cache(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "orig.ts")
            with open(src, "wb") as fh:
                fh.write(make_ts_packet(0x100, 0, 0, 0) * 100)
            detect_issues(src, should_stop=lambda: True)
            self.assertIsNone(cached_detect_result(src))

    def test_probe_media_reuses_raw_json(self):
        raw = {
            "format": {"duration": "12.5", "format_name": "mpegts"},
            "streams": [{"index": 0, "codec_type": "video", "codec_name": "h264",
                         "width": 1920, "height": 1080, "r_frame_rate": "25/1"}],
        }
        # 传入 raw_json 时不得调用 ffprobe，因此不存在的路径也能解析
        source = probe_media("/nonexistent/reuse_probe.ts", raw_json=raw)
        self.assertEqual(source.duration, 12.5)
        self.assertEqual(source.format_name, "mpegts")
        self.assertEqual(len(source.streams), 1)
        self.assertEqual(source.streams[0].width, 1920)


class TestEditListReuse(unittest.TestCase):
    """检测时顺带收集的 edits 清单：跨块绝对偏移、缓存不落盘、修复等价性。"""

    @staticmethod
    def _fake_raw(duration: float = 100.0) -> dict:
        return {
            "format": {"duration": str(duration), "format_name": "mpegts"},
            "streams": [{"index": 0, "codec_type": "video", "codec_name": "h264",
                         "start_time": "1.4", "duration": str(duration)}],
        }

    def test_detect_collects_absolute_offsets_across_blocks(self):
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "orig.ts")
            # 超过一个 8192 包块，验证第二块的绝对偏移换算
            packets = [make_ts_packet(0x100, 126000, 126000, 126000)] * 8192
            packets.append(make_ts_packet(0x100, 126000 + 900000,
                                          126000 + 900000, 126000 + 900000))
            with open(src, "wb") as fh:
                fh.write(b"".join(packets))
            res = repair._detect_issues_uncached(src, raw_json=self._fake_raw())
            self.assertEqual(len(res.edits), 8193)
            self.assertEqual(res.edits[0][0], 1)
            self.assertEqual(res.edits[-1][0], 8193)
            # 最后一个包在第二块，偏移应为 8192*188 + 包内偏移
            idx, pts_off, pts, dts_off, dts, pcr = res.edits[-1]
            self.assertEqual(pts, 1026000)
            self.assertEqual(dts, 1026000)
            self.assertEqual(pts_off, 8192 * 188 + 21)
            self.assertEqual(dts_off, 8192 * 188 + 26)
            self.assertEqual(pcr, (8192 * 188 + 4, 1026000 * 300))
            with open(src, "rb") as fh:
                got_pts, _ = _read_ts_field(fh.read(), pts_off)
            self.assertEqual(got_pts, pts)

    def test_edits_not_written_to_detect_cache(self):
        import json
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "orig.ts")
            with open(src, "wb") as fh:
                fh.write(make_ts_packet(0x100, 126000, 126000, 126000) * 3)
            res = detect_issues(src, raw_json=self._fake_raw())
            self.assertEqual(len(res.edits), 3)
            cache_file = repair._detect_cache_path(src)
            with open(cache_file, encoding="utf-8") as fh:
                data = json.load(fh)
            self.assertNotIn("edits", data["result"])
            cached = cached_detect_result(src)
            self.assertIsNotNone(cached)
            self.assertEqual(cached.edits, [])

    def test_repair_with_edits_matches_fallback(self):
        from dataclasses import replace
        with tempfile.TemporaryDirectory() as td:
            src = os.path.join(td, "orig.ts")
            out1 = os.path.join(td, "with_edits.ts")
            out2 = os.path.join(td, "fallback.ts")
            packets = [make_ts_packet(0x100, 126000, 126000, 126000)] * 8192
            packets.append(make_ts_packet(0x100, 126000 + 900000,
                                          126000 + 900000, 126000 + 900000))
            packets.append(make_ts_packet(0x100, 126000 + 900000 + 36000,
                                          126000 + 900000 + 36000,
                                          126000 + 900000 + 36000))
            with open(src, "wb") as fh:
                fh.write(b"".join(packets))
            res = repair._detect_issues_uncached(src, raw_json=self._fake_raw())
            self.assertTrue(res.edits)
            self.assertTrue(res.gaps)
            repair_video(src, res, out1)
            repair_video(src, replace(res, edits=[]), out2)
            with open(out1, "rb") as f1, open(out2, "rb") as f2:
                self.assertEqual(f1.read(), f2.read())
            # 修复后空洞与起点偏移均已消除（人造 TS 无 PAT/PMT，
            # 用同一份 raw_json 避免 ffprobe 把它判成 no_video）
            after = repair._detect_issues_uncached(out1, raw_json=self._fake_raw())
            self.assertEqual(after.gaps, [])
            self.assertEqual(after.min_tick, 0)
            self.assertFalse(after.has_fixable)


class TestDetectLogging(unittest.TestCase):
    def test_log_detect_result_records_all_issues(self):
        from app.core import logger
        with tempfile.TemporaryDirectory() as td:
            old_dir = logger._DIR
            logger._DIR = td
            try:
                res = DetectResult(
                    path="x.ts", is_ts=True,
                    issues=[Issue("time_gap", "时间戳存在空洞", "空洞 1 处", True, "warn"),
                            Issue("audio_short_0", "音轨不完整", "视频 10s 音频 5s", False, "warn")],
                    gaps=[(100, 90000)], total_gap_ticks=90000,
                    declared_duration=10.0, content_duration=9.0, packet_count=1000,
                )
                log_detect_result(res, "体检")
                with open(logger.current_log_path(), encoding="utf-8") as fh:
                    lines = fh.read().splitlines()
                self.assertEqual(len(lines), 3)
                self.assertRegex(
                    lines[0], r"^\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2}\.\d{3} \[INFO\]")
                self.assertIn("空洞 1 处 / 累计 1.00s", lines[0])
                self.assertIn("code=time_gap", lines[1])
                self.assertIn("可修复=是", lines[1])
                self.assertIn("code=audio_short_0", lines[2])
                self.assertIn("可修复=否", lines[2])
                self.assertIn("视频 10s 音频 5s", lines[2])
            finally:
                logger._DIR = old_dir


if __name__ == "__main__":
    unittest.main()
