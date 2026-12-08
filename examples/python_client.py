#!/usr/bin/env python3
"""APNG 倒放 API 的纯标准库 Python 客户端示例。

用法：
    python3 examples/python_client.py [输入.apng] [输出.apng] [BASE_URL]

默认：
    输入  samples/sample_512x512_240.apng
    输出  /tmp/reversed_by_client.apng
    BASE  http://127.0.0.1:8080

只使用 urllib，无需安装 requests。
"""

from __future__ import annotations

import json
import sys
import urllib.error
import urllib.request
import uuid
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
DEFAULT_INPUT = REPO / "samples" / "sample_512x512_240.apng"


def post_raw(base: str, payload: bytes, content_type: str = "image/apng") -> bytes:
    req = urllib.request.Request(
        base.rstrip("/") + "/api/v1/reverse",
        data=payload,
        method="POST",
        headers={"Content-Type": content_type},
    )
    try:
        with urllib.request.urlopen(req, timeout=300) as resp:
            return resp.read()
    except urllib.error.HTTPError as exc:
        body = exc.read().decode("utf-8", "replace")
        try:
            detail = json.loads(body)["error"]
        except (json.JSONDecodeError, KeyError):
            detail = {"message": body}
        raise SystemExit(
            f"API 拒绝请求 HTTP {exc.code}: "
            f"code={detail.get('code')} offset={detail.get('offset')} "
            f"chunk={detail.get('chunk')}\n{detail.get('message')}"
        ) from exc


def post_multipart(base: str, path: Path) -> bytes:
    boundary = "----apngclient" + uuid.uuid4().hex
    payload = path.read_bytes()
    header = (
        f"--{boundary}\r\n"
        f'Content-Disposition: form-data; name="file"; filename="{path.name}"\r\n'
        "Content-Type: image/apng\r\n\r\n"
    ).encode("utf-8")
    footer = f"\r\n--{boundary}--\r\n".encode("utf-8")
    body = header + payload + footer
    return post_raw(
        base, body,
        content_type=f"multipart/form-data; boundary={boundary}",
    )


def main() -> int:
    input_path = Path(sys.argv[1]) if len(sys.argv) > 1 else DEFAULT_INPUT
    output_path = Path(sys.argv[2]) if len(sys.argv) > 2 else Path(
        "/tmp/reversed_by_client.apng")
    base = sys.argv[3] if len(sys.argv) > 3 else "http://127.0.0.1:8080"

    print(f"POST {base}/api/v1/reverse  raw body <- {input_path}")
    result = post_raw(base, input_path.read_bytes())
    output_path.write_bytes(result)
    print(f"已保存倒放 APNG：{output_path}（{len(result)/1024:.1f} KiB）")

    print("再演示 multipart 上传…")
    result2 = post_multipart(base, input_path)
    mp_out = output_path.with_name(output_path.stem + "_multipart.apng")
    mp_out.write_bytes(result2)
    print(f"multipart 结果：{mp_out}（{len(result2)/1024:.1f} KiB）")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
