"""命令行：``python -m apng_reverse.cli INPUT.apng OUTPUT.apng``。"""

from __future__ import annotations

import argparse
import sys
import time

from .errors import APNGError
from .reverse import convert_to_file


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="把 APNG 逐帧完整画面倒序输出（保留每帧停留时间）"
    )
    parser.add_argument("input", help="输入 APNG（边长≤512，非隔行 RGBA8）")
    parser.add_argument("output", help="输出倒序 APNG 路径")
    args = parser.parse_args(argv)

    started = time.perf_counter()
    try:
        meta = convert_to_file(args.input, args.output)
    except APNGError as exc:
        print(f"拒绝生成：{exc}", file=sys.stderr)
        print(
            "错误详情："
            f"code={exc.code} offset={exc.offset} chunk={exc.chunk} "
            f"detail={exc.detail}",
            file=sys.stderr,
        )
        return 2
    elapsed = time.perf_counter() - started
    print(
        f"OK: {meta.width}x{meta.height} {meta.frame_count} 帧 "
        f"-> {args.output}（耗时 {elapsed:.2f}s，plays={meta.num_plays}）"
    )
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
