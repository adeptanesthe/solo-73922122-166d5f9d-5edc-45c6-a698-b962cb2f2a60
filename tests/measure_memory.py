#!/usr/bin/env python3
"""测量 APNG 倒放服务进程在处理样片期间的峰值 RSS。

方法：以子进程启动 ``python -m apng_reverse.server``，轮询
``/proc/<pid>/status`` 的 VmRSS/VmHWM（VmHWM 是内核记录的进程
RSS 历史高水位，单位 kB），并用 HTTP 依次请求合法样片与末帧截断变体。

判定：处理任一样片（从请求发出到响应体收完）后，服务进程 VmHWM
不得超过 96 MiB（98304 kB）。

用法：python3 tests/measure_memory.py [port]
"""

from __future__ import annotations

import http.client
import os
import subprocess
import sys
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SAMPLE = REPO / "samples" / "sample_512x512_240.apng"
TRUNCATED = REPO / "samples" / "sample_512x512_240_truncated.apng"
LIMIT_KIB = 96 * 1024  # 96 MiB


def read_status(pid: int) -> dict[str, int]:
    out: dict[str, int] = {}
    try:
        text = Path(f"/proc/{pid}/status").read_text()
    except FileNotFoundError:
        return out
    for line in text.splitlines():
        if line.startswith(("VmRSS:", "VmHWM:", "VmSize:")):
            key, _, rest = line.partition(":")
            parts = rest.split()
            if parts and parts[1] == "kB":
                out[key.strip()] = int(parts[0])
    return out


class Monitor(threading.Thread):
    def __init__(self, pid: int):
        super().__init__(daemon=True)
        self.pid = pid
        self.stop_flag = threading.Event()
        self.peak_rss_kib = 0
        self.samples = 0

    def run(self) -> None:
        while not self.stop_flag.is_set():
            st = read_status(self.pid)
            rss = st.get("VmRSS", 0)
            if rss > self.peak_rss_kib:
                self.peak_rss_kib = rss
            self.samples += 1
            self.stop_flag.wait(0.01)

    def stop(self) -> None:
        self.stop_flag.set()
        self.join(timeout=2)


def wait_health(port: int, timeout: float = 30.0) -> None:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            conn.request("GET", "/healthz")
            r = conn.getresponse()
            r.read()
            conn.close()
            if r.status == 200:
                return
            last = f"status {r.status}"
        except OSError as exc:
            last = str(exc)
            time.sleep(0.1)
    raise RuntimeError(f"服务未就绪: {last}")


def post_file(port: int, path: Path) -> tuple[int, int, float]:
    body = path.read_bytes()
    started = time.perf_counter()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=300)
    conn.request("POST", "/api/v1/reverse", body=body,
                 headers={"Content-Type": "image/apng"})
    resp = conn.getresponse()
    data = resp.read()
    status = resp.status
    conn.close()
    elapsed = time.perf_counter() - started
    return status, len(data), elapsed


def main() -> int:
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 18080
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO)
    env["PYTHONUNBUFFERED"] = "1"
    proc = subprocess.Popen(
        [sys.executable, "-m", "apng_reverse.server",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(REPO), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
    )
    monitor = Monitor(proc.pid)
    try:
        wait_health(port)
        monitor.start()
        print(f"服务已启动 pid={proc.pid} port={port}")

        for label, path, expect in [
            ("合法样片 512x512/240 帧", SAMPLE, 200),
            ("末帧截断变体", TRUNCATED, 400),
            ("合法样片再请求一次", SAMPLE, 200),
        ]:
            status, nbytes, elapsed = post_file(port, path)
            hwm = read_status(proc.pid).get("VmHWM", 0)
            print(f"[{label}] HTTP {status} 响应 {nbytes} 字节 "
                  f"耗时 {elapsed:.2f}s  当前 VmHWM={hwm/1024:.1f} MiB")
            if status != expect:
                print(f"  !! 期望 HTTP {expect}", file=sys.stderr)

        time.sleep(0.3)
        monitor.stop()
        final = read_status(proc.pid)
        hwm_kib = final.get("VmHWM", monitor.peak_rss_kib)
        print("-" * 64)
        print(f"采样次数 {monitor.samples}，采样到的峰值 VmRSS="
              f"{monitor.peak_rss_kib/1024:.2f} MiB")
        print(f"内核高水位 VmHWM={hwm_kib/1024:.2f} MiB "
              f"(限制 {LIMIT_KIB/1024:.0f} MiB)")
        ok = hwm_kib <= LIMIT_KIB
        print("内存判定：", "PASS ✅" if ok else "FAIL ❌")
        return 0 if ok else 1
    finally:
        monitor.stop()
        try:
            proc.terminate()
            proc.wait(timeout=10)
        except Exception:  # 某些沙箱禁止向子进程发信号；尽力清理
            try:
                proc.kill()
                proc.wait(timeout=5)
            except Exception:
                pass
        # 仅在进程已退出时读取服务日志，避免管道 read 阻塞
        if proc.poll() is not None and os.environ.get("SHOW_SERVER_LOG"):
            try:
                tail = proc.stdout.read() if proc.stdout else ""
                print(tail[-4000:])
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
