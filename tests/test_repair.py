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
from app.core.repair import (  # noqa: E402
    DetectResult, Issue, _load_detect_cache, _parse_packet, _pcr_position,
    _read_ts_field, _save_detect_cache, _write_pcr, _write_ts_field,
    available_output, cached_detect_result, detect_issues, repair_video,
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


if __name__ == "__main__":
    unittest.main()
