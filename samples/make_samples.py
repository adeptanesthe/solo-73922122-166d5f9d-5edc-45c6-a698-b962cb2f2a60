#!/usr/bin/env python3
"""生成倒放 API 的交付样片与坏片（仅依赖标准库 + 本包 codec）。

产出（默认写入本脚本所在目录）：
- ``sample_512x512_240.apng``
    512x512、240 帧合法 APNG。剧情是“展柜展品动画”：
    * 第 0 帧为完整不透明背景（展柜/展台/铭牌/星空），即首图=首帧；
    * 1..239 中大部分是 72x72 局部矩形的移动展品精灵，RGBA 半透明
      像素 + blend=OVER + dispose=PREVIOUS（恢复合成前画面，不留残影）；
    * 5 个全宽半透明信息条（blend=OVER、dispose=NONE）表现“半透明叠加”；
    * 4 个标注弹窗（dispose=PREVIOUS）表现“恢复前一画面的帧”；
    * 1 个 dispose=BACKGROUND 的闪光帧覆盖清背景路径；
    * 每帧 delay_num/den 按确定性序列变化，弹窗/信息条另有停留时间，
      便于校验倒放后停留时间逐帧原样反转。
- ``sample_512x512_240_truncated.apng``
    在合法片最后一个 fdAT（末帧）数据中段截断，模拟“末帧截断”。
- ``bad/bad_signature.apng``  签名被破坏；
- ``bad/bad_crc.apng``        翻转 IDAT 数据字节但不重算 CRC；
- ``bad/bad_rect.apng``       篡改某 fcTL 宽度越界并重算该块 CRC。

重新生成：``python3 samples/make_samples.py``
"""

from __future__ import annotations

import math
import os
import struct
import sys
from pathlib import Path

SAMPLES_DIR = Path(__file__).resolve().parent
REPO_ROOT = SAMPLES_DIR.parent
sys.path.insert(0, str(REPO_ROOT))

from apng_reverse import codec  # noqa: E402

W = H = 512
N_FRAMES = 240

# 特殊帧时间轴（帧序号 -> 事件）
OVERLAY_BANDS = {
    # i: (y, height, (r,g,b,a))
    24: (40, 70, (120, 220, 255, 64)),
    72: (150, 70, (160, 255, 210, 56)),
    120: (260, 70, (255, 180, 220, 60)),
    168: (370, 70, (255, 220, 140, 58)),
    216: (440, 64, (180, 170, 255, 62)),
}
POPUP_FRAMES = {48, 96, 144, 192}
FLASH_FRAME = 228
SPRITE = 72
POPUP_RECT = (126, 196, 260, 116)   # x, y, w, h
FLASH_RECT = (340, 380, 130, 100)


# ---------------------------------------------------------------- 绘制工具

def new_image(w: int, h: int, fill=(0, 0, 0, 0)) -> bytearray:
    img = bytearray(w * h * 4)
    r, g, b, a = fill
    for i in range(w * h):
        img[i * 4:i * 4 + 4] = bytes((r, g, b, a))
    return img


def rect_fill(img: bytearray, w: int, h: int, x: int, y: int, rw: int, rh: int,
              color: tuple[int, int, int, int], over: bool = False) -> None:
    r, g, b, a = color
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(w, x + rw), min(h, y + rh)
    if x0 >= x1 or y0 >= y1:
        return
    for yy in range(y0, y1):
        base = yy * w * 4
        for xx in range(x0, x1):
            i = base + xx * 4
            if not over or a == 255:
                img[i] = r
                img[i + 1] = g
                img[i + 2] = b
                img[i + 3] = a
            elif a == 0:
                continue
            else:
                nr, ng, nb, na = codec.alpha_over_pixel(
                    r, g, b, a, img[i], img[i + 1], img[i + 2], img[i + 3]
                )
                img[i], img[i + 1], img[i + 2], img[i + 3] = nr, ng, nb, na


def disc(img: bytearray, w: int, h: int, cx: float, cy: float, radius: float,
         color: tuple[int, int, int], alpha_fn) -> None:
    """逐像素画圆盘，alpha_fn(dist/radius)->0..255，OVER 混合。"""
    r0, g0, b0 = color
    x0 = max(0, int(cx - radius - 1))
    x1 = min(w, int(cx + radius + 2))
    y0 = max(0, int(cy - radius - 1))
    y1 = min(h, int(cy + radius + 2))
    for yy in range(y0, y1):
        for xx in range(x0, x1):
            d = math.hypot(xx + 0.5 - cx, yy + 0.5 - cy)
            if d > radius:
                continue
            a = max(0, min(255, int(alpha_fn(d / radius))))
            if a == 0:
                continue
            i = (yy * w + xx) * 4
            nr, ng, nb, na = codec.alpha_over_pixel(
                r0, g0, b0, a, img[i], img[i + 1], img[i + 2], img[i + 3]
            )
            img[i], img[i + 1], img[i + 2], img[i + 3] = nr, ng, nb, na


# ---------------------------------------------------------------- 各帧图像

def build_background() -> bytearray:
    """第 0 帧：完整 512x512 不透明展柜场景。"""
    img = new_image(W, H)
    # 夜空/展厅竖向渐变
    top = (10, 14, 34)
    bottom = (42, 58, 104)
    for y in range(H):
        t = y / (H - 1)
        r = int(top[0] + (bottom[0] - top[0]) * t)
        g = int(top[1] + (bottom[1] - top[1]) * t)
        b = int(top[2] + (bottom[2] - top[2]) * t)
        base = y * W * 4
        row = bytes((r, g, b, 255)) * W
        img[base:base + W * 4] = row
    # 确定性“星点”
    for k in range(70):
        sx = (k * 97 + 13) % W
        sy = (k * 53 + 7) % 240
        brightness = 180 + (k * 29) % 75
        rect_fill(img, W, H, sx, sy, 2 if k % 3 else 3, 2,
                  (brightness, brightness + 10, 255, 220), over=True)
    # 顶部铭牌
    rect_fill(img, W, H, 150, 30, 212, 58, (24, 33, 64, 255))
    rect_fill(img, W, H, 150, 30, 212, 4, (214, 178, 96, 255))
    rect_fill(img, W, H, 150, 84, 212, 4, (214, 178, 96, 255))
    rect_fill(img, W, H, 168, 46, 120, 10, (232, 214, 160, 255))
    rect_fill(img, W, H, 168, 64, 176, 7, (150, 170, 210, 255))
    # 展柜外框与玻璃内腔
    rect_fill(img, W, H, 56, 118, 400, 330, (112, 82, 46, 255))   # 外框
    rect_fill(img, W, H, 66, 128, 380, 310, (16, 24, 48, 255))    # 玻璃内
    # 玻璃反光斜条
    rect_fill(img, W, H, 96, 132, 26, 300, (180, 210, 255, 26), over=True)
    rect_fill(img, W, H, 132, 132, 10, 300, (180, 210, 255, 18), over=True)
    # 层板
    rect_fill(img, W, H, 66, 300, 380, 12, (138, 100, 58, 255))
    rect_fill(img, W, H, 66, 420, 380, 12, (120, 86, 50, 255))
    # 展台底座
    rect_fill(img, W, H, 222, 356, 68, 44, (88, 98, 122, 255))
    rect_fill(img, W, H, 214, 350, 84, 10, (120, 132, 158, 255))
    # 底座上的静态展品（小鼎/宝石状色块）
    rect_fill(img, W, H, 238, 322, 36, 28, (196, 142, 64, 255))
    rect_fill(img, W, H, 232, 314, 48, 10, (228, 182, 96, 255))
    disc(img, W, H, 256, 306, 16, (120, 220, 255),
         lambda t: 255 if t < 0.7 else int(255 * (1 - (t - 0.7) / 0.3)))
    # 底部地面
    rect_fill(img, W, H, 0, 448, W, 64, (20, 22, 34, 255))
    rect_fill(img, W, H, 0, 448, W, 3, (70, 78, 104, 255))
    return img


def build_sprite(i: int) -> tuple[bytearray, int, int]:
    """移动展品精灵：72x72 带 Alpha 的发光球体，返回 (图像, x, y)。"""
    cx = 256 + 168 * math.sin(i * 0.105)
    cy = 250 + 150 * math.cos(i * 0.073)
    x = int(round(cx)) - SPRITE // 2
    y = int(round(cy)) - SPRITE // 2
    x = max(0, min(W - SPRITE, x))
    y = max(0, min(H - SPRITE, y))
    img = new_image(SPRITE, SPRITE)
    # 外层光晕
    disc(img, SPRITE, SPRITE, 36, 36, 35, (255, 190, 90),
         lambda t: int(150 * max(0.0, 1 - t) ** 1.7))
    # 主体宝珠（垂直明暗）
    disc(img, SPRITE, SPRITE, 36, 37, 21, (255, 206, 120),
         lambda t: 255 if t < 0.82 else int(255 * (1 - t) / 0.18))
    disc(img, SPRITE, SPRITE, 34, 34, 15, (255, 232, 170),
         lambda t: 235 if t < 0.8 else int(235 * (1 - t) / 0.2))
    # 高光
    disc(img, SPRITE, SPRITE, 28, 27, 6, (255, 250, 235), lambda t: 230)
    return img, x, y


def build_band(y: int, h: int, color: tuple[int, int, int, int]) -> bytearray:
    """全宽半透明信息条（512 x h），内含几条文字示意条。"""
    img = new_image(W, h)
    rect_fill(img, W, h, 0, 0, W, h, color, over=True)
    r, g, b, _ = color
    light = (min(255, r + 60), min(255, g + 60), min(255, b + 60), 235)
    rect_fill(img, W, h, 24, 14, 180, 10, light, over=True)
    rect_fill(img, W, h, 24, 32, 300, 7, (235, 240, 255, 200), over=True)
    rect_fill(img, W, h, 24, 46, 240, 7, (235, 240, 255, 160), over=True)
    # 右侧序号圆点
    disc(img, W, h, W - 44, h // 2, 12, (255, 255, 255), lambda t: 220)
    return img


def build_popup() -> bytearray:
    """标注弹窗 260x116：半透明面板 + 边框 + 文字行。"""
    pw, ph = POPUP_RECT[2], POPUP_RECT[3]
    img = new_image(pw, ph)
    rect_fill(img, pw, ph, 0, 0, pw, ph, (14, 22, 46, 214), over=True)
    border = (240, 200, 110, 255)
    rect_fill(img, pw, ph, 0, 0, pw, 3, border)
    rect_fill(img, pw, ph, 0, ph - 3, pw, 3, border)
    rect_fill(img, pw, ph, 0, 0, 3, ph, border)
    rect_fill(img, pw, ph, pw - 3, 0, 3, ph, border)
    rect_fill(img, pw, ph, 12, 12, pw - 24, 26, (240, 200, 110, 235), over=True)
    rect_fill(img, pw, ph, 24, 20, 120, 10, (40, 32, 10, 255))
    lines = [(210, 52), (180, 70), (224, 88), (150, 104)]
    for width, yy in lines:
        rect_fill(img, pw, ph, 14, yy, width, 8, (222, 232, 255, 225), over=True)
    return img


def build_flash() -> bytearray:
    """dispose=BACKGROUND 的闪光卡片 130x100（不透明）。"""
    fw, fh = FLASH_RECT[2], FLASH_RECT[3]
    img = new_image(fw, fh)
    rect_fill(img, fw, fh, 0, 0, fw, fh, (255, 244, 214, 255))
    rect_fill(img, fw, fh, 0, 0, fw, 6, (255, 120, 90, 255))
    rect_fill(img, fw, fh, 0, fh - 6, fw, 6, (255, 120, 90, 255))
    rect_fill(img, fw, fh, 0, 0, 6, fh, (255, 120, 90, 255))
    rect_fill(img, fw, fh, fw - 6, 0, 6, fh, (255, 120, 90, 255))
    # 星形/箭头示意
    disc(img, fw, fh, fw // 2, fh // 2 - 6, 22, (255, 170, 60),
         lambda t: 255 if t < 0.7 else int(255 * (1 - t) / 0.3))
    rect_fill(img, fw, fh, 30, 78, 70, 8, (180, 70, 50, 255))
    return img


def delay_for(i: int) -> tuple[int, int]:
    if i == 0:
        return (12, 100)
    if i in POPUP_FRAMES:
        return (45, 100)
    if i in OVERLAY_BANDS:
        return (14, 100)
    if i == FLASH_FRAME:
        return (30, 100)
    return (7 + (i * 11) % 13, 100)


# ---------------------------------------------------------------- APNG 写出

def build_valid_apng() -> bytes:
    out = bytearray()
    out += codec.PNG_SIGNATURE
    out += codec.chunk_packet(codec.IHDR, struct.pack(">IIBBBBB",
                                                      W, H, 8, 6, 0, 0, 0))
    out += codec.chunk_packet(codec.ACTL, struct.pack(">II", N_FRAMES, 0))

    seq = 0
    # 帧 0：首图（默认图像）= 完整背景
    bg = build_background()
    out += codec.chunk_packet(
        codec.FCTL,
        codec.pack_fctl(seq, W, H, 0, 0, *delay_for(0), dispose_op=0, blend_op=0),
    )
    seq += 1
    out += codec.chunk_packet(codec.IDAT, codec.encode_rgba_frame(bg, W, H))

    for i in range(1, N_FRAMES):
        dn, dd = delay_for(i)
        if i in POPUP_FRAMES:
            img = build_popup()
            x, y, fw, fh = POPUP_RECT
            dispose, blend = 2, 1
        elif i in OVERLAY_BANDS:
            y0, hh, color = OVERLAY_BANDS[i]
            img = build_band(y0, hh, color)
            x, y, fw, fh = 0, y0, W, hh
            dispose, blend = 0, 1
        elif i == FLASH_FRAME:
            img = build_flash()
            x, y, fw, fh = FLASH_RECT
            dispose, blend = 1, 0
        else:
            img, x, y = build_sprite(i)
            fw = fh = SPRITE
            dispose, blend = 2, 1

        out += codec.chunk_packet(
            codec.FCTL,
            codec.pack_fctl(seq, fw, fh, x, y, dn, dd,
                            dispose_op=dispose, blend_op=blend),
        )
        seq += 1
        compressed = codec.encode_rgba_frame(img, fw, fh)
        out += codec.chunk_packet(
            codec.FDAT, struct.pack(">I", seq) + compressed
        )
        seq += 1

    out += codec.chunk_packet(codec.IEND, b"")
    return bytes(out)


# ---------------------------------------------------------------- 坏片派生

def iter_chunks(data: bytes):
    """遍历分块，yield (start, length, ctype, data_start, crc_offset)。"""
    pos = len(codec.PNG_SIGNATURE)
    ordinal = 0
    while pos + 8 <= len(data):
        start = pos
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        ctype = data[pos + 4:pos + 8]
        data_start = pos + 8
        crc_offset = data_start + length
        yield start, length, ctype, data_start, crc_offset
        pos = crc_offset + 4
        ordinal += 1
        if ctype == codec.IEND:
            break


def write_bad_variants(valid: bytes, bad_dir: Path) -> None:
    bad_dir.mkdir(parents=True, exist_ok=True)

    # 1) 错误签名：替换前 8 字节，长度不变
    bad_sig = b"BADPNG!!" + valid[8:]
    (bad_dir / "bad_signature.apng").write_bytes(bad_sig)

    chunks = list(iter_chunks(valid))
    # 2) CRC 不符：翻转第一个 IDAT 数据区的一个字节，不重算 CRC
    idat = next(c for c in chunks if c[2] == codec.IDAT)
    start, length, ctype, data_start, crc_off = idat
    pos = data_start + 16
    bad_crc = bytearray(valid)
    bad_crc[pos] ^= 0xFF
    (bad_dir / "bad_crc.apng").write_bytes(bytes(bad_crc))
    print(f"  bad_crc: 翻转 IDAT 数据偏移 {pos}（CRC 字段偏移 {crc_off}）")

    # 3) 矩形越界：把第 6 个 fcTL（帧 5 的控制块）的 width 改成 1024，重算 CRC
    fctls = [c for c in chunks if c[2] == codec.FCTL]
    target = fctls[5]
    start, length, ctype, data_start, crc_off = target
    fctl_data = bytearray(valid[data_start:data_start + length])
    # fcTL: seq(4) width(4) ... width 位于数据偏移 4
    struct.pack_into(">I", fctl_data, 4, 1024)
    new_packet = codec.chunk_packet(codec.FCTL, bytes(fctl_data))
    bad_rect = valid[:start] + new_packet + valid[crc_off + 4:]
    (bad_dir / "bad_rect.apng").write_bytes(bad_rect)
    print(f"  bad_rect: 篡改 fcTL 起始偏移 {start} 的 width=1024 并重算 CRC")

    # 4) 末帧截断：在最后一个 fdAT 数据中段切断（去掉后半数据/CRC/IEND）
    last_fdats = [c for c in chunks if c[2] == codec.FDAT]
    last = last_fdats[-1]
    start, length, ctype, data_start, crc_off = last
    cut = data_start + max(16, length // 2)
    truncated = valid[:cut]
    main_path = SAMPLES_DIR / "sample_512x512_240_truncated.apng"
    main_path.write_bytes(truncated)
    print(f"  truncated: 末 fdAT 起始 {start}，声明数据长度 {length}，"
          f"在偏移 {cut} 处截断（保留 {len(truncated)} / {len(valid)} 字节）")


def main() -> int:
    print("生成合法样片 sample_512x512_240.apng ...")
    valid = build_valid_apng()
    out_main = SAMPLES_DIR / "sample_512x512_240.apng"
    out_main.write_bytes(valid)
    print(f"  写入 {out_main} ({len(valid)/1024:.1f} KiB, {N_FRAMES} 帧)")
    print("生成坏片变体 ...")
    write_bad_variants(valid, SAMPLES_DIR / "bad")
    print("完成。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
