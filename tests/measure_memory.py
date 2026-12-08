#!/usr/bin/env python3
"""限额实测：在 32 MiB 单文件写入上限下启动真实服务并核对全部硬性指标。

以子进程启动 ``python -m apng_reverse.server``，并通过 ``preexec_fn``
对子进程设置 ``RLIMIT_FSIZE = 32 MiB``（soft=hard）——与 Docker Compose
的 ``ulimits.fsize: 33554432``、shell 的 ``ulimit -f 32768`` 是同一个
内核机制。同时把 ``TMPDIR`` 指向独立目录，便于精确轮询本次服务产生的
请求暂存。

依次请求：
  1. 合法样片 sample_512x512_240.apng        （期望 200，240 帧倒序）
  2. 末帧截断变体 ..._truncated.apng          （期望 400 TRUNCATED，
     offset=612198 / chunk=fdAT#481，下载开始前拒绝）
  3. 合法样片再请求一次                        （拒收后同一进程仍可用）

测量与判定：
  - 每个请求阶段轮询 ``$TMPDIR/apng-req-*`` 的临时文件总大小峰值
    （限制 32 MiB/请求）与观测到的最大单文件；
  - 轮询 /proc/<pid>/status 的 VmRSS，结束读 VmHWM 内核高水位
    （限制 96 MiB）；
  - 全部请求结束后请求临时目录必须已清理；
  - /healthz 上报的 file_write_limit_bytes 必须等于 33554432；
  - 正常片输出 acTL=(240,0)、240 个 fcTL，delay 与生成器时间轴逐帧
    原样倒序一致。

用法：python3 tests/measure_memory.py [port]
"""

from __future__ import annotations

import http.client
import importlib.util
import json
import os
import resource
import struct
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

REPO = Path(__file__).resolve().parent.parent
SAMPLE = REPO / "samples" / "sample_512x512_240.apng"
TRUNCATED = REPO / "samples" / "sample_512x512_240_truncated.apng"

FSIZE_LIMIT = 32 * 1024 * 1024          # 32 MiB 单文件写入上限
TEMP_LIMIT_BYTES = 32 * 1024 * 1024     # 单次请求临时文件总大小峰值
RSS_LIMIT_KIB = 96 * 1024               # 96 MiB 进程峰值 RSS
EXPECTED_TRUNC_OFFSET = 612198          # 生成器记录的末 fdAT 块起始偏移
EXPECTED_TRUNC_CHUNK = "fdAT#481"


def load_generator():
    spec = importlib.util.spec_from_file_location(
        "make_samples", REPO / "samples" / "make_samples.py"
    )
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


GEN = load_generator()


# ---------------------------------------------------------------- 指标采样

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


def scan_temp(root: Path) -> tuple[int, int, int]:
    """返回 (apng-req-* 目录总字节, 最大单文件字节, 文件数)。"""
    total = 0
    largest = 0
    count = 0
    try:
        dirs = list(root.glob("apng-req-*"))
    except OSError:
        return 0, 0, 0
    for d in dirs:
        if not d.is_dir():
            continue
        for p in d.rglob("*"):
            try:
                if p.is_file() and not p.is_symlink():
                    size = p.stat().st_size
            except OSError:
                continue
            total += size
            count += 1
            if size > largest:
                largest = size
    return total, largest, count


class LimitMonitor(threading.Thread):
    """10 ms 轮询 RSS 高水位采样与临时目录占用。"""

    def __init__(self, pid: int, tmp_root: Path):
        super().__init__(daemon=True)
        self.pid = pid
        self.tmp_root = tmp_root
        self.stop_flag = threading.Event()
        self._lock = threading.Lock()
        self.peak_rss_kib = 0
        self.global_temp_peak = 0
        self.global_largest_file = 0
        self.phase_temp_peak = 0
        self.samples = 0

    def reset_phase(self) -> None:
        with self._lock:
            self.phase_temp_peak = 0

    def phase_peak(self) -> int:
        with self._lock:
            return self.phase_temp_peak

    def global_peaks(self) -> tuple[int, int, int]:
        with self._lock:
            return self.global_temp_peak, self.global_largest_file, self.peak_rss_kib

    def run(self) -> None:
        while not self.stop_flag.is_set():
            st = read_status(self.pid)
            rss = st.get("VmRSS", 0)
            total, largest, _nfiles = scan_temp(self.tmp_root)
            with self._lock:
                if rss > self.peak_rss_kib:
                    self.peak_rss_kib = rss
                if total > self.phase_temp_peak:
                    self.phase_temp_peak = total
                if total > self.global_temp_peak:
                    self.global_temp_peak = total
                if largest > self.global_largest_file:
                    self.global_largest_file = largest
            self.samples += 1
            self.stop_flag.wait(0.01)

    def stop(self) -> None:
        self.stop_flag.set()
        self.join(timeout=2)


# ---------------------------------------------------------------- HTTP 辅助

def wait_health(port: int, timeout: float = 30.0) -> dict:
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            conn = http.client.HTTPConnection("127.0.0.1", port, timeout=2)
            conn.request("GET", "/healthz")
            r = conn.getresponse()
            body = r.read()
            conn.close()
            if r.status == 200:
                return json.loads(body.decode("utf-8"))
            last = f"status {r.status}"
        except OSError as exc:
            last = str(exc)
            time.sleep(0.1)
    raise RuntimeError(f"服务未就绪: {last}")


def post_file(port: int, path: Path) -> tuple[int, dict, bytes, float]:
    body = path.read_bytes()
    started = time.perf_counter()
    conn = http.client.HTTPConnection("127.0.0.1", port, timeout=300)
    conn.request("POST", "/api/v1/reverse", body=body,
                headers={"Content-Type": "image/apng"})
    resp = conn.getresponse()
    data = resp.read()
    headers = {k.lower(): v for k, v in resp.getheaders()}
    status = resp.status
    conn.close()
    return status, headers, data, time.perf_counter() - started


def parse_apng_controls(data: bytes):
    """极简遍历，返回 (actl, [(delay_num, delay_den), ...])。"""
    assert data[:8] == b"\x89PNG\r\n\x1a\n"
    actl = None
    delays = []
    pos = 8
    while pos + 8 <= len(data):
        length = struct.unpack(">I", data[pos:pos + 4])[0]
        ctype = data[pos + 4:pos + 8]
        payload = data[pos + 8:pos + 8 + length]
        if ctype == b"acTL" and length == 8:
            actl = struct.unpack(">II", payload)
        elif ctype == b"fcTL" and length == 26:
            _seq, w, h, x, y, dn, dd, _disp, _blend = struct.unpack(
                ">IIIIIHHBB", payload
            )
            delays.append((dn, dd))
        pos += 12 + length
        if ctype == b"IEND":
            break
    return actl, delays


def check_normal_output(data: bytes) -> list[str]:
    problems = []
    try:
        actl, delays = parse_apng_controls(data)
    except Exception as exc:  # noqa: BLE001
        return [f"输出 APNG 解析失败：{type(exc).__name__}: {exc}"]
    if actl != (240, 0):
        problems.append(f"acTL={actl}，期望 (240, 0)（帧数/循环次数照旧）")
    if len(delays) != 240:
        problems.append(f"fcTL 帧数={len(delays)}，期望 240")
        return problems
    for k in range(240):
        expected = GEN.delay_for(239 - k)  # 倒序后第 k 帧用原第 239-k 帧 delay
        if delays[k] != expected:
            problems.append(
                f"倒序输出第 {k} 帧 delay={delays[k]}，"
                f"期望原帧 {239 - k} 的 {expected}"
            )
            break
    return problems


# ---------------------------------------------------------------- 主流程

def main() -> int:
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
    port = int(sys.argv[1]) if len(sys.argv) > 1 else 18080

    tmp_root = Path(tempfile.mkdtemp(prefix="apng-limit-tmp-"))
    env = os.environ.copy()
    env["PYTHONPATH"] = str(REPO) + os.pathsep + env.get("PYTHONPATH", "")
    env["PYTHONUNBUFFERED"] = "1"
    env["TMPDIR"] = str(tmp_root)

    def apply_process_limits() -> None:
        # 与 docker-compose.yml 的 ulimits.fsize（soft=hard=33554432）等价
        resource.setrlimit(resource.RLIMIT_FSIZE, (FSIZE_LIMIT, FSIZE_LIMIT))

    proc = subprocess.Popen(
        [sys.executable, "-m", "apng_reverse.server",
         "--host", "127.0.0.1", "--port", str(port)],
        cwd=str(REPO), env=env,
        stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True,
        preexec_fn=apply_process_limits,
    )
    monitor = LimitMonitor(proc.pid, tmp_root)
    failures: list[str] = []
    phase_report: list[str] = []
    try:
        health = wait_health(port)
        reported_limit = (health.get("limits") or {}).get("file_write_limit_bytes")
        print(f"服务已启动 pid={proc.pid} port={port} tmpdir={tmp_root}")
        print(f"/healthz 上报 file_write_limit_bytes={reported_limit} "
              f"（期望 {FSIZE_LIMIT}）")
        if reported_limit != FSIZE_LIMIT:
            failures.append(
                f"服务进程 RLIMIT_FSIZE 未生效：healthz 上报 {reported_limit}，"
                f"期望 {FSIZE_LIMIT}"
            )

        monitor.start()
        phases = [
            ("正常片 512x512/240 帧", SAMPLE, 200),
            ("末帧截断变体", TRUNCATED, 400),
            ("拒收后同进程再请求正常片", SAMPLE, 200),
        ]
        normal_outputs: list[bytes] = []
        for label, path, expect in phases:
            monitor.reset_phase()
            status, headers, data, elapsed = post_file(port, path)
            time.sleep(0.08)  # 等待 handler finally 清理/轮询采样
            phase_temp = monitor.phase_peak()
            hwm_kib = read_status(proc.pid).get("VmHWM", 0)
            phase_report.append(
                f"[{label}] HTTP {status} 响应 {len(data)} 字节 耗时 {elapsed:.2f}s "
                f"本请求临时峰值 {phase_temp / 1048576:.2f} MiB "
                f"VmHWM={hwm_kib / 1024:.1f} MiB"
            )
            print(phase_report[-1])
            if status != expect:
                failures.append(f"{label}：期望 HTTP {expect}，实际 {status}；"
                               f"响应头/体前 300 字节：{data[:300]!r}")
                continue
            if expect == 200:
                if headers.get("x-apng-frames") != "240":
                    failures.append(f"{label}：X-APNG-Frames="
                                    f"{headers.get('x-apng-frames')}（期望 240）")
                if not data.startswith(b"\x89PNG\r\n\x1a\n"):
                    failures.append(f"{label}：响应体不是 PNG/APNG")
                probs = check_normal_output(data)
                if probs:
                    failures.extend(f"{label} 输出校验：{p}" for p in probs)
                normal_outputs.append(data)
            else:
                try:
                    err = json.loads(data.decode("utf-8"))["error"]
                except Exception as exc:  # noqa: BLE001
                    failures.append(f"截断版响应不是 JSON 错误：{data[:300]!r} ({exc})")
                    continue
                print(f"    截断定位：code={err.get('code')} "
                      f"offset={err.get('offset')} chunk={err.get('chunk')}")
                if err.get("code") != "TRUNCATED":
                    failures.append(f"截断版错误码={err.get('code')}，期望 TRUNCATED")
                if err.get("offset") != EXPECTED_TRUNC_OFFSET:
                    failures.append(
                        f"截断版 offset={err.get('offset')}，"
                        f"期望原文件出错位置 {EXPECTED_TRUNC_OFFSET}"
                    )
                if err.get("chunk") != EXPECTED_TRUNC_CHUNK:
                    failures.append(
                        f"截断版 chunk={err.get('chunk')}，"
                        f"期望 {EXPECTED_TRUNC_CHUNK}"
                    )

        time.sleep(0.5)
        monitor.stop()
        temp_peak, largest_file, rss_peak_sampled = monitor.global_peaks()
        final = read_status(proc.pid)
        hwm_kib = final.get("VmHWM", rss_peak_sampled)

        leftovers = list(tmp_root.glob("apng-req-*"))
        print("-" * 72)
        print(f"采样次数 {monitor.samples}")
        print(f"单次请求临时目录峰值(全局观测) = {temp_peak / 1048576:.3f} MiB "
              f"（限制 {TEMP_LIMIT_BYTES / 1048576:.0f} MiB）")
        print(f"观测到最大单文件 = {largest_file / 1048576:.3f} MiB "
              f"（RLIMIT_FSIZE {FSIZE_LIMIT / 1048576:.0f} MiB）")
        for i, line in enumerate(phase_report):
            print(f"  阶段{i + 1} 临时峰值见上；判定阈值 32 MiB")
        print(f"采样峰值 VmRSS = {rss_peak_sampled / 1024:.2f} MiB")
        print(f"内核高水位 VmHWM = {hwm_kib / 1024:.2f} MiB（限制 "
              f"{RSS_LIMIT_KIB / 1024:.0f} MiB）")
        print(f"请求结束后残留暂存目录数 = {len(leftovers)} "
              f"（{[p.name for p in leftovers]}）")

        if temp_peak > TEMP_LIMIT_BYTES:
            failures.append(f"临时文件总大小峰值 {temp_peak} 字节超过 32 MiB")
        if largest_file > FSIZE_LIMIT:
            failures.append(f"存在单文件 {largest_file} 字节超过 RLIMIT_FSIZE")
        if hwm_kib > RSS_LIMIT_KIB:
            failures.append(f"VmHWM {hwm_kib} KiB 超过 96 MiB（{RSS_LIMIT_KIB} KiB）")
        if leftovers:
            failures.append(f"请求结束后未清理暂存：{[str(p) for p in leftovers]}")
        if len(normal_outputs) == 2 and normal_outputs[0] != normal_outputs[1]:
            # 两次正常片输入相同、流水线确定性，输出应完全一致
            failures.append("两次正常片输出字节不一致（确定性流水线异常）")

        print("-" * 72)
        if failures:
            print("限额实测判定：FAIL ❌")
            for f in failures:
                print("  ✗", f)
            return 1
        print("限额实测判定：PASS ✅（32 MiB 单文件上限下正常片 200 且帧/"
              "delay/plays 正确；截断版下载前 400 并定位；暂存已清理；"
              "RSS 与临时占用均在预算内；拒收后同进程正常）")
        return 0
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
        import shutil
        shutil.rmtree(tmp_root, ignore_errors=True)
        if os.environ.get("SHOW_SERVER_LOG") and proc.poll() is not None:
            try:
                tail = proc.stdout.read() if proc.stdout else ""
                if tail:
                    print("===== server log =====")
                    print(tail[-6000:])
            except Exception:
                pass


if __name__ == "__main__":
    raise SystemExit(main())
