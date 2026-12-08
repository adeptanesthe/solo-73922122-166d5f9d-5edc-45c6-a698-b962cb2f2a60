"""APNG 倒放 HTTP API（仅使用 Python 标准库）。

路由：
- ``GET  /healthz``            健康检查
- ``GET  /``                   极简浏览器上传页 / API 说明
- ``POST /api/v1/reverse``     上传 APNG，返回倒序 APNG 下载流
  （兼容别名 ``POST /reverse``）

请求体支持两种形式：
1. 原始 APNG 字节（``Content-Type: image/apng`` 或任意，推荐
   ``curl --data-binary @x.apng``）；
2. ``multipart/form-data``，文件字段名 ``file``（``curl -F file=@x.apng``）。

错误统一返回 4xx/5xx JSON：
``{"ok": false, "error": {"code": ..., "message": ..., "offset": ...,
"chunk": ..., "detail": ...}}``。
"""

from __future__ import annotations

import errno
import json
import os
import resource
import shutil
import sys
import tempfile
import threading
import traceback
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Optional
from urllib.parse import urlparse

from . import __version__
from .errors import (
    APNGError,
    BAD_REQUEST,
    INTERNAL,
    REQUEST_TOO_LARGE,
    STORAGE_LIMIT,
    TRUNCATED,
)
from .reverse import (
    FILE_WRITE_LIMIT_BYTES,
    build_reversed_animation,
    write_reversed_apng,
)

MAX_REQUEST_BYTES = 256 * 1024 * 1024  # 256 MiB 上传上限
READ_BLOCK = 64 * 1024


def fsize_limit_bytes() -> Optional[int]:
    """返回本进程 RLIMIT_FSIZE 的软上限（字节）；无限制时返回 None。

    Docker Compose 的 ``ulimits.fsize`` 或 shell 的 ``ulimit -f`` 都会
    落到这个进程级限制上，/healthz 据此向调用方明示当前暂存写入限额。
    """
    try:
        soft, _hard = resource.getrlimit(resource.RLIMIT_FSIZE)
    except (AttributeError, ValueError):
        return None
    infinity = getattr(resource, "RLIM_INFINITY", -1)
    if soft == infinity or soft >= (1 << 63):
        return None
    return int(soft)


def _write_spool(fh, data: bytes, where: str) -> None:
    """写暂存文件；把 RLIMIT_FSIZE 触发的 EFBIG 转成结构化 APNGError。"""
    try:
        fh.write(data)
    except OSError as exc:
        if exc.errno == errno.EFBIG:
            raise APNGError(
                STORAGE_LIMIT,
                f"{where} 写入触及 Linux 单文件写入上限 RLIMIT_FSIZE "
                f"（当前 {fsize_limit_bytes()} 字节；交付环境为 "
                f"{FILE_WRITE_LIMIT_BYTES // (1024 * 1024)} MiB），"
                "请在更大暂存配额下重试或缩小输入",
                extra={"errno": exc.errno,
                       "fsize_limit_bytes": fsize_limit_bytes()},
            ) from exc
        raise

# 同一时刻只执行一个正向合成，压低峰值 RSS / 临时盘占用；
# 倒序编码阶段缓冲很小，不占用该锁。
_build_semaphore = threading.BoundedSemaphore(1)

_INDEX_HTML = """<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>APNG 倒放 API</title>
<style>
body{font-family:system-ui,-apple-system,"Segoe UI",sans-serif;margin:0;background:#0f1420;color:#e8edf7}
main{max-width:760px;margin:48px auto;padding:0 20px}
h1{font-size:26px;margin:0 0 8px}p{color:#9fb0cc;line-height:1.7}
.card{background:#1a2233;border:1px solid #2b3a55;border-radius:12px;padding:22px;margin:20px 0}
input[type=file]{width:100%;padding:10px;background:#111827;color:#e8edf7;border:1px dashed #3b4c6e;border-radius:8px}
button{margin-top:14px;background:#3b82f6;color:#fff;border:0;border-radius:8px;padding:10px 22px;font-size:15px;cursor:pointer}
button:disabled{opacity:.5;cursor:wait}
pre{background:#0b1020;border:1px solid #243049;border-radius:8px;padding:12px;overflow:auto;font-size:13px}
.ok{color:#5eead4}.err{color:#fca5a5;white-space:pre-wrap}
code{color:#93c5fd}
</style></head><body><main>
<h1>APNG 倒放 API</h1>
<p>输入限边长 ≤ 512 px 的非隔行 RGBA8 APNG（首图即首帧）。服务会正向合成
每一帧的完整画面，再按原帧倒序输出，每帧保留原停留时间。</p>
<div class="card">
  <input id="f" type="file" accept=".apng,.png,image/apng,image/png">
  <button id="go">上传并倒放</button>
  <div id="msg" style="margin-top:14px"></div>
</div>
<div class="card">
<strong>curl 示例（原始字节）</strong>
<pre>curl -X POST http://$HOST:8080/api/v1/reverse \\
  -H 'Content-Type: image/apng' \\
  --data-binary @sample_512x512_240.apng \\
  -o reversed.apng -D -</pre>
<strong>curl 示例（multipart）</strong>
<pre>curl -X POST http://$HOST:8080/api/v1/reverse \\
  -F 'file=@sample_512x512_240.apng' -o reversed.apng</pre>
</div>
</main>
<script>
const btn=document.getElementById('go'), f=document.getElementById('f'), msg=document.getElementById('msg');
btn.onclick=async()=>{
  if(!f.files.length){msg.className='err';msg.textContent='请先选择 APNG 文件';return;}
  btn.disabled=true;msg.className='';msg.textContent='处理中…';
  try{
    const fd=new FormData();fd.append('file',f.files[0]);
    const r=await fetch('/api/v1/reverse',{method:'POST',body:fd});
    if(!r.ok){let t=await r.text();try{t=JSON.stringify(JSON.parse(t),null,2);}catch(e){}
      msg.className='err';msg.textContent='HTTP '+r.status+'\\n'+t;return;}
    const blob=await r.blob();
    const a=document.createElement('a');
    a.href=URL.createObjectURL(blob);a.download='reversed.apng';
    document.body.appendChild(a);a.click();a.remove();
    msg.className='ok';msg.textContent='完成：已下载 reversed.apng（'+(blob.size/1048576).toFixed(2)+' MiB）';
  }catch(e){msg.className='err';msg.textContent='请求失败：'+e;}
  finally{btn.disabled=false;}
};
</script></body></html>
"""


class ChunkedWriter:
    """把任意 ``write(bytes)`` 适配为 HTTP/1.1 chunked 传输编码。"""

    def __init__(self, wfile) -> None:
        self._w = wfile

    def write(self, data: bytes) -> int:
        if not data:
            return 0
        self._w.write(f"{len(data):X}\r\n".encode("ascii"))
        self._w.write(data)
        self._w.write(b"\r\n")
        return len(data)

    def close(self) -> None:
        self._w.write(b"0\r\n\r\n")
        self._w.flush()


def _extract_multipart_file(body_path: str, out_path: str,
                            boundary: str) -> None:
    """从 multipart/form-data 请求体中流式抽取第一个文件部件。

    请求体已先落盘（避免整包进内存）；这里用 ``readline`` + 滚动缓冲
    扫描边界，只把部件载荷写到 ``out_path``。
    """
    delim_start = b"--" + boundary.encode("ascii", errors="replace")
    term = b"\r\n--" + boundary.encode("ascii", errors="replace")
    with open(body_path, "rb") as src, open(out_path, "wb") as dst:
        first_line = src.readline()
        if not first_line.startswith(delim_start):
            raise APNGError(
                BAD_REQUEST,
                "multipart 表单缺少有效的 boundary 起始标记",
                detail=f"boundary={boundary!r}",
            )
        # 读取部件头直到空行
        saw_disposition = False
        while True:
            line = src.readline()
            if line in (b"\r\n", b"\n", b""):
                break
            low = line.lower()
            if b"content-disposition" in low and b"filename=" in low:
                saw_disposition = True
        if not saw_disposition:
            # 仍允许只有一个普通字段的情况？APNG 接口要求文件部件
            raise APNGError(
                BAD_REQUEST,
                "multipart 中未找到带 filename 的文件字段（请使用字段名 file）",
            )
        # 流式拷贝载荷并扫描结束边界
        carry = b""
        found = False
        keep = len(term) - 1
        while True:
            chunk = src.read(READ_BLOCK)
            if not chunk:
                break
            data = carry + chunk
            idx = data.find(term)
            if idx >= 0:
                _write_spool(dst, data[:idx], "multipart 文件部件")
                found = True
                break
            if len(data) > keep:
                _write_spool(dst, data[:-keep], "multipart 文件部件")
                carry = data[-keep:]
            else:
                carry = data
        if not found:
            raise APNGError(
                BAD_REQUEST,
                "multipart 表单被截断：未找到结束 boundary",
            )


class ReverseHandler(BaseHTTPRequestHandler):
    server_version = f"ApngReverse/{__version__}"
    protocol_version = "HTTP/1.1"

    # 静默默认日志，改用带方法/路径/状态的简洁日志
    def log_message(self, fmt: str, *args) -> None:
        sys.stderr.write(
            f"[apng-reverse] {self.address_string()} - {fmt % args}\n"
        )

    # ---- 响应辅助 -----------------------------------------------------
    def _send_json(self, status: int, payload: dict) -> None:
        body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            self.close_connection = True

    def _send_error(self, status: int, err: APNGError) -> None:
        self.log_error(
            "reject %s %s -> %s offset=%s chunk=%s",
            self.command, self.path, err.code, err.offset, err.chunk,
        )
        self._send_json(status, {"ok": False, "error": err.to_dict()})

    def _send_html(self, html: str, status: int = 200) -> None:
        body = html.encode("utf-8")
        self.send_response(status)
        self.send_header("Content-Type", "text/html; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    # ---- 路由 ---------------------------------------------------------
    def do_GET(self) -> None:  # noqa: N802 (stdlib 命名)
        path = urlparse(self.path).path
        if path == "/healthz":
            self._send_json(200, {
                "ok": True,
                "status": "ok",
                "service": "apng-reverse",
                "version": __version__,
                "limits": {
                    "max_side_px": 512,
                    "format": "RGBA8 non-interlaced",
                    "max_request_bytes": MAX_REQUEST_BYTES,
                    "file_write_limit_bytes": fsize_limit_bytes(),
                    "temp_budget_bytes": FILE_WRITE_LIMIT_BYTES,
                },
            })
        elif path in ("/", "/index.html"):
            host = self.headers.get("Host", "127.0.0.1:8080")
            self._send_html(_INDEX_HTML.replace("$HOST", host.split(":")[0]))
        else:
            self._send_json(404, {"ok": False, "error": {
                "code": "NOT_FOUND", "message": f"未知路径 {path}；"
                "请 POST /api/v1/reverse",
                "offset": None, "chunk": None}})

    def do_POST(self) -> None:  # noqa: N802
        path = urlparse(self.path).path
        if path not in ("/api/v1/reverse", "/reverse"):
            self._send_json(404, {"ok": False, "error": {
                "code": "NOT_FOUND", "message": f"未知路径 {path}"}})
            return
        self._handle_reverse()

    # ---- 主流程 -------------------------------------------------------
    def _read_request_body(self, req_dir: str) -> str:
        clen = self.headers.get("Content-Length")
        te = self.headers.get("Transfer-Encoding", "")
        if clen is None:
            if "chunked" in te.lower():
                raise APNGError(
                    BAD_REQUEST,
                    "不支持请求体 chunked 传输编码，请使用 Content-Length "
                    "（curl --data-binary / -F 会自动设置）",
                )
            raise APNGError(BAD_REQUEST, "缺少 Content-Length 请求头")
        try:
            length = int(clen)
        except ValueError as exc:
            raise APNGError(BAD_REQUEST, f"非法 Content-Length: {clen!r}") from exc
        if length < 0:
            raise APNGError(BAD_REQUEST, "非法 Content-Length")
        if length > MAX_REQUEST_BYTES:
            raise APNGError(
                REQUEST_TOO_LARGE,
                f"请求体 {length} 字节超过上限 {MAX_REQUEST_BYTES} 字节",
                extra={"limit_bytes": MAX_REQUEST_BYTES},
            )
        body_path = os.path.join(req_dir, "request.bin")
        remaining = length
        with open(body_path, "wb") as out:
            while remaining > 0:
                chunk = self.rfile.read(min(READ_BLOCK, remaining))
                if not chunk:
                    raise APNGError(
                        TRUNCATED,
                        f"请求体读取中断：声明 {length} 字节，还差 {remaining} 字节",
                    )
                _write_spool(out, chunk, "请求体暂存")
                remaining -= len(chunk)
        return body_path

    def _resolve_input(self, body_path: str, req_dir: str) -> str:
        ctype = self.headers.get("Content-Type", "")
        if ctype.lower().startswith("multipart/form-data"):
            boundary = None
            for part in ctype.split(";"):
                part = part.strip()
                if part.lower().startswith("boundary="):
                    boundary = part[len("boundary="):].strip().strip('"')
                    break
            if not boundary:
                raise APNGError(BAD_REQUEST, "multipart Content-Type 缺少 boundary")
            input_path = os.path.join(req_dir, "input.apng")
            _extract_multipart_file(body_path, input_path, boundary)
            if os.path.getsize(input_path) == 0:
                raise APNGError(BAD_REQUEST, "上传的文件为空")
            return input_path
        # 原始 APNG 字节：请求体本身即输入
        return body_path

    def _handle_reverse(self) -> None:
        req_dir = tempfile.mkdtemp(prefix="apng-req-", dir=tempfile.gettempdir())
        meta = None
        response_started = False
        try:
            body_path = self._read_request_body(req_dir)
            input_path = self._resolve_input(body_path, req_dir)
            # 压缩帧暂存：240 帧样片约 2.8 MiB（旧 raw frames 为 240 MiB，
            # 会突破 32 MiB 的 RLIMIT_FSIZE 单文件写入上限）。
            frames_store = os.path.join(req_dir, "frames.zlib")

            with _build_semaphore:
                meta = build_reversed_animation(input_path, frames_store)

            # 校验与合成全部成功后才发送 200 响应头，保证坏片返回错误 JSON
            filename = "reversed_apng_512.apng"
            self.send_response(200)
            self.send_header("Content-Type", "image/apng")
            self.send_header(
                "Content-Disposition",
                f'attachment; filename="{filename}"',
            )
            self.send_header("X-APNG-Frames", str(meta.frame_count))
            self.send_header("X-APNG-Width", str(meta.width))
            self.send_header("X-APNG-Height", str(meta.height))
            self.send_header("Transfer-Encoding", "chunked")
            self.send_header("Cache-Control", "no-store")
            self.end_headers()
            response_started = True

            writer = ChunkedWriter(self.wfile)
            try:
                write_reversed_apng(meta, writer.write)
                writer.close()
            except (BrokenPipeError, ConnectionResetError):
                self.close_connection = True
                self.log_message("client disconnected while streaming result")
                return
            self.log_message(
                "reverse ok frames=%d %dx%d store=%s -> %s",
                meta.frame_count, meta.width, meta.height,
                f"{os.path.getsize(frames_store) / 1048576:.2f}MiB",
                filename,
            )
        except APNGError as exc:
            if not response_started:
                status = 413 if exc.code in (REQUEST_TOO_LARGE, STORAGE_LIMIT) else 400
                self._send_error(status, exc)
            else:
                # 响应头已发出后才失败（编码阶段理论上只可能是 IO/落盘）
                self.close_connection = True
                self.log_error("error after headers: %s", exc)
        except Exception as exc:  # noqa: BLE001 - 边界兜底，避免进程崩溃
            traceback.print_exc()
            err = APNGError(INTERNAL, f"服务器内部错误：{type(exc).__name__}: {exc}")
            if not response_started:
                self._send_error(500, err)
            else:
                self.close_connection = True
        finally:
            shutil.rmtree(req_dir, ignore_errors=True)


def create_server(host: str, port: int) -> ThreadingHTTPServer:
    return ThreadingHTTPServer((host, port), ReverseHandler)


def main(argv: Optional[list[str]] = None) -> int:
    import argparse

    parser = argparse.ArgumentParser(description="APNG 倒放 HTTP API")
    parser.add_argument("--host", default=os.environ.get("APNG_REVERSE_HOST", "0.0.0.0"))
    parser.add_argument("--port", type=int,
                        default=int(os.environ.get("APNG_REVERSE_PORT", "8080")))
    args = parser.parse_args(argv)

    httpd = create_server(args.host, args.port)
    fsize = fsize_limit_bytes()
    fsize_text = f"{fsize} 字节 ({fsize / 1048576:.0f} MiB)" if fsize is not None else "unlimited"
    sys.stderr.write(
        f"[apng-reverse] APNG reverse API v{__version__} "
        f"listening on http://{args.host}:{args.port}\n"
        f"[apng-reverse] RLIMIT_FSIZE 单文件写入上限 = {fsize_text}；"
        f"压缩帧暂存预算 {FILE_WRITE_LIMIT_BYTES // (1024 * 1024)} MiB/请求\n"
    )
    sys.stderr.flush()
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        sys.stderr.write("\n[apng-reverse] shutting down…\n")
    finally:
        httpd.server_close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
