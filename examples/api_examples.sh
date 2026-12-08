#!/usr/bin/env bash
# APNG 倒放 API 可调用示例（curl）——在 32 MiB 单文件写入限额下可直接运行。
#
# 前置：服务已启动（服务进程必须带 RLIMIT_FSIZE=32MiB，二选一）：
#   1) Docker Compose（推荐，docker-compose.yml 已含 ulimits.fsize）：
#        docker compose up --build -d
#   2) 本机直接启动（等价限额：ulimit -f 的单位是 1024 字节块，32MiB=32768）：
#        ( ulimit -f 32768; python3 -m apng_reverse.server --host 0.0.0.0 --port 8080 ) &
#
# 可选环境变量：
#   BASE=http://127.0.0.1:8080  SAMPLE=path/to/x.apng  OUT=/tmp/reversed.apng
#
# 本脚本依次演示：健康检查/限额回显、原始字节上传、multipart 上传、
# 末帧截断（预期 400 + 出错偏移）、其余三类坏片；全部调用在 32 MiB
# 单文件写入上限下完成（正常片单次请求临时峰值约 3.3 MiB，RSS ≈ 25 MiB）。
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8080}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SAMPLE="${SAMPLE:-$ROOT/samples/sample_512x512_240.apng}"
TRUNC="${TRUNC:-$ROOT/samples/sample_512x512_240_truncated.apng}"
OUT="${OUT:-/tmp/reversed.apng}"
TMPDIR_HOST="${TMPDIR:-/tmp}"

echo "== 0. 等待服务就绪：$BASE/healthz =="
HEALTH="$(curl --retry-connrefused --retry 30 --retry-delay 1 --retry-max-time 45 \
  -fsS "$BASE/healthz")"
echo "$HEALTH"
python3 - "$HEALTH" <<'PY'
import json, sys
h = json.loads(sys.argv[1])
lim = (h.get("limits") or {}).get("file_write_limit_bytes")
if lim is None:
    print("  注意：服务未报告 RLIMIT_FSIZE（可能未按 32 MiB 限额启动）；"
          "请使用 docker compose（已配 ulimits.fsize）或 `ulimit -f 32768` 启动。")
else:
    print(f"  服务进程单文件写入上限 file_write_limit_bytes={lim} "
          f"（{lim/1048576:.0f} MiB）")
    assert lim == 33554432, f"限额不是 32 MiB：{lim}"
PY

echo
echo "== 1. 原始 APNG 字节上传（推荐，Content-Type: image/apng） =="
curl -fsS -X POST "$BASE/api/v1/reverse" \
  -H 'Content-Type: image/apng' \
  --data-binary @"$SAMPLE" \
  -D /tmp/apng_reverse_headers.txt -o "$OUT"
echo "--- 响应头（关键行） ---"
grep -iE '^HTTP/|^Content-Type:|^Content-Disposition:|^X-APNG-' /tmp/apng_reverse_headers.txt || true
echo "--- 输出文件 ---"
ls -lh "$OUT"
python3 - "$OUT" <<'PY'
import struct, sys
p = sys.argv[1]
data = open(p, 'rb').read()
assert data[:8] == b'\x89PNG\r\n\x1a\n', '输出不是 PNG 签名'
pos, frames = 8, 0
while pos + 8 <= len(data):
    n = struct.unpack('>I', data[pos:pos+4])[0]
    t = data[pos+4:pos+8]
    if t == b'acTL':
        print('acTL num_frames,num_plays =', struct.unpack('>II', data[pos+8:pos+16]))
    if t == b'fcTL':
        frames += 1
    if t == b'IEND':
        break
    pos += 12 + n
print('输出 fcTL 帧数 =', frames)
assert frames == 240, f'期望 240 帧，实际 {frames}'
PY

echo
echo "== 2. multipart/form-data 上传（字段名 file） =="
curl -fsS -X POST "$BASE/api/v1/reverse" \
  -F "file=@$SAMPLE;type=image/apng" \
  -o /tmp/reversed_multipart.apng
ls -lh /tmp/reversed_multipart.apng
python3 - <<'PY'
import struct
data = open('/tmp/reversed_multipart.apng','rb').read()
pos, frames = 8, 0
while pos + 8 <= len(data):
    n = struct.unpack('>I', data[pos:pos+4])[0]
    t = data[pos+4:pos+8]
    if t == b'fcTL': frames += 1
    if t == b'IEND': break
    pos += 12 + n
assert frames == 240, frames
print('multipart 输出 fcTL 帧数 =', frames, 'OK')
PY

echo
echo "== 3. 末帧截断变体（预期 HTTP 400，下载开始前返回 + 出错位置） =="
TRUNC_BODY="$(curl -sS -X POST "$BASE/api/v1/reverse" \
  -H 'Content-Type: image/apng' \
  --data-binary @"$TRUNC" \
  -w '\nHTTP_STATUS=%{http_code}')"
echo "$TRUNC_BODY"
python3 - "$TRUNC_BODY" <<'PY'
import json, sys
raw = sys.argv[1]
body, _, status_line = raw.rpartition('\nHTTP_STATUS=')
status = int(status_line.strip())
err = json.loads(body)['error']
print(f"解析：HTTP {status} code={err['code']} offset={err['offset']} chunk={err['chunk']}")
assert status == 400
assert err['code'] == 'TRUNCATED'
assert err['offset'] == 612198 and err['chunk'] == 'fdAT#481'
PY

echo
echo "== 4. 其余坏片：错误签名 / CRC 不符 / 帧矩形越界（均预期 400） =="
for b in bad_signature bad_crc bad_rect; do
  echo "--- $b.apng ---"
  curl -sS -X POST "$BASE/api/v1/reverse" \
    -H 'Content-Type: image/apng' \
    --data-binary @"$ROOT/samples/bad/$b.apng" \
    -w '\nHTTP_STATUS=%{http_code}\n'
done

echo
echo "== 5. 拒收后同一进程再传正常片（预期 200，验证无状态污染/可恢复） =="
curl -fsS -X POST "$BASE/api/v1/reverse" \
  -H 'Content-Type: image/apng' \
  --data-binary @"$SAMPLE" \
  -o /tmp/reversed_after_reject.apng
ls -lh /tmp/reversed_after_reject.apng
python3 - <<'PY'
data = open('/tmp/reversed_after_reject.apng','rb').read()
assert data[:8] == b'\x89PNG\r\n\x1a\n' and len(data) == 2898966, len(data)
print('拒收后正常片输出', len(data), '字节，与基线一致 OK')
PY

echo
echo "== 6. 本机暂存清理核对（仅当服务直接跑在宿主机、TMPDIR 可见时） =="
LEFTOVERS="$(find "$TMPDIR_HOST" -maxdepth 1 -type d -name 'apng-req-*' 2>/dev/null | wc -l | tr -d ' ')"
if [ "$LEFTOVERS" = "0" ]; then
  echo "宿主机 $TMPDIR_HOST 下无 apng-req-* 残留目录（Docker 部署时暂存在容器 /tmp，"
  echo '可用 `docker compose exec apng-reverse sh -c "ls -d /tmp/apng-req-* 2>/dev/null | wc -l"` 核对，应为 0）。'
else
  echo "发现 $LEFTOVERS 个 apng-req-* 目录（若服务在 Docker 内则属正常不可见）："
  find "$TMPDIR_HOST" -maxdepth 1 -type d -name 'apng-req-*' -print
fi

echo
echo "全部示例调用完成。正常倒放结果：$OUT"
echo "限额/内存/暂存峰值的完整实测见：python3 tests/measure_memory.py 18092"
