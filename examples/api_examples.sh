#!/usr/bin/env bash
# APNG 倒放 API 可调用示例（curl）。
#
# 前置：服务已启动，例如：
#   docker compose up --build -d
# 或本地：
#   python3 -m apng_reverse.server --host 0.0.0.0 --port 8080
#
# 可选环境变量：
#   BASE=http://127.0.0.1:8080  SAMPLE=path/to/x.apng  OUT=/tmp/reversed.apng
set -euo pipefail

BASE="${BASE:-http://127.0.0.1:8080}"
ROOT="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
SAMPLE="${SAMPLE:-$ROOT/samples/sample_512x512_240.apng}"
TRUNC="${TRUNC:-$ROOT/samples/sample_512x512_240_truncated.apng}"
OUT="${OUT:-/tmp/reversed.apng}"

echo "== 0. 等待服务就绪：$BASE/healthz =="
curl --retry-connrefused --retry 30 --retry-delay 1 --retry-max-time 45 \
  -fsS "$BASE/healthz"; echo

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
PY

echo
echo "== 2. multipart/form-data 上传（字段名 file） =="
curl -fsS -X POST "$BASE/api/v1/reverse" \
  -F "file=@$SAMPLE;type=image/apng" \
  -o /tmp/reversed_multipart.apng
ls -lh /tmp/reversed_multipart.apng

echo
echo "== 3. 末帧截断变体（预期 HTTP 400 与出错位置 JSON） =="
curl -sS -X POST "$BASE/api/v1/reverse" \
  -H 'Content-Type: image/apng' \
  --data-binary @"$TRUNC" \
  -w '\nHTTP_STATUS=%{http_code}\n'

echo
echo "== 4. 其余坏片：错误签名 / CRC 不符 / 帧矩形越界 =="
for b in bad_signature bad_crc bad_rect; do
  echo "--- $b.apng ---"
  curl -sS -X POST "$BASE/api/v1/reverse" \
    -H 'Content-Type: image/apng' \
    --data-binary @"$ROOT/samples/bad/$b.apng" \
    -w '\nHTTP_STATUS=%{http_code}\n'
done

echo
echo "全部示例调用完成。正常倒放结果：$OUT"
