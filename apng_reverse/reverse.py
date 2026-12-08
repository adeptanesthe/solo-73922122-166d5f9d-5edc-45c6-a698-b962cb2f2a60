"""APNG 倒放核心流水线。

为什么不能直接把帧块倒序拼接：
APNG 的每一帧通常只是一个局部矩形，配合 ``blend_op``（替换/Alpha 叠加）
与 ``dispose_op``（保留/清背景/恢复前一画面）共同决定观众看到的完整画面。
直接倒排块会让合成状态与 disposal 顺序错乱，产生残影。

本模块的做法（内存有界）：
1. 顺序解析整个文件：校验签名、每个分块 CRC、IHDR 输入契约、fcTL 矩形边界、
   末帧是否截断；任何错误都抛出带偏移的 :class:`APNGError`，拒绝生成。
2. 按 APNG 规范正向模拟合成，得到每一帧“观众实际看到的完整画布” F_i；
   每帧 512x512x4 ≈ 1 MiB，不常驻内存，而是顺序写入临时 ``frames.raw``
   （N 帧共 N*W*H*4 字节磁盘），同时记录每帧原始 delay_num/den。
3. 按 i = N-1 .. 0 从 ``frames.raw`` 读回完整帧，重新编码为“每帧都是
   全画布、SOURCE、dispose=NONE”的新 APNG，delay 原样照搬，流式写出。

服务进程峰值 RSS 因此只包含解释器、约 1 MiB 画布与单行/单块缓冲。
"""

from __future__ import annotations

import os
import shutil
import struct
import tempfile
from dataclasses import dataclass, field
from typing import BinaryIO, Callable, Optional

from . import codec
from .errors import (
    APNGError,
    BAD_SIGNATURE,
    CRC_MISMATCH,
    FRAME_COUNT_MISMATCH,
    INVALID_STRUCTURE,
    RECT_OUT_OF_BOUNDS,
    TRUNCATED,
    UNSUPPORTED_FORMAT,
)


@dataclass
class AnimationMeta:
    width: int
    height: int
    frame_count: int
    num_plays: int
    delays: list[tuple[int, int]] = field(default_factory=list)
    frames_raw: Optional[str] = None
    source_path: Optional[str] = None

    @property
    def frame_bytes(self) -> int:
        return self.width * self.height * codec.CHANNELS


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


def build_reversed_spill(
    source_path: str,
    frames_raw_path: str,
    max_frames: int = 4096,
) -> AnimationMeta:
    """解析并正向合成 ``source_path``，把完整帧顺序写入 ``frames_raw_path``。

    成功返回 :class:`AnimationMeta`（含每帧 delay）。任何损坏/越界/截断
    都抛 :class:`APNGError`，且不会产出可用结果。输出帧文件由本函数
    负责在成功或异常时关闭。
    """
    with open(frames_raw_path, "wb", buffering=1 << 20) as frames_out:
        meta = _build_reversed_spill(
            source_path, frames_out, frames_raw_path, max_frames
        )
        frames_out.flush()
    return meta


def _build_reversed_spill(
    source_path: str,
    frames_out: BinaryIO,
    frames_raw_path: str,
    max_frames: int,
) -> AnimationMeta:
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
            """完成当前帧：收尾解码 -> 写出完整画布 -> 记录 delay -> 应用 disposal。"""
            nonlocal decoder, prev_snapshot, fc, frame_index
            if fc is None:
                return
            label = f"fcTL(帧 {frame_index})"
            if decoder is not None:
                decoder.finish(error_offset=fc_offset)
            if len(delays) <= frame_index:
                delays.append((fc["delay_num"], fc["delay_den"]))
            # 写出该帧“观众看到的完整画面”
            frames_out.write(canvas)
            # 应用本帧 disposal（影响下一帧的合成起点；F_i 已落盘）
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

        frames_out.flush()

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
    """把 ``meta.frames_raw`` 中的完整帧按倒序编码为新 APNG 并写出。

    输出每帧均为全画布矩形、blend=SOURCE、dispose=NONE，delay 照搬原片
    对应帧的 ``delay_num/delay_den``（含 den=0 的原始值，由播放器按
    APNG 规则解释为 100）。
    """
    n = meta.frame_count
    w, h = meta.width, meta.height
    frame_bytes = meta.frame_bytes
    if not meta.frames_raw or not os.path.exists(meta.frames_raw):
        raise APNGError(INVALID_STRUCTURE, "合成帧临时数据不存在，无法编码倒放结果")

    # PNG 签名不是分块，直接写出
    out_write(codec.PNG_SIGNATURE)
    codec.write_chunk(
        out_write, codec.IHDR,
        struct.pack(">IIBBBBB", w, h, codec.BIT_DEPTH,
                    codec.COLOR_TYPE_RGBA, 0, 0, codec.INTERLACE_NONE),
    )
    codec.write_chunk(out_write, codec.ACTL, struct.pack(">II", n, meta.num_plays))

    seq = 0
    with open(meta.frames_raw, "rb") as raw:
        for k in range(n):
            i = n - 1 - k  # 原片帧序号：倒序
            raw.seek(i * frame_bytes)
            frame_rgba = raw.read(frame_bytes)
            if len(frame_rgba) != frame_bytes:
                raise APNGError(
                    TRUNCATED,
                    f"读取倒序帧 {k}（原帧 {i}）的合成数据失败："
                    f"期望 {frame_bytes} 字节，实际 {len(frame_rgba)}",
                    offset=i * frame_bytes,
                    chunk=f"frames_raw[{i}]",
                )
            dn, dd = meta.delays[i]
            fctl_data = codec.pack_fctl(
                seq, w, h, 0, 0, dn, dd,
                dispose_op=0, blend_op=0,
            )
            codec.write_chunk(out_write, codec.FCTL, fctl_data)
            seq += 1

            compressed = codec.encode_rgba_frame(frame_rgba, w, h, compress_level)
            if k == 0:
                # 倒序后的第 0 帧仍是默认图像，用 IDAT
                codec.write_chunk(out_write, codec.IDAT, compressed)
            else:
                fd_data = struct.pack(">I", seq) + compressed
                codec.write_chunk(out_write, codec.FDAT, fd_data)
                seq += 1

    codec.write_chunk(out_write, codec.IEND, b"")


def convert_to_file(source_path: str, output_path: str,
                    work_dir: Optional[str] = None) -> AnimationMeta:
    """CLI / 测试用：转换并把倒序 APNG 写到 ``output_path``。"""
    own_dir = work_dir is None
    if own_dir:
        work_dir = tempfile.mkdtemp(prefix="apng-reverse-")
    frames_raw = os.path.join(work_dir, "frames.raw")
    try:
        meta = build_reversed_spill(source_path, frames_raw)
        with open(output_path, "wb") as out:
            write_reversed_apng(meta, out.write)
        return meta
    finally:
        if own_dir:
            shutil.rmtree(work_dir, ignore_errors=True)
