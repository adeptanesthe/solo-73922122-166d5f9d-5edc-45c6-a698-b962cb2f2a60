#!/usr/bin/env python3
"""APNG 倒放服务自测套件（仅依赖标准库；Pillow/ffmpeg 仅在外部校验时使用）。

运行：
    python3 -m unittest discover -s tests -v
或：
    python3 tests/test_apng.py
"""

from __future__ import annotations

import http.client
import importlib.util
import json
import os
import struct
import sys
import tempfile
import threading
import unittest
import zlib
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO))

from apng_reverse import codec  # noqa: E402
from apng_reverse.errors import APNGError  # noqa: E402
from apng_reverse.reverse import (  # noqa: E402
    CompressedFrameStore,
    build_reversed_animation,
    build_reversed_spill,
    convert_to_file,
)
from apng_reverse.server import create_server  # noqa: E402

SAMPLE = REPO / "samples" / "sample_512x512_240.apng"
TRUNCATED = REPO / "samples" / "sample_512x512_240_truncated.apng"
BAD_DIR = REPO / "samples" / "bad"


# ---------------------------------------------------------------- 辅助

def load_generator():
    spec = importlib.util.spec_from_file_location(
        "make_samples", REPO / "samples" / "make_samples.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def walk_chunks(data: bytes):
    """yield (offset, type, data) 遍历 PNG 分块（不校验 CRC）。"""
    assert data[:8] == codec.PNG_SIGNATURE
    pos = 8
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        ctype = data[pos + 4:pos + 8]
        dstart = pos + 8
        dend = dstart + length
        yield pos, ctype, data[dstart:dend]
        pos = dend + 4
        if ctype == codec.IEND:
            return


def read_controls(path: Path):
    data = path.read_bytes()
    ihdr = None
    actl = None
    fctls = []
    for off, ctype, d in walk_chunks(data):
        if ctype == codec.IHDR:
            ihdr = struct.unpack(">IIBBBBB", d)
        elif ctype == codec.ACTL:
            actl = struct.unpack(">II", d)
        elif ctype == codec.FCTL:
            fctls.append((off, codec.parse_fctl(d)))
    return ihdr, actl, fctls


class ServerContext:
    def __init__(self):
        self.httpd = create_server("127.0.0.1", 0)
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, daemon=True
        )

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *exc):
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=10)


def post_raw(port: int, body: bytes, content_type: str = "image/apng",
             path: str = "/api/v1/reverse"):
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=120)
    try:
        conn.request("POST", path, body=body,
                     headers={"Content-Type": content_type})
        resp = conn.getresponse()
        data = resp.read()
        return resp.status, {k.lower(): v for k, v in resp.getheaders()}, data
    finally:
        conn.close()


def post_multipart(port: int, filename: str, payload: bytes,
                   field: str = "file"):
    boundary = "----apngtestboundary7q2x"
    body = b"--" + boundary.encode() + b"\r\n"
    body += (
        f'Content-Disposition: form-data; name="{field}"; '
        f'filename="{filename}"\r\n'
    ).encode()
    body += b"Content-Type: image/apng\r\n\r\n"
    body += payload + b"\r\n"
    body += b"--" + boundary.encode() + b"--\r\n"
    return post_raw(
        port, body,
        content_type=f"multipart/form-data; boundary={boundary}",
    )


# ---------------------------------------------------------------- 单元

class FilterTests(unittest.TestCase):
    """验证五种 PNG 扫描线反滤波实现（构造已知像素的滤波流）。"""

    def _roundtrip_filter(self, ftype: int, raw: bytes, w: int, h: int):
        bpp = 4
        stride = w * bpp
        filtered_rows = []
        prev = bytes(stride)
        for y in range(h):
            cur = raw[y * stride:(y + 1) * stride]
            f = bytearray(stride)
            for i in range(stride):
                x = cur[i]
                left = cur[i - bpp] if i >= bpp else 0
                up = prev[i]
                if ftype == 0:
                    v = x
                elif ftype == 1:
                    v = (x - left) & 0xFF
                elif ftype == 2:
                    v = (x - up) & 0xFF
                elif ftype == 3:
                    v = (x - ((left + up) >> 1)) & 0xFF
                else:
                    a = left
                    b = up
                    c = prev[i - bpp] if i >= bpp else 0
                    p = a + b - c
                    pa, pb, pc = abs(p - a), abs(p - b), abs(p - c)
                    pr = a if (pa <= pb and pa <= pc) else (
                        b if pb <= pc else c)
                    v = (x - pr) & 0xFF
                f[i] = v
            filtered_rows.append(bytes([ftype]) + bytes(f))
            prev = cur
        stream = zlib.compress(b"".join(filtered_rows), 9)
        rows = []
        dec = codec.FrameStreamDecoder(
            w, h, lambda idx, pix: rows.append(bytes(pix)), "unit-test")
        dec.feed(stream)
        dec.finish()
        return b"".join(rows)

    def test_all_filters(self):
        w, h = 3, 2
        raw = bytes([
            # row0: 不透明彩色
            255, 0, 0, 255,  0, 255, 0, 255,  0, 0, 255, 255,
            # row1: 带半透明与渐变
            10, 20, 30, 128,  200, 100, 50,  64,  9, 8, 7, 3,
        ])
        for ftype in range(5):
            with self.subTest(filter=ftype):
                out = self._roundtrip_filter(ftype, raw, w, h)
                self.assertEqual(out, raw)

    def test_alpha_formula_in_range(self):
        for sa in range(0, 256, 17):
            for da in range(0, 256, 23):
                r, g, b, a = codec.alpha_over_pixel(
                    123, 200, 50, sa, 40, 80, 160, da)
                for v in (r, g, b, a):
                    self.assertGreaterEqual(v, 0)
                    self.assertLessEqual(v, 255)


class StructureTests(unittest.TestCase):
    def test_ihdr_rejects_oversize_and_interlace(self):
        def make_ihdr(width, height, bit=8, ctype=6, interlace=0):
            return codec.chunk_packet(
                codec.IHDR, struct.pack(">IIBBBBB",
                                        width, height, bit, ctype, 0, 0, interlace))
        with tempfile.TemporaryDirectory() as td:
            for name, packet, code in [
                ("big", codec.PNG_SIGNATURE + make_ihdr(513, 512)
                 + codec.chunk_packet(codec.IEND, b""),
                 "UNSUPPORTED_FORMAT"),
                ("interlaced", codec.PNG_SIGNATURE + make_ihdr(64, 64, interlace=1)
                 + codec.chunk_packet(codec.IEND, b""),
                 "UNSUPPORTED_FORMAT"),
                ("rgb", codec.PNG_SIGNATURE + make_ihdr(64, 64, ctype=2)
                 + codec.chunk_packet(codec.IEND, b""),
                 "UNSUPPORTED_FORMAT"),
                ("short", b"\x89PNG", "TRUNCATED"),
                ("badsig", b"NOTAPNG!" + b"\x00" * 32, "BAD_SIGNATURE"),
            ]:
                p = Path(td) / f"{name}.apng"
                p.write_bytes(packet)
                with self.subTest(name=name):
                    with self.assertRaises(APNGError) as cm:
                        build_reversed_spill(str(p), str(Path(td) / "f.raw"))
                    self.assertEqual(cm.exception.code, code)
                    self.assertIsNotNone(cm.exception.offset)


class SamplePipelineTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not SAMPLE.exists():
            raise unittest.SkipTest(
                "样片未生成，先运行 python3 samples/make_samples.py")
        cls.tmp = tempfile.TemporaryDirectory()
        # 新流水线：压缩帧暂存 frames.zlib（32 MiB 限额下约 2.8 MiB）
        cls.store_path = str(Path(cls.tmp.name) / "frames.zlib")
        cls.meta = build_reversed_animation(str(SAMPLE), cls.store_path)
        cls.gen = load_generator()

    @classmethod
    def tearDownClass(cls):
        cls.tmp.cleanup()

    def test_meta(self):
        m = self.meta
        self.assertEqual((m.width, m.height), (512, 512))
        self.assertEqual(m.frame_count, 240)
        self.assertEqual(m.num_plays, 0)
        self.assertEqual(len(m.delays), 240)
        # delay 与生成器时间轴逐帧一致（保留原停留时间的前提）
        for i in range(240):
            self.assertEqual(m.delays[i], self.gen.delay_for(i),
                             f"delay mismatch at frame {i}")
        # 压缩暂存：索引完整、文件远小于 32 MiB 单文件写入/总暂存上限，
        # 且索引长度之和恰好覆盖整个暂存文件（连续追加、无空洞）
        store = Path(m.store_path)
        self.assertTrue(store.exists())
        self.assertEqual(len(m.store_index), 240)
        self.assertLess(store.stat().st_size, 32 * 1024 * 1024)
        self.assertEqual(
            sum(length for _off, length in m.store_index),
            store.stat().st_size,
        )
        for off, length in m.store_index:
            self.assertGreater(length, 0)
            self.assertGreaterEqual(off, 0)

    def test_source_controls_cover_tricky_features(self):
        _ihdr, actl, fctls = read_controls(SAMPLE)
        self.assertEqual(actl, (240, 0))
        self.assertEqual(len(fctls), 240)
        disposes = {off_c[1]["dispose"] for off_c in fctls[1:]}
        blends = {off_c[1]["blend"] for off_c in fctls[1:]}
        self.assertIn(1, disposes)   # BACKGROUND
        self.assertIn(2, disposes)  # PREVIOUS（恢复前一画面）
        self.assertIn(1, blends)     # OVER 半透明叠加
        # 存在局部矩形（不是每帧都全画布）
        partial = [c for _, c in fctls[1:]
                   if not (c["width"] == 512 and c["height"] == 512
                           and c["x"] == 0 and c["y"] == 0)]
        self.assertGreater(len(partial), 100)
        # 所有矩形都在界内（生成器自身也必须合法）
        for _, c in fctls:
            self.assertGreater(c["width"], 0)
            self.assertGreater(c["height"], 0)
            self.assertLessEqual(c["x"] + c["width"], 512)
            self.assertLessEqual(c["y"] + c["height"], 512)

    def test_reversed_output_structure_and_pixels(self):
        out = Path(self.tmp.name) / "reversed.apng"
        meta = convert_to_file(str(SAMPLE), str(out))
        self.assertEqual(meta.frame_count, 240)
        data = out.read_bytes()
        self.assertTrue(data.startswith(codec.PNG_SIGNATURE))
        ihdr, actl, fctls = read_controls(out)
        self.assertEqual(ihdr[:2], (512, 512))
        self.assertEqual(ihdr[2], 8)    # bit depth
        self.assertEqual(ihdr[3], 6)    # RGBA
        self.assertEqual(ihdr[6], 0)    # 非隔行
        self.assertEqual(actl, (240, 0))
        self.assertEqual(len(fctls), 240)
        # 每帧都是全画布 SOURCE / NONE
        for _, c in fctls:
            self.assertEqual((c["width"], c["height"], c["x"], c["y"]),
                             (512, 512, 0, 0))
            self.assertEqual(c["blend"], 0)
            self.assertEqual(c["dispose"], 0)
        # delay 逐帧原样倒序
        src_delays = self.meta.delays
        for k, (_, c) in enumerate(fctls):
            self.assertEqual((c["delay_num"], c["delay_den"]),
                             src_delays[239 - k])
        # 像素：把输出再走一次正向合成（输出帧全为全画布 SOURCE/NONE，
        # 合成恒等），与压缩暂存中还原出的原片完整帧 F[239-k] 逐字节比对
        out_raw = str(Path(self.tmp.name) / "out_frames.raw")
        out_meta = build_reversed_spill(str(out), out_raw)
        out_bytes = Path(out_meta.frames_raw).read_bytes()
        fb = 512 * 512 * 4
        for k in range(240):
            a = out_bytes[k * fb:(k + 1) * fb]
            b = self.meta.read_frame_rgba(239 - k)
            self.assertEqual(a, b,
                             f"倒序帧 {k} 与原片完整帧 {239 - k} 不一致")

    def test_stored_blobs_match_fresh_raw_composite(self):
        """压缩暂存的每一帧解压后必须等于一次性 raw 合成的对应完整帧。"""
        with tempfile.TemporaryDirectory() as td:
            raw_path = str(Path(td) / "frames.raw")
            raw_meta = build_reversed_spill(str(SAMPLE), raw_path)
            raw_bytes = Path(raw_meta.frames_raw).read_bytes()
            fb = 512 * 512 * 4
            for i in range(240):
                self.assertEqual(
                    self.meta.read_frame_rgba(i),
                    raw_bytes[i * fb:(i + 1) * fb],
                    f"暂存帧 {i} 与 raw 合成帧不一致",
                )


class CompressedStoreTests(unittest.TestCase):
    """32 MiB 暂存限额相关的单元保障。"""

    def test_codec_rgba_frame_roundtrip(self):
        w, h = 5, 3
        frame = bytearray(w * h * 4)
        for y in range(h):
            for x in range(w):
                i = (y * w + x) * 4
                frame[i:i + 4] = bytes(
                    ((x * 51) & 0xFF, (y * 85) & 0xFF,
                     (x + y * 7) & 0xFF, (x * 40 + y * 30) & 0xFF)
                )
        blob = codec.encode_rgba_frame(bytes(frame), w, h, 6)
        self.assertEqual(codec.decode_rgba_frame(blob, w, h), bytes(frame))

    def test_store_budget_guard_raises_structured_error(self):
        with tempfile.TemporaryDirectory() as td:
            path = str(Path(td) / "store.zlib")
            # 确定性“噪声”帧（不可压缩，zlib 流远大于预算），预算故意压到 64 字节
            noisy = bytes(
                (i * 37 + (i >> 3) * 11 + (i & 7) * 5) & 0xFF
                for i in range(32 * 32 * 4)
            )
            store = CompressedFrameStore(path, compress_level=6, budget=64)
            try:
                with self.assertRaises(APNGError) as cm:
                    store.emit(0, bytearray(noisy), 32, 32)
                self.assertEqual(cm.exception.code, "STORAGE_LIMIT")
                self.assertIn("预算", cm.exception.message)
            finally:
                store.close()
            # 失败后文件句柄已关闭，临时目录可被整体清理
            self.assertTrue(Path(path).exists())

    def test_sample_store_fits_32mib_per_file_cap(self):
        with tempfile.TemporaryDirectory() as td:
            path = str(Path(td) / "frames.zlib")
            meta = build_reversed_animation(str(SAMPLE), path)
            size = Path(path).stat().st_size
            self.assertLess(size, 32 * 1024 * 1024)
            # 240 个单帧 blob 各自也远小于 32 MiB（索引长度即 blob 长度）
            self.assertLess(max(length for _o, length in meta.store_index),
                            32 * 1024 * 1024)


class BadSampleTests(unittest.TestCase):
    def _expect(self, path: Path, code: str, chunk: str | None = None):
        with tempfile.TemporaryDirectory() as td:
            raw = str(Path(td) / "f.raw")
            with self.assertRaises(APNGError) as cm:
                build_reversed_spill(str(path), raw)
            err = cm.exception
            self.assertEqual(err.code, code, f"{path.name}: {err}")
            self.assertIsNotNone(err.offset, "必须指出出错偏移")
            self.assertGreaterEqual(err.offset, 0)
            self.assertLess(err.offset, path.stat().st_size)
            if chunk:
                self.assertIsNotNone(err.chunk)
            return err

    def test_truncated_last_frame(self):
        err = self._expect(TRUNCATED, "TRUNCATED")
        self.assertIn("截断", err.message)

    def test_bad_signature(self):
        self._expect(BAD_DIR / "bad_signature.apng", "BAD_SIGNATURE",
                     chunk="signature")

    def test_bad_crc(self):
        err = self._expect(BAD_DIR / "bad_crc.apng", "CRC_MISMATCH")
        self.assertEqual(err.offset, 7573)  # 生成器记录的 CRC 字段偏移

    def test_rect_out_of_bounds(self):
        err = self._expect(BAD_DIR / "bad_rect.apng", "RECT_OUT_OF_BOUNDS")
        self.assertEqual(err.offset, 18065)  # 被篡改 fcTL 的块起始偏移
        self.assertIn("1024", err.message)


class HttpApiTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        if not SAMPLE.exists():
            raise unittest.SkipTest("样片未生成")
        cls.sample_bytes = SAMPLE.read_bytes()
        cls.trunc_bytes = TRUNCATED.read_bytes()

    def test_health_and_root(self):
        with ServerContext() as srv:
            conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=30)
            conn.request("GET", "/healthz")
            r = conn.getresponse()
            self.assertEqual(r.status, 200)
            payload = json.loads(r.read())
            self.assertTrue(payload["ok"])
            self.assertIn("file_write_limit_bytes", payload["limits"])
            conn.close()

            conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=30)
            conn.request("GET", "/")
            r = conn.getresponse()
            self.assertEqual(r.status, 200)
            self.assertIn("APNG", r.read().decode("utf-8"))
            conn.close()

            conn = http.client.HTTPConnection("127.0.0.1", srv.port, timeout=30)
            conn.request("GET", "/nope")
            r = conn.getresponse()
            self.assertEqual(r.status, 404)
            conn.close()

    def test_raw_reverse_ok_then_bad_then_ok(self):
        with ServerContext() as srv:
            # 正常片
            st, hdrs, body = post_raw(srv.port, self.sample_bytes)
            self.assertEqual(st, 200, body[:500])
            self.assertEqual(hdrs["content-type"], "image/apng")
            self.assertIn("attachment", hdrs["content-disposition"])
            self.assertEqual(hdrs["x-apng-frames"], "240")
            self.assertTrue(body.startswith(codec.PNG_SIGNATURE))
            out = Path(tempfile.mktemp(suffix=".apng"))
            out.write_bytes(body)
            _ihdr, actl, fctls = read_controls(out)
            self.assertEqual(actl, (240, 0))
            self.assertEqual(len(fctls), 240)
            out.unlink(missing_ok=True)

            # 坏片：截断 -> 400 结构化错误
            st, hdrs, body = post_raw(srv.port, self.trunc_bytes)
            self.assertEqual(st, 400)
            err = json.loads(body)["error"]
            self.assertEqual(err["code"], "TRUNCATED")
            self.assertIsNotNone(err["offset"])

            # CRC 坏片
            st, _h, body = post_raw(
                srv.port, (BAD_DIR / "bad_crc.apng").read_bytes())
            self.assertEqual(st, 400)
            self.assertEqual(json.loads(body)["error"]["code"], "CRC_MISMATCH")

            # 矩形越界
            st, _h, body = post_raw(
                srv.port, (BAD_DIR / "bad_rect.apng").read_bytes())
            self.assertEqual(st, 400)
            self.assertEqual(json.loads(body)["error"]["code"],
                             "RECT_OUT_OF_BOUNDS")

            # 坏片之后下一份正常片仍可转换（服务无状态污染）
            st, hdrs, body = post_raw(srv.port, self.sample_bytes)
            self.assertEqual(st, 200, body[:500])
            self.assertTrue(body.startswith(codec.PNG_SIGNATURE))
            self.assertEqual(hdrs["x-apng-frames"], "240")

    def test_multipart_upload(self):
        with ServerContext() as srv:
            st, hdrs, body = post_multipart(srv.port, "sample.apng",
                                            self.sample_bytes)
            self.assertEqual(st, 200, body[:500])
            self.assertTrue(body.startswith(codec.PNG_SIGNATURE))
            with tempfile.NamedTemporaryFile(suffix=".apng", delete=False) as tf:
                tf.write(body)
                tmpname = tf.name
            try:
                _ihdr, actl, fctls = read_controls(Path(tmpname))
                self.assertEqual(actl, (240, 0))
                self.assertEqual(len(fctls), 240)
            finally:
                os.unlink(tmpname)

    def test_bad_signature_over_http(self):
        with ServerContext() as srv:
            st, _h, body = post_raw(
                srv.port, (BAD_DIR / "bad_signature.apng").read_bytes())
            self.assertEqual(st, 400)
            err = json.loads(body)["error"]
            self.assertEqual(err["code"], "BAD_SIGNATURE")
            self.assertEqual(err["offset"], 0)


if __name__ == "__main__":
    unittest.main(verbosity=2)
