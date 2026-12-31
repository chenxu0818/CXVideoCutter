"""广告起点检测：右上角多尺度「广告」角标 + 时序稳定性判据（8 线程，零新增依赖）。

只标记疑似广告起点，不判定广告结尾、不自动剪辑。内置 FFmpeg 精简版无
rawvideo muxer / png 编码器，因此以 mjpeg 管道输出右上角 ROI，
由 PySide6 自带 QImage.fromData 解码为灰度字节，纯 Python 计算高频特征相关。

采样策略：按全局关键帧序号每 STEP 个取一个采样点，交错分给 WORKERS 个线程；
命中后往前逐个关键帧回退，找到该段广告的第一个关键帧。每片起点回退可能
跨过分片边界，因此允许回退到全局序号 0（不做片内截断）。

角标位置、字号与样式在不同频道/广告段之间会漂移（例如 CCTV9 的大号「广告」、
CCTV8 的小号白字描边「广告」/OTC 广告/「广告创意」、北京卫视的细描边「广告」），
因此把右上角 520x320（1920x1080 基准，约右上 1/4）缩放到 208x128 后，用 5 套
基础模板 × 3 个尺度（0.7/1.0/1.3）在扩大后的区域做滑窗匹配；用积分图 + 稀疏
笔画点加速粗筛、Top 候选 ±2 像素精算，再对采样点命中做前后帧同位置稳定性复核，
兼顾跨台泛化、抗误报与速度。
"""

from __future__ import annotations

import base64
import concurrent.futures
import hashlib
import json
import os
import struct
import subprocess
import threading
import time
import zlib
from typing import Callable, List, Optional, Sequence, Tuple

from PySide6.QtGui import QImage

from .cleanup import cache_subdir
from .ffmpeg import FFMPEG, NO_WINDOW, PROC_BOX_LOCK
from .logger import log_info

# 广告检测需启动上千次 ffmpeg 进程，源码环境优先使用项目内置精简版（与打包 EXE
# 一致、启动明显快于系统完整版）；打包后内置路径不存在，自动回退 FFMPEG（_MEIPASS）。
_BUNDLED_FFMPEG = os.path.normpath(os.path.join(
    os.path.dirname(__file__), "..", "..", "build_tools", "ffmpeg-install", "bin", "ffmpeg.exe"
))
AD_FFMPEG = _BUNDLED_FFMPEG if (os.name == "nt" and os.path.isfile(_BUNDLED_FFMPEG)) else FFMPEG

# 右上角搜索区域（以 1920x1080 为基准，其他分辨率按比例换算；保持 0.4 缩放比）
ROI_W = 208
ROI_H = 128
FW, FH = ROI_W - 2, ROI_H - 2
ROI_FEATURE_LEN = FW * FH  # 26040
ROI_REF = (1400, 0, 520, 320)
STEP = 25
WORKERS = 8
THRESHOLD = 0.51
TEMPLATE_VERSION = 5

# 扩大后的滑窗范围（高频特征坐标系，对应原始画面 x≈1410..1865, y≈10..270）
SEARCH_X = (4, 186)
SEARCH_Y = (4, 108)
SEARCH_STRIDE = 2
FINE_RADIUS = 2
# 三级粗筛：12 点全扫 -> 48 点复筛 -> ±2 精算，兼顾速度与精度
COARSE1_POINTS = 12
COARSE2_POINTS = 48
TOP1_CANDIDATES = 60
TOP2_CANDIDATES = 4
PREFILTER1 = 0.05
PREFILTER2 = 0.15
SPARSE_POINTS = 60
# 尺度自适应：9 套精选模板覆盖不同电视台/广告段的角标字号差异
TEMPLATE_SCALES = (0.7, 1.0, 1.3)
_TEMPLATE_KEEP = {
    "T9@1.0", "T9B@1.0", "T8@1.0", "T8C@1.0", "OTC@1.0",
    "T8@0.7", "T9B@0.7", "T8@1.3", "T8C@1.3",
}
# 时序稳定性：采样点命中后在 t±1s、t±2s 复核同位置（±4 特征像素），至少 2 帧通过
TEMPORAL_OFFSETS = (-2.0, -1.0, 1.0, 2.0)
TEMPORAL_MIN_HITS = 2
TEMPORAL_THRESHOLD = 0.45
TEMPORAL_POS_TOL = 4

# 五套角标高频模板（各自 tw x th 的 float16 小端，zlib + base64 固化）
# 覆盖 CCTV9 大/中号「广告」、CCTV8 小号「广告」、OTC「广告」与「广告创意」。
_TEMPLATE_SPECS = [
    ("T9", 42, 22, "eNqFVStw4zAQXVhYWGgYaCCgyeSjpE4vbfyR5NxMoWFhwIFAw0LDwsDCwIOGgYaBgYGFB2+9Xsv5TauZ2LK0u3pv92kDQxjCAOoRAHhzfD/yD2AEit7j+uE90xxytDvQPFfQhymIZh0k+wCuTnBv3Ph9/GZbidGmMMwVWeDYxtsEdyYAu3QzJwQin2G8AceS5AeI8GzM0/PvGpFC/3e3vjbnFoxSMD7Inr/CLNrMqzBfAPSsmqlFGWYvZfgVqxlGfCIrjOdHeXR4LiLvxQuryI/K6D5RseMrGyZl6oeHWOlVXCVSw+Odvk/mOoulfjOHlwZClpZPX1GV+HEZFrEfbTHWNlbJWnsJoxRtLrNL/BcJQFxmZbuFd31lI1xFoGaIGXqqMw2BCqi+M8rrFPr5lBgsT517t8/vw1hRZna8T9UJmhpi1YaXlWrHq+mwtBXjQdo7GkasGHWfObDX+3JvCvtpd0bbN3uwVXhn1lbbe/uKq6V9IPTqVxu0NMROYrWli9MqgDXw0yBOrL2tcWxbf+GyXKP9OWK/vRn4nKzMyQkAExdLdKw/9D79RLY6/Wf3FtKtlenOeikYp+lx46EWG1JQU0nOnnR3SDQnrfRNXIK0Nml4Noj+ao4yYET9rlJdTe6uNUI7K8OMRq3ln2WbvVwRxjHtDvgUPLkMar7nGuFKBoVxmR/XfamnHzTzGjlc57qjr4fbfKHQbUdrOsFxeX1fnF54fsAbV0S+zWxlerZCHZZ2Y4/Gs9LmIWFgjyIqFw6PPKl+F493sesEN+DN/JTshfOjG9ZW8iSucD2I+9U3o9NWnWt51iPEhQ3hYy01Pb/+NxCIdgS0eoJb/AcONrIo"),
    ("T9B", 40, 22, "eNqVVNuVozAMVQlTAiXkgw8OB4iSwISH7aQESkgJLoUSUoJLSAmUkBJWko1NZnY/VhxssKVr6UoyAJSQ08NShJnEIg1VeIHWi7B+8jO2NNT0sIVHKLc90a08xvvOC67zL+B21svYM89P2bdXsavgGBBKGWtA2Mk8JP/8OYIJmfG/X3q/KREgXOSn8b4tI053tSo3wGQ1jg8F6mG+zGZz1/O46sWsE4w43I0zaOwtojXJH9stiiK+YCc+nKCae/ymE6awPy1aeGMZo1NdiJNji4LXdYC/i9jPt7Tgbr80mqCHHKNtZ0XfR9t6Dl0rmWEWLuIn89VDzuy/lTB0ZivxqWQb9D5K/jMlNoyLlPGL58Gz7rRTb/PQq17NU7txNYty+nDLzOFOJ2x1wCK18lIhs8fAAIadWFP/lIJ0m2gLrrdDtCp99JKfC+/L18l22Ug57mDKKJNz7xLDjSAWsY6Fr8R28JtQhDV46kVlgx0oswp6GHDY5aCmSHLhiPI5T3gV/Ngtwb96w1rVz9DcKBxUcuquJhZfk8fgVYhSNEqv735hHbzNSZj1WjyeXjp4mno833Up8YgTVybVb48d1fR3qA3GamIe+cu4NqAkHM9+uXnx1HZY1VMd1EMjcTeP71useogdzt28cZhqfbuJKno4il99sfTRF9YupaLPP6qoiniddAAk72L/th/3RB4wa8HhW63a1W8RNKroYUH9U5Mlyh1VwpmsitCJxUc8n1+wu8HSark7J+0Uu5v3/7HyXffs5j8+NaRs"),
    ("T8", 30, 20, "eNqFU61y4zAQXhiYRzAsDDDweOJUzjmJ7cjyytcHyCMYFgoWBhYaFgYWChYUGAYePBh48FZr2fF0OnermbWs/f8+CQAiSCCGFFiMgGHdZeOUyGBLu5hPEncwmk26bGbea9baqbPu1HhsM86ym3nC8zyOJfjp9ELf1P3MHvz3mOMbCuyrtsrRYIdveqgDGusbtngqRHnRUXN5AsmdcTWUAs3uUq0quw8kVqK0aI9USwVDNKzUKZ81kfl6xYeGbyRQRg47rLvyi5FQsbt+msvuGFGWRdOqMwpNfcqletA9XvXn04QnBGXQeLwdynuK/EGY/1sotzn+HvoUZuBt71gwHNlLW69qUd9ILyXeUXVsqxvyPva8A/MeOcRaPzl1AL2y2vfF3P7RPH/sOU0gJB2Z1P33c8TCV+1vBPmepRlR2fpqm/G2dMezEvVVX9E0iKJG9HFkPal3jhP5OC/XZMRE8dLYQ1f8KlfSZK1Cvj00QTzdzYwruIrpdPJ/RLfOO8gnXJLxFZA8OkxOhWfm8T4te4WcP6O/yKPMyHU5z5P6N5COnEPs8hOOie9w6pzzr6eJN8yn8BVjWiF3FDJjAweu5pqtES1mZeJ3w9YQwr+UzIUI"),
    ("T8C", 66, 24, "eNrFVn/SnCAMzVE8hH8wjK7IIuJ3ij1KjtKjeJQepSEJCPujM5352sKsqwLh5eUlCPAtbYS/2wztcHXzjfuPvHbU/9xmfjZPVmedPSmaa+11Z3l0+mOOBAGgw5gfz8Bvb/Rz1MFtsOQXw9EgAcizRlx5vK5Cmj+k8q62G9yvB/T99nnN+xFtXzra2GBEVtCfX80+uQlOODfyZ8lIXBwOwufBPhLszGDr/YyB8C2wnpFm32hNdDv5eZNdzw1W3MBj5mHDO1nl6CieL/adGTp55zM2XI8Qy+2Z9MY9+e9dOCNZW2mPO4QhoSPsMms9Ca8LNDbR2EysZyw5BqvYxMx0GNg2MhM/ksaJOcJQmHLhgw6Oz3oh65ee3Mucvb7LLAGkRifWZcaJ3RwB9i7j3YuartxyqUbEkr1RNIar2OUr6zozoTgW9ig68VRmknaQZ7i9Ux7ri6zZN3kLGq/XfJSs9xDOgAkPiOgpLhth2HEn1tdin2J+gySZI6r/cVTMFvs8WNWHDonmylzygPGGD4z3SncaU9WWXDFpjhrC4JlDqV+eePNvFJDqu1xfjOilZDCupO5EXFM2DYnwb6J7yVXVGjxYeRIP5oJVQ17M3U5z9h97r7yLXS0rftuiLCcZuyhryyM1scva8ihZDUN6qlPsr4usTcnbVWtHq+HQKN508bFcFf0bvqxww76Gokxiasoav3yrGV40tj7Hn7wbuwptSgTo/8bKNS+nUeHXXXWW7Ex9Prs9R+rn0dR0S1rvvKHKsz2dEEbzUO8ppzaKPnFIv0jVLLqmXtAonzoYHkepMRyfuaiRlKEakBkUqwaBizWTWv5BdcjIWeMTd2lR4zty/KlSUmaKJu94ULTmts6hJ98Pl+t2qv6Z7hzJ/o4vWbE0Z91rm6nbj6NOYz9XC1XNtTb85mxmb+ZSQ/jePulm0ee75DezuNVzGbR+Tjpz4TvX1Y6Cy/DXxth16L4/jGI03Et9tDpum1kj79Z+I43NetC9/v332//+fvzYfgFrEtJ7"),
    ("OTC", 26, 28, "eNqFVCuS4zAQbbgwRzAcGGDgctkZJbYT+ZNYdgIWLPARBgwIFAycIwxcOHChjmC40EcI2ANsq1tWXFM7tVJFn3Z/Xr/uCCIAiCDECRDjmmiBe0R3O+b9cQ7dvoUE5wZ/Ka4pShL6wraJ049xAghdQBlIjXOS73LCM5RwMDlGY5+8WzTwXg4lfDUSvXV6KeMQDfxnDDWh4/PRrrKb6o+OTmddj2o4/T4DrDson7obyk1NMSK2WZ3pDr/6ifaXHmBsgpMiDxot4RkOM3oAdUEp5qPbEbGZ/EZ6fy6eQUSDGXpmf1yYr2un99byQ1np64U+xsQ0wG7OF/1304moIA1RfOsJR8sZ3ZTLmSoxSdJRY/PWsfVV/ex0Tjy3UpkKMOYk9Y7R6UOw4B7xZO60e0inUlekzQyFUyn2X5IfD5XlRmcu+2fqjMxIIU2+iCQgE7WWwBGF53/zqB1qYb+IAopBehHh8p7Chwy1y3/0MN5sLmQRushg67lqVS/VqoPGyoJONfcjVKSx9ZVARKawl+/90qVBbteNzjDLPaEXvntcNne11F/bvigEYnhrFgxEFINQBT31SQIxMx9Q56nWKYuFM4wTVE/K9QmPWlOHGIoquDeZx431Px65CnNuQbVS9waaq3KZJv5V8HUXM8f5pwrbrsnd62HrC2bv/v8s/zy2iGHmNHKYUnpFODbX3vYeVpKqk85Vomix95vNiJy3LfmaMVou4S9BoZPZ"),
]


def _decode_template(b64: str, tw: int, th: int) -> Tuple[float, ...]:
    return struct.unpack(f"<{(tw - 2) * (th - 2)}e", zlib.decompress(base64.b64decode(b64)))


def _make_sparse(tpl: Sequence[float], tw: int, th: int) -> Tuple[List[Tuple[int, int, float]], float, float]:
    """提取模板中高频能量最大的若干笔画点，用于积分图稀疏粗筛。"""
    pts = []
    for y in range(th - 2):
        row = y * (tw - 2)
        for x in range(tw - 2):
            v = tpl[row + x]
            if v > 2.0:
                pts.append((v, y, x))
    pts.sort(reverse=True)
    pts = pts[:SPARSE_POINTS]
    st = sum(v for v, _, _ in pts)
    st2 = sum(v * v for v, _, _ in pts)
    return [(y, x, v) for v, y, x in pts], st, st2


def _resize_template(tpl: Sequence[float], tw: int, th: int,
                     scale: float) -> Tuple[Tuple[float, ...], int, int]:
    """按面积平均缩放高频模板，保持笔画能量，覆盖不同字号的角标。"""
    cw, ch = tw - 2, th - 2
    dw = max(6, int(round(cw * scale)))
    dh = max(6, int(round(ch * scale)))
    nw, nh = dw + 2, dh + 2
    out: List[float] = []
    for y in range(dh):
        sy0, sy1 = y * ch / dh, (y + 1) * ch / dh
        iy0, iy1 = int(sy0), max(int(sy0) + 1, min(ch, int(sy1) + 1))
        for x in range(dw):
            sx0, sx1 = x * cw / dw, (x + 1) * cw / dw
            ix0, ix1 = int(sx0), max(int(sx0) + 1, min(cw, int(sx1) + 1))
            s = 0.0
            n = 0
            for yy in range(iy0, iy1):
                for xx in range(ix0, ix1):
                    s += tpl[yy * cw + xx]
                    n += 1
            out.append(s / max(1, n))
    return tuple(out), nw, nh


def _build_templates() -> List[Tuple[Tuple[float, ...], int, int,
                                     List[Tuple[int, int, float]], float, float]]:
    out = []
    for name, tw, th, b64 in _TEMPLATE_SPECS:
        base = _decode_template(b64, tw, th)
        for scale in TEMPLATE_SCALES:
            if f"{name}@{scale}" not in _TEMPLATE_KEEP:
                continue
            tpl, nw, nh = (base, tw, th) if scale == 1.0 else _resize_template(base, tw, th, scale)
            sparse, st, st2 = _make_sparse(tpl, nw, nh)
            out.append((tpl, nw, nh, sparse, st, st2))
    return out


_TEMPLATES = _build_templates()


def roi_highpass(gray: bytes) -> List[float]:
    """计算大 ROI 的高频亮笔画特征（与模板同源）。"""
    w, h = ROI_W, ROI_H
    if len(gray) < w * h:
        return []
    hp: List[float] = []
    for y in range(1, h - 1):
        row = y * w
        prev = row - w
        nxt = row + w
        for x in range(1, w - 1):
            c = gray[row + x]
            nb = (gray[prev + x] + gray[nxt + x] + gray[row + x - 1] + gray[row + x + 1]) / 4
            hp.append(max(0.0, c - nb))
    return hp


def _correlation(a: Sequence[float], b: Sequence[float]) -> float:
    n = min(len(a), len(b))
    if n < 2:
        return 0.0
    ma = sum(a[:n]) / n
    mb = sum(b[:n]) / n
    num = 0.0
    da = 0.0
    db = 0.0
    for i in range(n):
        x = a[i] - ma
        y = b[i] - mb
        num += x * y
        da += x * x
        db += y * y
    if da <= 0 or db <= 0:
        return 0.0
    return num / (da * db) ** 0.5


def _window_correlation(big: Sequence[float], tpl: Sequence[float],
                        tw: int, th: int, ox: int, oy: int) -> float:
    """计算 big 中 (ox, oy) 起始的 tw x th 窗口与 tpl 的相关系数。"""
    bw = FW
    n = (tw - 2) * (th - 2)
    sb = 0.0
    st = 0.0
    for y in range(1, th - 1):
        br = (oy + y - 1) * bw + ox
        tr = (y - 1) * (tw - 2)
        for x in range(1, tw - 1):
            sb += big[br + x - 1]
            st += tpl[tr + x - 1]
    mb = sb / n
    mt = st / n
    num = 0.0
    da = 0.0
    db = 0.0
    for y in range(1, th - 1):
        br = (oy + y - 1) * bw + ox
        tr = (y - 1) * (tw - 2)
        for x in range(1, tw - 1):
            b = big[br + x - 1] - mb
            t = tpl[tr + x - 1] - mt
            num += b * t
            da += b * b
            db += t * t
    return num / (da * db) ** 0.5 if da > 0 and db > 0 else 0.0


def _build_integral(big: Sequence[float]) -> Tuple[List[float], List[float]]:
    """构建一阶/二阶积分图，用于 O(1) 求任意窗口的和与平方和。"""
    stride = FW + 1
    i1 = [0.0] * (stride * (FH + 1))
    i2 = [0.0] * (stride * (FH + 1))
    for y in range(FH):
        r0 = y * stride
        r1 = r0 + stride
        b0 = y * FW
        s1 = 0.0
        s2 = 0.0
        for x in range(FW):
            v = big[b0 + x]
            s1 += v
            s2 += v * v
            i1[r1 + x + 1] = i1[r0 + x + 1] + s1
            i2[r1 + x + 1] = i2[r0 + x + 1] + s2
    return i1, i2


def _sparse_stats(sparse: Sequence[Tuple[int, int, float]],
                  n: int) -> Tuple[Sequence[Tuple[int, int, float]], float, float]:
    """取能量最高的前 n 个笔画点，返回 (子集, 和, 平方和)。"""
    pts = sparse[:n]
    s = sum(v for _, _, v in pts)
    return pts, s, sum(v * v for _, _, v in pts)


def _fast_best(big: Sequence[float], tpl: Sequence[float], tw: int, th: int,
               sparse: List[Tuple[int, int, float]], st: float, st2: float,
               i1: Sequence[float], i2: Sequence[float]) -> Tuple[float, int, int]:
    """积分图 + 三级稀疏笔画点粗筛，再对 Top 候选 ±FINE_RADIUS 精算相关系数。

    第一层用 12 个最强笔画点全扫扩大后的右上角区域，第二层用 48 点对 Top
    候选复筛，最后精算 Top4 的 ±2 邻域；返回 (最佳相关系数, ox, oy)。
    """
    stride = FW + 1
    n = (tw - 2) * (th - 2)
    sp1, st1, st21 = _sparse_stats(sparse, COARSE1_POINTS)
    sp2, st2_, st22 = _sparse_stats(sparse, COARSE2_POINTS)
    n1, n2 = len(sp1), len(sp2)
    if n1 < 2 or n2 < 2:
        return 0.0, -1, -1
    mt1, db1 = st1 / n1, st21 - n1 * (st1 / n1) ** 2
    mt2, db2 = st2_ / n2, st22 - n2 * (st2_ / n2) ** 2
    if db1 <= 0 or db2 <= 0:
        return 0.0, -1, -1
    x_hi = min(FW - (tw - 2), SEARCH_X[1])
    y_hi = min(FH - (th - 2), SEARCH_Y[1])
    c1s = []
    for oy in range(SEARCH_Y[0], y_hi + 1, SEARCH_STRIDE):
        r1 = oy * stride
        r2 = (oy + th - 2) * stride
        for ox in range(SEARCH_X[0], x_hi + 1, SEARCH_STRIDE):
            c1 = ox
            c2 = ox + tw - 2
            sb = i1[r2 + c2] - i1[r1 + c2] - i1[r2 + c1] + i1[r1 + c1]
            sb2 = i2[r2 + c2] - i2[r1 + c2] - i2[r2 + c1] + i2[r1 + c1]
            da = sb2 - sb * sb / n
            if da <= 1e-6:
                continue
            mb = sb / n
            dot = 0.0
            for dy, dx, v in sp1:
                dot += big[(oy + dy) * FW + ox + dx] * v
            s = (dot - n1 * mb * mt1) / (da * db1) ** 0.5
            if s >= PREFILTER1:
                c1s.append((s, ox, oy, da, mb))
    if not c1s:
        return 0.0, -1, -1
    c1s.sort(reverse=True)
    c2s = []
    for _, ox, oy, da, mb in c1s[:TOP1_CANDIDATES]:
        dot = 0.0
        for dy, dx, v in sp2:
            dot += big[(oy + dy) * FW + ox + dx] * v
        s = (dot - n2 * mb * mt2) / (da * db2) ** 0.5
        if s >= PREFILTER2:
            c2s.append((s, ox, oy))
    if not c2s:
        return 0.0, -1, -1
    c2s.sort(reverse=True)
    seen = set()
    result = (0.0, -1, -1)
    for _, ox, oy in c2s[:TOP2_CANDIDATES]:
        for dy in range(-FINE_RADIUS, FINE_RADIUS + 1):
            for dx in range(-FINE_RADIUS, FINE_RADIUS + 1):
                x, y = ox + dx, oy + dy
                if x < SEARCH_X[0] or x > x_hi or y < SEARCH_Y[0] or y > y_hi:
                    continue
                if (x, y) in seen:
                    continue
                seen.add((x, y))
                s = _window_correlation(big, tpl, tw, th, x, y)
                if s > result[0]:
                    result = (s, x, y)
    return result


def badge_score_detail(
    gray: bytes,
    near: Optional[Tuple[int, int, int, int]] = None,
) -> Tuple[float, int, int, int]:
    """返回 (最佳相关系数, ox, oy, 模板序号)。

    near=(tpl_idx, ox, oy, tol) 时只对该模板在已知位置 ±tol 邻域精算，
    用于回退找起点 / 向后探测 / 时序复核，避免每帧重跑全范围滑窗。
    """
    big = roi_highpass(gray)
    if len(big) != ROI_FEATURE_LEN:
        return 0.0, -1, -1, -1
    if near is not None:
        idx, ox, oy, tol = near
        if idx < 0 or idx >= len(_TEMPLATES):
            return 0.0, -1, -1, -1
        tpl, tw, th, _, _, _ = _TEMPLATES[idx]
        x_hi = min(FW - (tw - 2), SEARCH_X[1])
        y_hi = min(FH - (th - 2), SEARCH_Y[1])
        best = (0.0, ox, oy, idx)
        for dy in range(-tol, tol + 1):
            y = oy + dy
            if y < SEARCH_Y[0] or y > y_hi:
                continue
            for dx in range(-tol, tol + 1):
                x = ox + dx
                if x < SEARCH_X[0] or x > x_hi:
                    continue
                s = _window_correlation(big, tpl, tw, th, x, y)
                if s > best[0]:
                    best = (s, x, y, idx)
        return best
    i1, i2 = _build_integral(big)
    best = (0.0, -1, -1, -1)
    for idx, (tpl, tw, th, sparse, st, st2) in enumerate(_TEMPLATES):
        s, ox, oy = _fast_best(big, tpl, tw, th, sparse, st, st2, i1, i2)
        if s > best[0]:
            best = (s, ox, oy, idx)
    return best


def badge_score(gray: bytes) -> float:
    """返回当前 ROI 与所有多尺度「广告」角标模板的最佳滑窗相关系数。"""
    return badge_score_detail(gray)[0]


def _crop_filter(width: int, height: int) -> str:
    rx, ry, rw, rh = ROI_REF
    x = int(width * rx / 1920)
    y = int(height * ry / 1080)
    cw = max(16, int(width * rw / 1920))
    ch = max(16, int(height * rh / 1080))
    return f"crop={cw}:{ch}:{x}:{y},scale={ROI_W}:{ROI_H}"


def extract_roi_gray(path: str, t: float, crop_filter: str,
                     proc_box: Optional[list] = None) -> Optional[bytes]:
    """抽取单个时间点的右上角 ROI 灰度字节（208x128），失败返回 None。"""
    cmd = [AD_FFMPEG, "-v", "error", "-ss", str(max(0, int(t))), "-i", path,
           "-frames:v", "1", "-vf", crop_filter,
           "-f", "image2", "-vcodec", "mjpeg", "-update", "1", "pipe:1"]
    proc = None
    data = b""
    try:
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                                creationflags=NO_WINDOW)
        if proc_box is not None:
            with PROC_BOX_LOCK:
                proc_box.append(proc)
        # communicate 期间保留在 proc_box 中，取消时可立即 kill；
        # 超时后也要 wait() 回收子进程，避免僵尸进程。
        data, _ = proc.communicate(timeout=30)
    except (OSError, subprocess.TimeoutExpired):
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
            except OSError:
                pass
            try:
                proc.wait(timeout=5)
            except (subprocess.TimeoutExpired, OSError):
                pass
        return None
    finally:
        if proc is not None and proc_box is not None:
            with PROC_BOX_LOCK:
                try:
                    proc_box.remove(proc)
                except ValueError:
                    pass
    if not data:
        return None
    image = QImage.fromData(data)
    if image.isNull() or image.width() < ROI_W or image.height() < ROI_H:
        return None
    if image.format() != QImage.Format.Format_Grayscale8:
        image = image.convertToFormat(QImage.Format.Format_Grayscale8)
    return b"".join(bytes(image.constScanLine(y)[:ROI_W]) for y in range(ROI_H))


def _cache_key(path: str, step: int, threshold: float) -> str:
    st = os.stat(path)
    raw = f"{os.path.abspath(path)}|{st.st_size}|{st.st_mtime_ns}|" \
          f"{TEMPLATE_VERSION}|{step}|{threshold}|{ROI_REF}"
    return hashlib.sha256(raw.encode("utf-8", "replace")).hexdigest()[:24]


def _cache_path(path: str, step: int = STEP, threshold: float = THRESHOLD) -> str:
    return os.path.join(cache_subdir("detect"), f"ad_{_cache_key(path, step, threshold)}.json")


def cached_ad_starts(path: str, step: int = STEP,
                     threshold: float = THRESHOLD) -> Optional[List[float]]:
    """读取广告起点缓存；未命中或源文件已变返回 None。"""
    try:
        with open(_cache_path(path, step, threshold), "r", encoding="utf-8") as fh:
            data = json.load(fh)
        return [float(v) for v in data.get("starts", [])]
    except (OSError, ValueError, TypeError):
        return None


def save_ad_starts(path: str, starts: Sequence[float], step: int = STEP,
                   threshold: float = THRESHOLD) -> None:
    """写入广告起点缓存（与关键帧缓存解耦）。"""
    try:
        tmp = _cache_path(path, step, threshold) + f".{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as fh:
            json.dump({"version": TEMPLATE_VERSION, "starts": [round(float(v), 4) for v in starts]}, fh)
        os.replace(tmp, _cache_path(path, step, threshold))
    except OSError:
        pass


class AdStreamDetector:
    """可增量喂入关键帧的广告起点检测器（8 线程，步长与去重语义不变）。

    关键帧扫描按时间顺序递增产出，因此每积累到稳定前缀（尾部保留 step+5 个
    关键帧，供向前回退和段内向后探测使用）即可派发采样任务，与扫描重叠执行；
    finish() 收尾剩余帧、统一去重并写缓存。
    """

    def __init__(
        self,
        path: str,
        width: int = 1920,
        height: int = 1080,
        step: int = STEP,
        workers: int = WORKERS,
        threshold: float = THRESHOLD,
        should_stop: Optional[Callable[[], bool]] = None,
        progress_cb: Optional[Callable[[int], None]] = None,
        proc_box: Optional[list] = None,
    ):
        self.path = path
        self.crop_filter = _crop_filter(width, height)
        self.step = max(1, int(step))
        self.threshold = threshold
        self.should_stop = should_stop
        self.progress_cb = progress_cb
        self.proc_box = proc_box
        self.frames: List[float] = []
        self.hits: List[Tuple[int, int, int]] = []  # (first_idx, end_idx, hit_idx)
        self.covered: List[Tuple[int, int]] = []   # 已确认属于同一广告段的区间
        self.dispatched = 0
        self.total_samples = 0
        self.done_count = 0
        self.cancelled = False
        self.lock = threading.Lock()
        self.worker_count = max(1, int(workers))
        self.executor = concurrent.futures.ThreadPoolExecutor(max_workers=self.worker_count)
        self.futures: List[concurrent.futures.Future] = []
        self.start_clock = time.monotonic()

    def _stopped(self) -> bool:
        return bool(self.should_stop and self.should_stop())

    def _score_at(self, index: int, detail: bool = False,
                  near: Optional[Tuple[int, int, int, int]] = None):
        if index < 0 or index >= len(self.frames):
            return (0.0, -1, -1, -1) if detail else False
        gray = extract_roi_gray(self.path, self.frames[index], self.crop_filter, self.proc_box)
        if gray is None:
            return (0.0, -1, -1, -1) if detail else False
        result = badge_score_detail(gray, near)
        if detail:
            return result
        return result[0] >= self.threshold

    def _verify_temporal(self, index: int, tpl_idx: int, ox: int, oy: int) -> bool:
        """通用时序判据：命中点前后 ±1s/±2s 在同一位置持续出现角标才确认。

        滤掉单帧浅色背景/画面文字造成的偶发误报；对任意新频道只要角标稳定
        显示若干秒即可通过，不依赖该频道的具体字形模板。
        """
        hits = 0
        base_t = float(self.frames[index])
        near = (tpl_idx, ox, oy, TEMPORAL_POS_TOL)
        for dt in TEMPORAL_OFFSETS:
            if self._stopped():
                with self.lock:
                    self.cancelled = True
                return False
            t = base_t + dt
            if t < 0:
                continue
            gray = extract_roi_gray(self.path, t, self.crop_filter, self.proc_box)
            if gray is None:
                continue
            s, _, _, _ = badge_score_detail(gray, near)
            if s >= TEMPORAL_THRESHOLD:
                hits += 1
                if hits >= TEMPORAL_MIN_HITS:
                    return True
        return False

    def _in_covered(self, index: int) -> bool:
        return any(lo <= index <= hi for lo, hi in self.covered)

    def _check_sample(self, index: int, known_n: int) -> None:
        try:
            with self.lock:
                if self._in_covered(index):
                    self._report_done()
                    return
            score, ox, oy, tpl_idx = self._score_at(index, detail=True)
            if score >= self.threshold and self._verify_temporal(index, tpl_idx, ox, oy):
                step = self.step
                # 回退/向后探测只在同一模板的已知位置 ±2 邻域精算，避免每帧全范围滑窗
                near = (tpl_idx, ox, oy, 2)
                first = 0
                for back in range(1, step + 1):
                    prev = index - back
                    if prev < 0:
                        first = 0
                        break
                    if self._stopped():
                        with self.lock:
                            self.cancelled = True
                        return
                    if not self._score_at(prev, near=near):
                        first = prev + 1
                        break
                    first = prev
                # 从命中点向后探测至角标消失（最多 step 帧），仅用于合并同一广告段
                # 的重复起点，不标记结尾、不输出区间；浅色背景下角标得分会短暂低于
                # 阈值，允许连续 2 帧低分容错，避免一段广告出现多个三角。
                end = index
                miss = 0
                for fwd in range(1, step + 1):
                    nxt = index + fwd
                    if nxt >= known_n:
                        break
                    if self._stopped():
                        with self.lock:
                            self.cancelled = True
                        return
                    if self._score_at(nxt, near=near):
                        end = nxt
                        miss = 0
                    else:
                        miss += 1
                        if miss >= 3:
                            break
                with self.lock:
                    self.hits.append((first, end, index))
                    self.covered.append((first, end))
            self._report_done()
        except Exception:
            with self.lock:
                self.cancelled = True
            raise

    def _report_done(self) -> None:
        with self.lock:
            self.done_count += 1
            if self.progress_cb and (self.done_count % 32 == 0
                                     or self.done_count >= self.total_samples):
                self.progress_cb(min(100, int(self.done_count * 100 / max(1, self.total_samples))))

    def _dispatch(self, limit: int) -> None:
        with self.lock:
            known_n = len(self.frames)
            while self.dispatched < limit:
                index = self.dispatched
                self.dispatched += self.step
                if self._stopped():
                    self.cancelled = True
                    return
                self.total_samples += 1
                self.futures.append(self.executor.submit(self._check_sample, index, known_n))

    def feed(self, frames: Sequence[float]) -> None:
        """喂入按时间递增的新关键帧，并派发已稳定的前缀。"""
        if self._stopped() or self.cancelled:
            return
        with self.lock:
            self.frames.extend(float(t) for t in frames)
            limit = max(0, len(self.frames) - self.step - 5)
        self._dispatch(limit)

    def finish(self) -> List[float]:
        """收尾剩余采样点，统一去重、写缓存并返回广告起点列表。"""
        with self.lock:
            limit = len(self.frames)
            futures = list(self.futures)
        self._dispatch(limit)
        with self.lock:
            futures = list(self.futures)
        try:
            for f in futures:
                f.result()
        finally:
            self.executor.shutdown(wait=True)
        if self.cancelled or self._stopped():
            return []
        with self.lock:
            hits = sorted(self.hits)
            frames = list(self.frames)
        result: List[float] = []
        intervals: List[Tuple[int, int]] = []
        last_first = -10 ** 9
        merge_gap = 2 * self.step + 10
        for first, end, _ in hits:
            if any(first <= prev_end for _, prev_end in intervals):
                continue
            intervals.append((first, end))
            if first - last_first >= merge_gap:
                result.append(float(frames[first]))
                last_first = first
        save_ad_starts(self.path, result, self.step, self.threshold)
        log_info(f"[广告] 检测结束: {self.path} 耗时 {time.monotonic() - self.start_clock:.2f}s "
                 f"起点数 {len(result)} 线程数 {self.worker_count} "
                 f"步长 {self.step} 阈值 {self.threshold:.2f}")
        return result


def detect_ad_starts(
    path: str,
    keyframes: Sequence[float],
    width: int = 1920,
    height: int = 1080,
    step: int = STEP,
    workers: int = WORKERS,
    threshold: float = THRESHOLD,
    should_stop: Optional[Callable[[], bool]] = None,
    progress_cb: Optional[Callable[[int], None]] = None,
    proc_box: Optional[list] = None,
) -> List[float]:
    """8 线程分片检测广告起点，返回按时间排序的关键帧时间点列表。

    采样点按全局关键帧序号对齐（0, step, 2*step...），命中后往前逐个关键帧
    回退，直到遇到非广告帧，取其下一帧作为广告起点。与流式版本共用同一实现。
    """
    if len(keyframes) < 2:
        return []
    detector = AdStreamDetector(
        path, width, height, step, workers, threshold,
        should_stop, progress_cb, proc_box,
    )
    detector.feed(keyframes)
    return detector.finish()
