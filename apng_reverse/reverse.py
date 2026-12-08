"""APNG 倒放核心流水线（32 MiB 暂存限额适配）。

为什么不能直接把帧块倒序拼接：
APNG 的每一帧通常只是一个局部矩形，配合 ``blend_op``（替换/Alpha 叠加）
与 ``dispose_op``（保留/清背景/恢复前一画面）共同决定观众看到的完整画面。
直接倒排块会让合成状态与 disposal 顺序错乱，产生残影。

本模块的做法（内存/磁盘均有界，且兼容 Linux 单文件写入上限）：
1. 顺序解析整个文件：校验签名、每个分块 CRC、IHDR 输入契约、fcTL 矩形边界、
   末帧是否截断；任何错误都抛出带偏移的 :class:`APNGError`，拒绝生成。
   全部校验与正向合成在发送任何成功响应头之前完成，因此坏片一律在
   “下载开始前”返回 400 JSON 并标出原文件出错位置。
2. 按 APNG 规范正向模拟合成，得到每一帧“观众实际看到的完整画布” F_i
   （512x512 RGBA 每帧 1 MiB）。每完成一帧，立即用与输出相同的
   ``encode_rgba_frame(level=6)`` 压成约 8–14 KiB 的 zlib 流，顺序追加到
   请求临时目录下的单个 ``frames.zlib``，内存只保留 (offset, length) 索引
   与每帧 delay。
   交付样片 240 帧压缩后合计约 **2.8 MiB**（旧实现的 ``frames.raw`` 为
   240 MiB，会在 ``RLIMIT_FSIZE=32 MiB`` 下于第 33 帧触发 EFBIG/SIGXFSZ
   并导致 500）。
3. 按 i = N-1 .. 0 从 ``frames.zlib`` 定位读取对应 zlib 流，直接打包成
   “每帧全画布、SOURCE、dispose=NONE” 的新 APNG 分块流式写出；
   delay 原样照搬，``acTL.num_plays`` 原样保留。压缩字节与旧管线
   “先落 raw 再编码”完全一致，故输出像素/字节语义不变。

磁盘预算（单次请求）：``request.bin``（原始上传，样片约 0.6 MiB；
multipart 另加 ``input.apng`` 约 0.6 MiB）+ ``frames.zlib``（样片约
2.8 MiB），峰值约 4 MiB，远低于 32 MiB 总暂存预算与 32 MiB 单文件
写入上限；请求目录在服务层 ``finally`` 中整体删除。
"""

from __future__ import annotations

import os
import shutil
import struct
import tempfile
from dataclasses import dataclass, field
from typing import BinaryIO, Callable, Optional, Protocol

from . import codec
from .errors import (
    APNGError,
    BAD_SIGNATURE,
    CRC_MISMATCH,
    FRAME_COUNT_MISMATCH,
    INVALID_STRUCTURE,
    RECT_OUT_OF_BOUNDS,
    STORAGE_LIMIT,
    TRUNCATED,
    UNSUPPORTED_FORMAT,
)

#: 展柜现场给服务进程设定的 Linux 单文件写入上限（RLIMIT_FSIZE）：32 MiB。
#: Docker Compose 以 ``ulimits.fsize: 33554432`` 注入；本机可用
#: ``ulimit -f 32768``（单位 1024 字节块）等价复现。
FILE_WRITE_LIMIT_BYTES = 32 * 1024 * 1024

#: 单次请求临时文件总大小峰值预算（题目硬性指标，同样为 32 MiB）。
TEMP_BUDGET_BYTES = 32 * 1024 * 1024


@dataclass
class AnimationMeta:
    width: int
    height: int
    frame_count: int
    num_plays: int
    delays: list[tuple[int, int]] = field(default_factory=list)
    #: 压缩帧暂存文件（新流水线）：所有帧的 zlib 流顺序拼接于此。
    store_path: Optional[str] = None
    #: ``store_index[i] = (offset, length)``：第 i 个原片完整帧的 zlib 流位置。
    store_index: list[tuple[int, int]] = field(default_factory=list)
    #: 原始 RGBA 落盘路径（仅旧的 raw-sink 兼容入口使用）。
    frames_raw: Optional[str] = None
    source_path: Optional[str] = None

    @property
    def frame_bytes(self) -> int:
        return self.width * self.height * codec.CHANNELS

    def read_stored_blob(self, frame_index: int) -> bytes:
        """读取第 ``frame_index`` 帧在压缩暂存中的原始 zlib 字节。"""
        if not self.store_path:
            raise APNGError(INVALID_STRUCTURE, "压缩帧暂存不存在，无法读回帧数据")
        if not (0 <= frame_index < len(self.store_index)):
            raise APNGError(
                TRUNCATED,
                f"帧索引 {frame_index} 超出暂存索引范围（共 {len(self.store_index)} 帧）",
            )
        offset, length = self.store_index[frame_index]
        with open(self.store_path, "rb") as store_f:
            store_f.seek(offset)
            blob = store_f.read(length)
        if len(blob) != length:
            raise APNGError(
                TRUNCATED,
                f"读取暂存帧 {frame_index} 的 zlib 数据失败：期望 {length} 字节，"
                f"实际 {len(blob)}",
                offset=offset,
                chunk=f"frames.zlib[{frame_index}]",
            )
        return blob

    def read_frame_rgba(self, frame_index: int) -> bytes:
        """解压并还原第 ``frame_index`` 帧的完整 RGBA 画面（校验/测试用）。"""
        return codec.decode_rgba_frame(
            self.read_stored_blob(frame_index), self.width, self.height
        )


class FrameSink(Protocol):
    """正向合成每完成一帧时接收“观众看到的完整画布”。"""

    def emit(self, frame_index: int, canvas: bytearray,
             width: int, height: int) -> None: ...

    def close(self) -> None: ...


class RawFrameSink:
    """旧行为：每帧完整 RGBA 原样顺序写入一个文件（N*W*H*4 字节）。

    仅保留给直接调用底层流水线的测试/工具；在 32 MiB 写入限额下处理
    240 帧样片会触发 EFBIG——服务 API 已改用 :class:`CompressedFrameStore`。
    """

    def __init__(self, path: str):
        self.path = path
        self._f: Optional[BinaryIO] = open(path, "wb", buffering=1 << 20)

    def emit(self, frame_index: int, canvas: bytearray,
             width: int, height: int) -> None:
        assert self._f is not None
        self._f.write(canvas)

    def close(self) -> None:
        if self._f is not None:
            self._f.flush()
            self._f.close()
            self._f = None

    def __enter__(self) -> "RawFrameSink":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


class CompressedFrameStore:
    """压缩帧暂存：每帧编码为单个 zlib 流后顺序追加到一个文件。

    - 单文件路径即请求目录内的 ``frames.zlib``，对交付样片约 2.8 MiB，
      单帧 blob 最大约 14 KiB，任何时刻都远低于 32 MiB 的
      ``RLIMIT_FSIZE`` 单文件写入上限；
    - 写入前做累计预算检查，超限抛出带位置的 :class:`APNGError`，
      而不是让内核以 EFBIG/SIGXFSZ 打断请求；
    - 索引只存 ``(offset, length)``，240 帧约 2 KB，不占内存预算。
    """

    def __init__(self, path: str, compress_level: int = 6,
                 budget: int = TEMP_BUDGET_BYTES):
        self.path = path
        self.compress_level = compress_level
        self.budget = budget
        self._f: Optional[BinaryIO] = open(path, "wb", buffering=1 << 16)
        self.index: list[tuple[int, int]] = []
        self.used = 0
        self._closed = False

    def emit(self, frame_index: int, canvas: bytearray,
             width: int, height: int) -> None:
        assert self._f is not None
        blob = codec.encode_rgba_frame(
            canvas, width, height, self.compress_level
        )
        if self.used + len(blob) > self.budget:
            raise APNGError(
                STORAGE_LIMIT,
                f"本次请求的临时暂存预算 {self.budget} 字节（32 MiB）已用尽："
                f"写到第 {frame_index} 帧时本帧压缩数据 {len(blob)} 字节，"
                f"已用 {self.used} 字节；该输入超出限额下支持的规模",
                chunk=f"frame[{frame_index}]",
                extra={
                    "budget_bytes": self.budget,
                    "used_bytes": self.used,
                    "blob_bytes": len(blob),
                    "store_path": self.path,
                },
            )
        offset = self.used
        self._f.write(blob)
        self.used += len(blob)
        self.index.append((offset, len(blob)))

    def close(self) -> None:
        if not self._closed:
            assert self._f is not None
            self._f.flush()
            self._f.close()
            self._f = None
            self._closed = True

    def __enter__(self) -> "CompressedFrameStore":
        return self

    def __exit__(self, *exc: object) -> None:
        self.close()


def _read_exact(fp: BinaryIO, n: int, code: str, message: str,
                offset_hint: Optional[int] = None,
                chunk: Optional[str] = None) -> bytes:
    """精确读取 n 字节；EOF 时抛带位置的截断错误。"""
    chunks: list[bytes] = []
    remaining = n
    while remaining > 0:
        part = fp.read(remaining)
        if not part:
            at = fp.tell()
            raise APNGError(
                code,
                f"{message}：文件在偏移 {at} 处提前结束"
                f"（还需 {remaining} 字节）",
                offset=offset_hint if offset_hint is not None else at,
                chunk=chunk,
                detail=f"请求读取 {n} 字节，实际读到 {n - remaining} 字节",
            )
        chunks.append(part)
        remaining -= len(part)
    return b"".join(chunks)


def _check_rect(fc: dict, width: int, height: int, chunk_offset: int,
                label: str) -> None:
    w, h, x, y = fc["width"], fc["height"], fc["x"], fc["y"]
    problems = []
    if w <= 0 or h <= 0:
        problems.append(f"帧矩形宽高必须为正数（w={w}, h={h}）")
    if x < 0 or y < 0:
        problems.append(f"帧矩形偏移不能为负（x={x}, y={y}）")
    if w > 0 and x + w > width:
        problems.append(f"x({x}) + width({w}) = {x + w} 超过画布宽度 {width}")
    if h > 0 and y + h > height:
        problems.append(f"y({y}) + height({h}) = {y + h} 超过画布高度 {height}")
    if problems:
        raise APNGError(
            RECT_OUT_OF_BOUNDS,
            f"{label} 帧矩形越界：" + "；".join(problems),
            offset=chunk_offset,
            chunk=label,
            extra={
                "frame_rect": {"width": w, "height": h, "x": x, "y": y},
                "canvas": {"width": width, "height": height},
                "fcTL_field_offsets": {
                    "seq": chunk_offset + 8,
                    "width": chunk_offset + 12,
                    "height": chunk_offset + 16,
                    "x_offset": chunk_offset + 20,
                    "y_offset": chunk_offset + 24,
                },
            },
        )


def _parse_and_composite(
    source_path: str,
    sink: FrameSink,
    max_frames: int = 4096,
) -> tuple[int, int, int, int, list[tuple[int, int]]]:
    """遍历并正向合成 ``source_path``，每帧完整画面交给 ``sink.emit``。

    返回 ``(width, height, frame_count, num_plays, delays)``。
    任何损坏/越界/截断都抛 :class:`APNGError`；本函数不负责清理 ``sink``。
    """
    with open(source_path, "rb") as fp:
        file_size = os.fstat(fp.fileno()).st_size

        # ---- 1. PNG 签名 -------------------------------------------------
        sig = fp.read(8)
        if len(sig) < 8:
            raise APNGError(
                TRUNCATED,
                f"PNG 签名不完整：文件只有 {len(sig)} 字节（至少需要 8 字节）",
                offset=0,
                chunk="signature",
            )
        if sig != codec.PNG_SIGNATURE:
            raise APNGError(
                BAD_SIGNATURE,
                "文件签名错误：不是合法的 PNG/APNG 签名 "
                f"（读到 {sig.hex(' ')}，应为 "
                f"{codec.PNG_SIGNATURE.hex(' ')}）",
                offset=0,
                chunk="signature",
                detail=f"文件大小 {file_size} 字节",
            )

        width = height = 0
        num_plays = 0
        acTL_frames: Optional[int] = None
        acTL_offset: Optional[int] = None

        delays: list[tuple[int, int]] = []
        canvas = bytearray()  # 延迟到 IHDR 后分配

        # 当前帧状态
        fc: Optional[dict] = None
        fc_offset = -1
        frame_index = -1
        decoder: Optional[codec.FrameStreamDecoder] = None
        prev_snapshot: Optional[bytes] = None
        chunk_ordinal = 0
        saw_iend = False

        def finish_current_frame() -> None:
            """完成当前帧：收尾解码 -> 交给 sink 保存完整画布 -> 记录 delay
            -> 应用 disposal。"""
            nonlocal decoder, prev_snapshot, fc, frame_index
            if fc is None:
                return
            label = f"fcTL(帧 {frame_index})"
            if decoder is not None:
                decoder.finish(error_offset=fc_offset)
            if len(delays) <= frame_index:
                delays.append((fc["delay_num"], fc["delay_den"]))
            # 写出该帧“观众看到的完整画面”（必须在 disposal 改写画布之前）
            sink.emit(frame_index, canvas, width, height)
            # 应用本帧 disposal（影响下一帧的合成起点；F_i 已交给 sink）
            dispose = fc["dispose"]
            rx, ry, rw, rh = fc["x"], fc["y"], fc["width"], fc["height"]
            if dispose == 1:  # APNG_DISPOSE_OP_BACKGROUND：清空帧矩形
                zero_row = b"\x00" * (rw * codec.CHANNELS)
                for r in range(rh):
                    ro = (ry + r) * width * codec.CHANNELS + rx * codec.CHANNELS
                    canvas[ro: ro + rw * codec.CHANNELS] = zero_row
            elif dispose == 2:  # APNG_DISPOSE_OP_PREVIOUS：恢复合成前区域
                if prev_snapshot is None:
                    raise APNGError(
                        INVALID_STRUCTURE,
                        f"{label} 使用 dispose_op=2(恢复前一画面)，但未保存前置区域",
                        offset=fc_offset,
                        chunk=label,
                    )
                row_bytes = rw * codec.CHANNELS
                for r in range(rh):
                    ro = (ry + r) * width * codec.CHANNELS + rx * codec.CHANNELS
                    src = r * row_bytes
                    canvas[ro: ro + row_bytes] = prev_snapshot[src: src + row_bytes]
            # dispose == 0 (NONE)：保留画布
            decoder = None
            prev_snapshot = None

        def begin_frame(ctl: dict, offset: int) -> None:
            """根据 fcTL 建立新帧的解码器与 PREVIOUS 快照。"""
            nonlocal fc, fc_offset, frame_index, decoder, prev_snapshot
            finish_current_frame()
            frame_index += 1
            if frame_index >= max_frames:
                raise APNGError(
                    UNSUPPORTED_FORMAT,
                    f"帧数超过上限 {max_frames}（输入约定为小规模展播片）",
                    offset=offset,
                    chunk=f"fcTL(帧 {frame_index})",
                )
            _check_rect(ctl, width, height, offset, f"fcTL(帧 {frame_index})")
            fc = ctl
            fc_offset = offset
            # dispose=PREVIOUS：先保存合成前的帧矩形区域
            if ctl["dispose"] == 2:
                row_bytes = ctl["width"] * codec.CHANNELS
                snap = bytearray(ctl["height"] * row_bytes)
                for r in range(ctl["height"]):
                    ro = (ctl["y"] + r) * width * codec.CHANNELS + ctl["x"] * codec.CHANNELS
                    sr = r * row_bytes
                    snap[sr: sr + row_bytes] = canvas[ro: ro + row_bytes]
                prev_snapshot = bytes(snap)

            def on_row(row_idx: int, pix: bytearray) -> None:
                assert fc is not None
                y = fc["y"] + row_idx
                co = y * width * codec.CHANNELS + fc["x"] * codec.CHANNELS
                n = fc["width"] * codec.CHANNELS
                if fc["blend"] == 0:  # SOURCE：整矩形替换
                    canvas[co: co + n] = pix
                elif fc["blend"] == 1:  # OVER：Alpha 叠加
                    codec.blend_over_row(pix, canvas, co, fc["width"])
                else:
                    raise APNGError(
                        INVALID_STRUCTURE,
                        f"fcTL(帧 {frame_index}) 的 blend_op={fc['blend']} 非法"
                        "（仅支持 0=SOURCE / 1=OVER）",
                        offset=fc_offset,
                        chunk=f"fcTL(帧 {frame_index})",
                    )

            decoder = codec.FrameStreamDecoder(
                ctl["width"], ctl["height"], on_row,
                chunk_label=f"帧 {frame_index} 图像数据",
            )

        # ---- 2. 顺序遍历分块 ---------------------------------------------
        while True:
            chunk_start = fp.tell()
            header = fp.read(8)
            if not header:
                # 干净到达 EOF 却没有 IEND
                raise APNGError(
                    TRUNCATED,
                    "缺少 IEND 结束块，文件意外结束（末帧可能被截断）",
                    offset=chunk_start,
                    chunk=f"chunk#{chunk_ordinal}",
                    detail=f"文件大小 {file_size} 字节",
                )
            if len(header) < 8:
                raise APNGError(
                    TRUNCATED,
                    f"分块头部不完整：在偏移 {chunk_start} 处只读到 {len(header)} "
                    "字节（需要 8 字节长度+类型）",
                    offset=chunk_start,
                    chunk=f"chunk#{chunk_ordinal}",
                )
            length, ctype = struct.unpack(">I4s", header)
            type_name = ctype.decode("ascii", errors="replace")
            label = f"{type_name}#{chunk_ordinal}"

            # 声明长度异常大时尽早失败，避免无界分配
            if length > 256 * 1024 * 1024:
                raise APNGError(
                    INVALID_STRUCTURE,
                    f"{label} 声明的数据长度 {length} 字节超过 256 MiB 上限",
                    offset=chunk_start,
                    chunk=label,
                )

            data = _read_exact(
                fp, length, TRUNCATED,
                f"{label}（偏移 {chunk_start}）的分块数据被截断",
                offset_hint=chunk_start, chunk=label,
            )
            crc_bytes = _read_exact(
                fp, 4, TRUNCATED,
                f"{label}（偏移 {chunk_start}）的 CRC 字段被截断",
                offset_hint=chunk_start + 8 + length, chunk=label,
            )
            stored_crc = struct.unpack(">I", crc_bytes)[0]
            calc_crc = codec.crc32_bytes(ctype + data)
            crc_offset = chunk_start + 8 + length
            if stored_crc != calc_crc:
                raise APNGError(
                    CRC_MISMATCH,
                    f"{label} CRC 校验不符：存储值 0x{stored_crc:08X}，"
                    f"计算值 0x{calc_crc:08X}",
                    offset=crc_offset,
                    chunk=label,
                    detail=f"分块起始偏移 {chunk_start}；CRC 字段偏移 {crc_offset}",
                )

            # ---- 分块语义处理（CRC 已通过） ------------------------------
            if ctype == codec.IHDR:
                if chunk_ordinal != 0:
                    raise APNGError(
                        INVALID_STRUCTURE,
                        "IHDR 必须是文件的第一个分块",
                        offset=chunk_start, chunk=label,
                    )
                if length != 13:
                    raise APNGError(
                        INVALID_STRUCTURE,
                        f"IHDR 数据长度应为 13，实际 {length}",
                        offset=chunk_start + 8, chunk=label,
                    )
                (width, height, bit_depth, color_type,
                 compression, filter_method, interlace) = struct.unpack(
                    ">IIBBBBB", data
                )
                fmt_problems = []
                if not (1 <= width <= codec.MAX_SIDE):
                    fmt_problems.append(f"宽度 {width} 超过 {codec.MAX_SIDE}")
                if not (1 <= height <= codec.MAX_SIDE):
                    fmt_problems.append(f"高度 {height} 超过 {codec.MAX_SIDE}")
                if bit_depth != codec.BIT_DEPTH:
                    fmt_problems.append(f"位深 {bit_depth}（要求 8）")
                if color_type != codec.COLOR_TYPE_RGBA:
                    fmt_problems.append(
                        f"颜色类型 {color_type}（要求 6=RGBA）"
                    )
                if interlace != codec.INTERLACE_NONE:
                    fmt_problems.append(f"隔行模式 {interlace}（要求 0=非隔行）")
                if compression != 0 or filter_method != 0:
                    fmt_problems.append(
                        f"压缩/滤波方法非法（compression={compression}, "
                        f"filter={filter_method}）"
                    )
                if fmt_problems:
                    raise APNGError(
                        UNSUPPORTED_FORMAT,
                        "输入不符合契约（边长≤512 的非隔行 RGBA8）："
                        + "；".join(fmt_problems),
                        offset=chunk_start + 8,
                        chunk=label,
                        extra={"ihdr": {
                            "width": width, "height": height,
                            "bit_depth": bit_depth, "color_type": color_type,
                            "interlace": interlace,
                        }},
                    )
                canvas = bytearray(width * height * codec.CHANNELS)

            elif ctype == codec.ACTL:
                if length != 8:
                    raise APNGError(
                        INVALID_STRUCTURE,
                        f"acTL 数据长度应为 8，实际 {length}",
                        offset=chunk_start + 8, chunk=label,
                    )
                acTL_frames, num_plays = struct.unpack(">II", data)
                acTL_offset = chunk_start

            elif ctype == codec.FCTL:
                ctl = codec.parse_fctl(data)
                begin_frame(ctl, chunk_start)

            elif ctype == codec.IDAT:
                if width == 0:
                    raise APNGError(
                        INVALID_STRUCTURE, "IDAT 出现在 IHDR 之前",
                        offset=chunk_start, chunk=label,
                    )
                if frame_index < 0:
                    # 无 fcTL 的普通 PNG：把默认图像当作唯一首帧
                    ctl = {
                        "seq": 0, "width": width, "height": height,
                        "x": 0, "y": 0, "delay_num": 10, "delay_den": 100,
                        "dispose": 0, "blend": 0,
                    }
                    begin_frame(ctl, chunk_start)
                if frame_index != 0:
                    raise APNGError(
                        INVALID_STRUCTURE,
                        "IDAT（默认图像）只能属于第 0 帧，后续帧应使用 fdAT",
                        offset=chunk_start, chunk=label,
                    )
                if decoder is None:
                    raise APNGError(
                        INVALID_STRUCTURE, "IDAT 没有对应的活动帧解码器",
                        offset=chunk_start, chunk=label,
                    )
                decoder.feed(data, error_offset=chunk_start)

            elif ctype == codec.FDAT:
                if decoder is None or fc is None:
                    raise APNGError(
                        INVALID_STRUCTURE,
                        "fdAT 出现在任何 fcTL 之前",
                        offset=chunk_start, chunk=label,
                    )
                if length < 4:
                    raise APNGError(
                        TRUNCATED,
                        f"{label} 长度 {length} 小于 4 字节序号前缀",
                        offset=chunk_start, chunk=label,
                    )
                # fdAT 前 4 字节是 sequence_number，其余为该帧 zlib 数据
                decoder.feed(data[4:], error_offset=chunk_start)

            elif ctype == codec.IEND:
                finish_current_frame()
                saw_iend = True
                chunk_ordinal += 1
                break

            # 其余辅助块（tEXt/gAMA/sRGB/pHYs/bKGD 等）CRC 已校验，忽略
            chunk_ordinal += 1

        if not saw_iend:
            raise APNGError(
                TRUNCATED, "未遇到 IEND，APNG 可能被截断",
                offset=file_size, chunk="IEND",
            )

        frame_count = frame_index + 1
        if frame_count <= 0:
            raise APNGError(
                INVALID_STRUCTURE, "文件中没有任何帧（缺少 IHDR/IDAT 图像）",
                offset=0,
            )
        if acTL_frames is not None and acTL_frames != 0 and acTL_frames != frame_count:
            raise APNGError(
                FRAME_COUNT_MISMATCH,
                f"acTL 声明 {acTL_frames} 帧，但实际解析到 {frame_count} 个 fcTL 帧"
                "（末帧可能截断或块顺序错误）",
                offset=acTL_offset,
                chunk="acTL",
                extra={"declared_frames": acTL_frames, "actual_frames": frame_count},
            )
        if len(delays) != frame_count:
            # 兜底：正常路径下 finish 每帧都会记录
            delays = [(10, 100)] * frame_count

        return width, height, frame_count, num_plays, delays


def build_reversed_animation(
    source_path: str,
    store_path: str,
    max_frames: int = 4096,
    compress_level: int = 6,
) -> AnimationMeta:
    """解析 + 正向合成，把每帧完整画面压缩追加到 ``store_path``。

    成功返回 :class:`AnimationMeta`（含每帧 delay 与压缩帧索引）。
    任何损坏/越界/截断/暂存超限都抛 :class:`APNGError`，且不会产出可用结果。
    存储文件在成功或异常时都会关闭；异常时由调用方清理请求目录。
    """
    store = CompressedFrameStore(store_path, compress_level=compress_level)
    try:
        width, height, frame_count, num_plays, delays = _parse_and_composite(
            source_path, store, max_frames
        )
    except BaseException:
        store.close()
        raise
    store.close()
    return AnimationMeta(
        width=width,
        height=height,
        frame_count=frame_count,
        num_plays=num_plays,
        delays=delays,
        store_path=os.path.abspath(store_path),
        store_index=list(store.index),
        source_path=os.path.abspath(source_path),
    )


def build_reversed_spill(
    source_path: str,
    frames_raw_path: str,
    max_frames: int = 4096,
) -> AnimationMeta:
    """兼容入口：解析 + 正向合成，把完整帧以原始 RGBA 顺序写入
    ``frames_raw_path``（N*W*H*4 字节单文件）。

    服务 API 不使用本入口（240 帧样片 raw 约 240 MiB，超过 32 MiB
    单文件写入上限）；它保留给 CLI 之外的离线校验/旧测试。
    """
    with RawFrameSink(frames_raw_path) as sink:
        width, height, frame_count, num_plays, delays = _parse_and_composite(
            source_path, sink, max_frames
        )
    return AnimationMeta(
        width=width,
        height=height,
        frame_count=frame_count,
        num_plays=num_plays,
        delays=delays,
        frames_raw=os.path.abspath(frames_raw_path),
        source_path=os.path.abspath(source_path),
    )


def write_reversed_apng(meta: AnimationMeta, out_write: Callable[[bytes], int],
                        compress_level: int = 6) -> None:
    """把合成好的完整帧按倒序编码为新 APNG 并写出。

    输出每帧均为全画布矩形、blend=SOURCE、dispose=NONE，delay 照搬原片
    对应帧的 ``delay_num/delay_den``（含 den=0 的原始值，由播放器按
    APNG 规则解释为 100）。

    优先直接复用 :attr:`AnimationMeta.store_path` 中预压缩的 zlib 流
    （与旧管线现场编码逐字节相同）；若只有 ``frames_raw`` 则现场编码。
    """
    n = meta.frame_count
    w, h = meta.width, meta.height
    frame_bytes = meta.frame_bytes

    store_f: Optional[BinaryIO] = None
    raw_f: Optional[BinaryIO] = None
    if meta.store_path and os.path.exists(meta.store_path):
        store_f = open(meta.store_path, "rb")
    elif meta.frames_raw and os.path.exists(meta.frames_raw):
        raw_f = open(meta.frames_raw, "rb")
    else:
        raise APNGError(INVALID_STRUCTURE, "合成帧临时数据不存在，无法编码倒放结果")

    try:
        # PNG 签名不是分块，直接写出
        out_write(codec.PNG_SIGNATURE)
        codec.write_chunk(
            out_write, codec.IHDR,
            struct.pack(">IIBBBBB", w, h, codec.BIT_DEPTH,
                        codec.COLOR_TYPE_RGBA, 0, 0, codec.INTERLACE_NONE),
        )
        codec.write_chunk(out_write, codec.ACTL, struct.pack(">II", n, meta.num_plays))

        seq = 0
        for k in range(n):
            i = n - 1 - k  # 原片帧序号：倒序
            dn, dd = meta.delays[i]
            fctl_data = codec.pack_fctl(
                seq, w, h, 0, 0, dn, dd,
                dispose_op=0, blend_op=0,
            )
            codec.write_chunk(out_write, codec.FCTL, fctl_data)
            seq += 1

            if store_f is not None:
                if i >= len(meta.store_index):
                    raise APNGError(
                        TRUNCATED, f"缺少原帧 {i} 的压缩暂存索引",
                        chunk=f"frames.zlib[{i}]",
                    )
                offset, length = meta.store_index[i]
                store_f.seek(offset)
                compressed = store_f.read(length)
                if len(compressed) != length:
                    raise APNGError(
                        TRUNCATED,
                        f"读取倒序帧 {k}（原帧 {i}）的压缩数据失败："
                        f"期望 {length} 字节，实际 {len(compressed)}",
                        offset=offset,
                        chunk=f"frames.zlib[{i}]",
                    )
            else:
                assert raw_f is not None
                raw_f.seek(i * frame_bytes)
                frame_rgba = raw_f.read(frame_bytes)
                if len(frame_rgba) != frame_bytes:
                    raise APNGError(
                        TRUNCATED,
                        f"读取倒序帧 {k}（原帧 {i}）的合成数据失败："
                        f"期望 {frame_bytes} 字节，实际 {len(frame_rgba)}",
                        offset=i * frame_bytes,
                        chunk=f"frames_raw[{i}]",
                    )
                compressed = codec.encode_rgba_frame(
                    frame_rgba, w, h, compress_level
                )

            if k == 0:
                # 倒序后的第 0 帧仍是默认图像，用 IDAT
                codec.write_chunk(out_write, codec.IDAT, compressed)
            else:
                fd_data = struct.pack(">I", seq) + compressed
                codec.write_chunk(out_write, codec.FDAT, fd_data)
                seq += 1

        codec.write_chunk(out_write, codec.IEND, b"")
    finally:
        if store_f is not None:
            store_f.close()
        if raw_f is not None:
            raw_f.close()


def convert_to_file(source_path: str, output_path: str,
                    work_dir: Optional[str] = None) -> AnimationMeta:
    """CLI / 测试用：转换并把倒序 APNG 写到 ``output_path``。

    全程使用压缩帧暂存（``frames.zlib``，样片约 2.8 MiB），
    因此在 32 MiB 单文件写入限额下也可运行。
    """
    own_dir = work_dir is None
    if own_dir:
        work_dir = tempfile.mkdtemp(prefix="apng-reverse-")
    store_path = os.path.join(work_dir, "frames.zlib")
    try:
        meta = build_reversed_animation(source_path, store_path)
        with open(output_path, "wb") as out:
            write_reversed_apng(meta, out.write)
        return meta
    finally:
        if own_dir:
            shutil.rmtree(work_dir, ignore_errors=True)
