"""PNG / APNG 底层编解码工具（仅依赖标准库）。

包含：
- PNG 签名与分块（chunk）读写、CRC32 校验；
- 8-bit RGBA（color type 6）非隔行扫描行的反滤波（filter 0..4）；
- RGBA 原始帧的 PNG/zlib 编码（filter 0）；
- fcTL 控制块打包。

解析主流程在 :mod:`apng_reverse.reverse`，本模块只提供无状态/小块工具。
"""

from __future__ import annotations

import struct
import zlib
from typing import Callable, Optional

from .errors import APNGError, IMAGE_DATA_CORRUPT, TRUNCATED

PNG_SIGNATURE = bytes(
    [0x89, 0x50, 0x4E, 0x47, 0x0D, 0x0A, 0x1A, 0x0A]
)

IHDR = b"IHDR"
ACTL = b"acTL"
FCTL = b"fcTL"
IDAT = b"IDAT"
FDAT = b"fdAT"
IEND = b"IEND"

# 输入契约：边长 <= 512、8 bit、RGBA、非隔行
MAX_SIDE = 512
BIT_DEPTH = 8
COLOR_TYPE_RGBA = 6
INTERLACE_NONE = 0
CHANNELS = 4
BPP = CHANNELS  # 8-bit RGBA 每像素字节数


def crc32_bytes(data: bytes) -> int:
    return zlib.crc32(data) & 0xFFFFFFFF


def chunk_packet(chunk_type: bytes, data: bytes) -> bytes:
    """把类型+数据打包成完整 PNG 分块（含长度与 CRC）。"""
    if len(chunk_type) != 4:
        raise ValueError("chunk type must be exactly 4 bytes")
    crc = crc32_bytes(chunk_type + data)
    return (
        struct.pack(">I", len(data))
        + chunk_type
        + data
        + struct.pack(">I", crc)
    )


def write_chunk(out: Callable[[bytes], int], chunk_type: bytes, data: bytes) -> None:
    """向可写对象（``write(bytes)->int``）写入一个完整分块。"""
    out(chunk_packet(chunk_type, data))


def pack_fctl(
    sequence_number: int,
    width: int,
    height: int,
    x_offset: int,
    y_offset: int,
    delay_num: int,
    delay_den: int,
    dispose_op: int,
    blend_op: int,
) -> bytes:
    """打包 26 字节 fcTL 数据。"""
    return struct.pack(
        ">IIIIIHHBB",
        sequence_number,
        width,
        height,
        x_offset,
        y_offset,
        delay_num & 0xFFFF,
        delay_den & 0xFFFF,
        dispose_op & 0xFF,
        blend_op & 0xFF,
    )


def parse_fctl(data: bytes) -> dict:
    if len(data) != 26:
        raise APNGError(
            "INVALID_STRUCTURE",
            f"fcTL 数据长度应为 26 字节，实际 {len(data)} 字节",
        )
    (
        seq,
        width,
        height,
        x,
        y,
        delay_num,
        delay_den,
        dispose,
        blend,
    ) = struct.unpack(">IIIIIHHBB", data)
    return {
        "seq": seq,
        "width": width,
        "height": height,
        "x": x,
        "y": y,
        "delay_num": delay_num,
        "delay_den": delay_den,
        "dispose": dispose,
        "blend": blend,
    }


def encode_rgba_frame(rgba: bytes | bytearray, width: int, height: int,
                      compress_level: int = 6) -> bytes:
    """把一帧完整 RGBA8 图像编码为单个 zlib 流（每行 filter=0）。

    输入长度必须恰为 ``width*height*4``。
    """
    row_bytes = width * CHANNELS
    if len(rgba) != row_bytes * height:
        raise ValueError(
            f"RGBA 帧长度 {len(rgba)} 与 {width}x{height} 不符 "
            f"(期望 {row_bytes * height})"
        )
    filtered = bytearray(height * (row_bytes + 1))
    src = memoryview(rgba)
    for r in range(height):
        dst_base = r * (row_bytes + 1)
        src_base = r * row_bytes
        filtered[dst_base] = 0  # filter None
        filtered[dst_base + 1: dst_base + 1 + row_bytes] = src[
            src_base: src_base + row_bytes
        ]
    compressor = zlib.compressobj(compress_level, zlib.DEFLATED, 15)
    return compressor.compress(bytes(filtered)) + compressor.flush()


def decode_rgba_frame(blob: bytes | bytearray, width: int, height: int) -> bytes:
    """解码 :func:`encode_rgba_frame` 产出的单帧 zlib 流。

    该编码固定每行前缀 filter=0（None），因此解压后去掉每行 1 字节
    filter 标记即可得到 ``width*height*4`` 的原始 RGBA 字节。
    """
    try:
        raw = zlib.decompressobj().decompress(bytes(blob))
    except zlib.error as exc:
        raise APNGError(
            IMAGE_DATA_CORRUPT, f"帧暂存 zlib 流解压失败：{exc}"
        ) from exc
    row_bytes = width * CHANNELS
    stride = row_bytes + 1
    expected = height * stride
    if len(raw) != expected:
        raise APNGError(
            IMAGE_DATA_CORRUPT,
            f"解码帧长度不符：期望 {expected} 字节（含 filter 标记），"
            f"实际 {len(raw)}",
        )
    out = bytearray(height * row_bytes)
    for r in range(height):
        src = r * stride
        if raw[src] != 0:
            raise APNGError(
                IMAGE_DATA_CORRUPT,
                f"暂存帧第 {r} 行 filter 类型为 {raw[src]}，本流水线仅写 filter=0",
            )
        dst = r * row_bytes
        out[dst:dst + row_bytes] = raw[src + 1:src + stride]
    return bytes(out)


def unfilter_scanline(
    filter_type: int,
    line: bytearray,
    prev: bytes | bytearray,
    bpp: int = BPP,
) -> None:
    """对一条扫描线原地反滤波。

    ``line`` 长度为 ``width*bpp``，存放的是该扫描线去掉 filter 字节后的
    滤波数据；返回时被改写为重建后的像素字节。``prev`` 是上一条已重建
    扫描线（长度相同）。
    """
    n = len(line)
    if filter_type == 0:  # None
        return
    if filter_type == 1:  # Sub: Recon(x) = Filt(x) + Recon(x-bpp)
        for i in range(bpp, n):
            line[i] = (line[i] + line[i - bpp]) & 0xFF
    elif filter_type == 2:  # Up: Recon(x) = Filt(x) + Recon(up=x)
        for i in range(n):
            line[i] = (line[i] + prev[i]) & 0xFF
    elif filter_type == 3:  # Avg
        for i in range(n):
            left = line[i - bpp] if i >= bpp else 0
            line[i] = (line[i] + ((left + prev[i]) >> 1)) & 0xFF
    elif filter_type == 4:  # Paeth
        for i in range(n):
            a = line[i - bpp] if i >= bpp else 0
            b = prev[i]
            c = prev[i - bpp] if i >= bpp else 0
            p = a + b - c
            pa = abs(p - a)
            pb = abs(p - b)
            pc = abs(p - c)
            if pa <= pb and pa <= pc:
                pr = a
            elif pb <= pc:
                pr = b
            else:
                pr = c
            line[i] = (line[i] + pr) & 0xFF
    else:
        raise APNGError(
            IMAGE_DATA_CORRUPT,
            f"不支持的 PNG 滤波类型 {filter_type}（合法值 0..4）",
        )


def alpha_over_pixel(
    sr: int, sg: int, sb: int, sa: int,
    dr: int, dg: int, db: int, da: int,
) -> tuple[int, int, int, int]:
    """Straight RGBA 的 source-over 合成（8-bit 定点，结果保证在 0..255）。

    推导（alpha 以 0..255 表示）：
        Ao      = sa + da*(255-sa)/255
        Co      = (sr*sa + dr*da*(255-sa)/255) / Ao
    分子分母同乘 255，得到整数除法且范围自洽：
        Den     = sa*255 + da*(255-sa)
        Co      = (sr*sa*255 + dr*da*(255-sa)) // Den
        out_a   = round(Den / 255)
    """
    if sa == 255:
        return sr, sg, sb, 255
    if sa == 0:
        return dr, dg, db, da
    inv = 255 - sa
    den = sa * 255 + da * inv
    r = (sr * sa * 255 + dr * da * inv) // den
    g = (sg * sa * 255 + dg * da * inv) // den
    b = (sb * sa * 255 + db * da * inv) // den
    out_a = (den + 127) // 255
    return r, g, b, out_a


def blend_over_row(
    src: bytearray | bytes,
    dst: bytearray,
    dst_offset: int,
    pixel_count: int,
) -> None:
    """把一条 RGBA 源扫描线以 alpha OVER 合成到画布 ``dst``。

    原地写入 ``dst[dst_offset:dst_offset + pixel_count*4]``。
    三条快路径：源全透明跳过；源不透明直接替换；目标不透明时使用
    经典 ``(src*sa + dst*(255-sa))/255``（输出 alpha 恒为 255）。
    仅在源/目标都半透明的罕见情况下走 :func:`alpha_over_pixel` 的
    量纲一致定点公式。
    """
    for px in range(pixel_count):
        i = px * 4
        sa = src[i + 3]
        j = dst_offset + i
        if sa == 0:
            continue
        if sa == 255:
            dst[j] = src[i]
            dst[j + 1] = src[i + 1]
            dst[j + 2] = src[i + 2]
            dst[j + 3] = 255
            continue
        da = dst[j + 3]
        if da == 255:
            inv = 255 - sa
            dst[j] = (src[i] * sa + dst[j] * inv) // 255
            dst[j + 1] = (src[i + 1] * sa + dst[j + 1] * inv) // 255
            dst[j + 2] = (src[i + 2] * sa + dst[j + 2] * inv) // 255
            dst[j + 3] = 255
            continue
        r, g, b, a = alpha_over_pixel(
            src[i], src[i + 1], src[i + 2], sa,
            dst[j], dst[j + 1], dst[j + 2], da,
        )
        dst[j], dst[j + 1], dst[j + 2], dst[j + 3] = r, g, b, a


class FrameStreamDecoder:
    """逐扫描线消费一帧 PNG 的 zlib 数据。

    用法：
    ``dec = FrameStreamDecoder(width, height, on_row)``
    多次 ``feed(compressed_bytes)``，最后 ``finish()``；``on_row(row_index, pix)``
    会在每条扫描线重建完成时被调用，``pix`` 为该帧矩形内一行 RGBA 像素。
    """

    def __init__(
        self,
        width: int,
        height: int,
        on_row: Callable[[int, bytearray], None],
        chunk_label: str = "frame",
    ) -> None:
        self.width = width
        self.height = height
        self._on_row = on_row
        self._label = chunk_label
        self.row_stride = 1 + width * CHANNELS
        self._dco = zlib.decompressobj()
        self._pending = bytearray()
        self._prev = bytearray(width * CHANNELS)
        self.rows_done = 0
        self.eof = False

    def feed(self, compressed: bytes, error_offset: Optional[int] = None) -> None:
        try:
            decompressed = self._dco.decompress(compressed)
        except zlib.error as exc:
            raise APNGError(
                IMAGE_DATA_CORRUPT,
                f"{self._label} 的图像数据 zlib 解压失败：{exc}",
                offset=error_offset,
                chunk=self._label,
            ) from exc
        if decompressed:
            self._pending.extend(decompressed)
        self._drain(error_offset)

    def finish(self, error_offset: Optional[int] = None) -> None:
        try:
            tail = self._dco.flush()
        except zlib.error as exc:
            raise APNGError(
                IMAGE_DATA_CORRUPT,
                f"{self._label} 的图像数据 zlib 流不完整：{exc}",
                offset=error_offset,
                chunk=self._label,
            ) from exc
        if tail:
            self._pending.extend(tail)
        self._drain(error_offset)
        self.eof = self._dco.eof
        if self.rows_done != self.height:
            raise APNGError(
                TRUNCATED,
                f"{self._label} 扫描线数量不足：期望 {self.height} 行，"
                f"实际重建 {self.rows_done} 行（末帧数据可能被截断）",
                offset=error_offset,
                chunk=self._label,
            )
        if self._pending:
            raise APNGError(
                IMAGE_DATA_CORRUPT,
                f"{self._label} 解压后存在多余字节 {len(self._pending)} 个，"
                "与帧矩形尺寸不符",
                offset=error_offset,
                chunk=self._label,
            )

    def _drain(self, error_offset: Optional[int]) -> None:
        while len(self._pending) >= self.row_stride:
            row = bytes(self._pending[: self.row_stride])
            del self._pending[: self.row_stride]
            filter_type = row[0]
            if filter_type > 4:
                raise APNGError(
                    IMAGE_DATA_CORRUPT,
                    f"{self._label} 出现非法滤波类型 {filter_type}",
                    offset=error_offset,
                    chunk=self._label,
                )
            pix = bytearray(row[1:])
            unfilter_scanline(filter_type, pix, self._prev)
            self._prev = bytearray(pix)
            self._on_row(self.rows_done, pix)
            self.rows_done += 1
