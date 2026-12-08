# APNG 倒放 API（Python 标准库实现 + Docker Compose）

把 APNG 展播片**逐帧还原为观众当时看到的完整画面**，再按原帧顺序倒序编码成
新的 APNG；每帧保留原始 `delay_num/delay_den` 停留时间，`acTL.num_plays`
循环次数原样保留。

适用场景：展柜屏只能顺播，布展员希望把“展品展开”的动画倒放，作为收展指引。

- 输入契约：边长 ≤ **512×512**、**8-bit RGBA（color type 6）**、**非隔行**
  （interlace=0）；APNG 首图（IDAT 默认图像）即第 0 帧。
- 运行时**只依赖 Python 3.11 标准库**（`zlib/struct/http.server/...`），
  Docker 镜像无需 `pip install` 任何包。
- **限额适配（本次修复的核心）**：交付部署给服务进程设置 Linux 单文件写入
  上限 `RLIMIT_FSIZE = 32 MiB`（`docker-compose.yml` 的 `ulimits.fsize`，
  等价 `ulimit -f 32768`）。流水线不再写 240 MiB 的原始帧文件，而是把每帧
  完整画面当场压缩（与输出相同的 zlib level 6）后顺序追加到单个
  `frames.zlib`——512×512/240 帧样片压缩后仅 **2.75 MiB**，单次请求
  临时目录总峰值实测 **≈ 3.34 MiB**（上限 32 MiB），服务进程
  VmHWM 实测 **≈ 24.4 MiB**（上限 96 MiB）。

---

## 1. 为什么不能直接把帧块倒序拼接

原片通常包含三类“非完整画面”的帧：

1. **局部帧**：`fcTL` 的宽高/偏移只覆盖一小块矩形，其余区域沿用画布；
2. **半透明叠加**：`blend_op=1 (OVER)`，帧图像带 Alpha，需要与画布做 Alpha 合成；
3. **恢复前一画面的帧**：`dispose_op=2 (PREVIOUS)`，该帧显示后要把矩形区域
   恢复到合成它之前的内容；另有 `dispose_op=1 (BACKGROUND)` 清区域。

若简单地把 `fcTL/fdAT` 块倒排，合成状态、disposal 快照与混合顺序全部错乱，
必然留下残影/穿帮。本服务的做法是：

```
原 APNG（请求体落盘 request.bin，样片 ≈ 0.6 MiB）
  │  ① 顺序分块遍历：签名 / 每块 CRC32 / IHDR 契约 / fcTL 矩形边界 / 末帧完整性
  │     —— 全部校验与正向合成在发送 200 响应头之前完成，坏片一律 400 JSON
  │  ② 按 APNG 规范正向模拟合成，得到每帧“完整画面” F₀…F₂₃₉（512×512 RGBA）
  │     —— 画布仅 1 MiB、扫描线缓冲 2 KiB、单块缓冲 ≤ 256 MiB 声明上限内
  │     —— 每合成完一帧立即 encode_rgba_frame(level=6) 压成 ≈ 8–14 KiB zlib 流，
  │        顺序追加到请求目录 frames.zlib（240 帧合计 ≈ 2.75 MiB，单文件远低于
  │        32 MiB RLIMIT_FSIZE）；内存只留 (offset,length) 索引与原始 delay
  │  ③ 按 F₂₃₉ → F₀ 用索引定位读回对应 zlib 流，直接打包为
  │     “每帧全画布、SOURCE、dispose=NONE”的新 APNG（压缩字节与旧 raw 管线
  │     现场编码逐字节相同），delay 逐帧原样反转，acTL.num_plays 原样
  ▼
倒序 APNG（HTTP chunked 流式下载，样片 2,898,966 字节 ≈ 2.77 MiB）
```

**为什么旧实现会在 32 MiB 限额下返回 500**：旧管线把 240 个 1 MiB 原始画布
顺序写入单个 `frames.raw`（共 240 MiB）。`RLIMIT_FSIZE=32 MiB` 时写到
第 33 帧附近，内核让 `write()` 返回 `EFBIG`（Python 将 SIGXFSZ 置为忽略，
进程不会被杀，而是抛 `OSError: [Errno 27] File too large`），被服务边界
兜底成 `500 INTERNAL`。截断样片同理——它自身的末帧截断点（偏移 612198）
在第 239 帧，管线在第 33 帧就先撞上写入限额，所以根本走不到截断校验，
两份样片都表现为 500。新管线的暂存体积缩小约 87 倍，且写入前还有累计预算
检查（超限抛 `STORAGE_LIMIT` → 413），从根上消除该故障。

内存有界的关键：画布仅 1 MiB、扫描线缓冲 2 KiB、压缩对象逐帧创建释放；
240 个完整帧以压缩态落在磁盘小文件而非内存；每个请求独立临时目录，
响应结束（含拒绝）即在 `finally` 中整体删除。合成阶段用全局信号量串行，
避免并发请求叠加 RSS/磁盘。

---

## 2. 目录结构

```
/workspace
├── Dockerfile                 # python:3.11-slim，纯标准库，非 root 运行，带 healthcheck
├── docker-compose.yml         # 启动服务，映射 8080；ulimits.fsize=32MiB，含健康检查
├── .dockerignore / .gitignore
├── requirements.txt           # 运行时无依赖（仅注释列出可选校验工具）
├── README.md                  # 本文档
├── apng_reverse/
│   ├── errors.py              # 带偏移/块名的 APNGError 与错误码（含 STORAGE_LIMIT）
│   ├── codec.py               # PNG 分块/CRC、五种反滤波、Alpha 合成、帧编/解码
│   ├── reverse.py             # 校验 + 正向合成 + CompressedFrameStore 压缩暂存
│   │                          # + 倒序编码（核心流水线；另保留 raw-sink 兼容入口）
│   ├── server.py              # ThreadingHTTPServer API（raw / multipart / chunked；
│   │                          #   /healthz 回显 RLIMIT_FSIZE；EFBIG 结构化处理）
│   └── cli.py                 # 命令行：python -m apng_reverse.cli IN OUT
├── samples/
│   ├── make_samples.py        # 样片/坏片生成器（确定性，可重复生成）
│   ├── sample_512x512_240.apng                 # ★ 合法样片 512² / 240 帧（614,794 B）
│   ├── sample_512x512_240_truncated.apng       # ★ 末帧（最后 fdAT#481 中段）截断版（613,492 B）
│   └── bad/
│       ├── bad_signature.apng  # 签名错误
│       ├── bad_crc.apng        # IDAT 数据翻转但不重算 CRC
│       └── bad_rect.apng       # fcTL 宽度篡改为 1024（越界）并重算 CRC
├── examples/
│   ├── api_examples.sh        # 可直接运行的 curl 全流程（限额回显/正常/multipart/
│   │                          #   截断定位/四类坏片/拒收后恢复/暂存清理核对）
│   └── python_client.py       # 纯 urllib 的 Python 客户端示例（含 healthz 限额回显）
└── tests/
    ├── test_apng.py           # 18 项 unittest（滤波/错误码/像素倒序/压缩暂存/HTTP 端到端）
    └── measure_memory.py      # 限额实测：子进程置 RLIMIT_FSIZE=32MiB，轮询
                               #   临时目录峰值 + /proc VmRSS/VmHWM，跑两份样片+恢复请求
```

样片内容（`samples/make_samples.py` 确定性生成，无随机/时间依赖）：

- 第 0 帧：完整不透明“展柜”背景（渐变展厅、铭牌、展柜、层板、展台与静态展品），
  即首图=首帧；
- 1–239 帧中大部分是 **72×72 局部矩形**的移动发光展品精灵：带逐像素 Alpha、
  `blend=OVER`、`dispose=PREVIOUS`（每帧后恢复背景，不留运动残影）；
- 5 个全宽**半透明信息条**（Alpha 56–64，`OVER` + `NONE` 持久叠加）；
- 4 个**标注弹窗**（半透明面板 + 边框 + 文字条，`dispose=PREVIOUS`，显示后恢复）；
- 1 个 `dispose=BACKGROUND` 闪光卡，覆盖清区域路径；
- 每帧停留时间按确定性序列变化（如 70–190 ms），弹窗 450 ms、信息条 140 ms、
  闪光 300 ms、首帧 120 ms，便于逐帧核对“停留时间原样反转”。

重新生成样片：

```bash
python3 samples/make_samples.py
```

---

## 3. 用 Docker Compose 启动（推荐交付方式，已带 32 MiB 写入限额）

```bash
# 在 /workspace（本目录，含 docker-compose.yml）下
docker compose up --build -d

# 查看状态与日志（启动日志会打印 RLIMIT_FSIZE）
docker compose ps
docker compose logs apng-reverse | grep -E 'RLIMIT|listening'
#   [apng-reverse] RLIMIT_FSIZE 单文件写入上限 = 33554432 字节 (32 MiB)；
#   压缩帧暂存预算 32 MiB/请求

# 健康检查（limits.file_write_limit_bytes 应回显 33554432）
curl -s http://127.0.0.1:8080/healthz | python3 -m json.tool
#   "limits": {
#     "max_side_px": 512, "format": "RGBA8 non-interlaced",
#     "max_request_bytes": 268435456,
#     "file_write_limit_bytes": 33554432,
#     "temp_budget_bytes": 33554432 }

# 运行可调用的 API 示例（在宿主机执行，使用仓库内样片；脚本会断言限额=32MiB）
bash examples/api_examples.sh

# 容器内复核 RSS 高水位（请求前后各看一次）
docker compose exec apng-reverse cat /proc/1/status | grep -E 'VmHWM|VmRSS'
# 容器内核对请求暂存已清理（应输出 0）
docker compose exec apng-reverse sh -c 'ls -d /tmp/apng-req-* 2>/dev/null | wc -l'

# 停止
docker compose down
```

`docker-compose.yml` 中的限额配置（Docker ulimit 的 `fsize` 单位为字节）：

```yaml
    ulimits:
      fsize:
        soft: 33554432   # 32 * 1024 * 1024
        hard: 33554432
```

> 端口可改：编辑 `docker-compose.yml` 的 `"8080:8080"`（左侧为宿主机端口）；
> 服务监听地址/端口也可用环境变量 `APNG_REVERSE_HOST` / `APNG_REVERSE_PORT` 覆盖。

### 本地不用 Docker 运行（仅需 Python 3.11，等价限额复现）

`ulimit -f` 的单位是 **1024 字节块**，32 MiB = 32768 块：

```bash
# 方式 A：直接起服务并手工调用示例
( ulimit -f 32768; python3 -m apng_reverse.server --host 0.0.0.0 --port 8080 ) &
BASE=http://127.0.0.1:8080 bash examples/api_examples.sh

# 方式 B：一键限额实测（脚本自己给服务子进程 setrlimit(RLIMIT_FSIZE)，
# 并轮询临时目录峰值与 RSS，跑完打印 PASS/FAIL）
python3 tests/measure_memory.py 18092

# 命令行直接转换（同样走压缩暂存，限额下可用）
( ulimit -f 32768; python3 -m apng_reverse.cli \
    samples/sample_512x512_240.apng /tmp/reversed.apng )
```

容器内也可以直接跑自测：

```bash
docker compose exec apng-reverse \
  python -m unittest discover -s tests -p 'test_*.py' -v
```

---

## 4. API 说明

### `GET /healthz`

健康检查，返回 200 JSON；`limits.file_write_limit_bytes` 为服务进程当前
`RLIMIT_FSIZE` 软上限（未设限额时为 `null`），可用来确认部署限额是否生效。

### `GET /`

极简浏览器上传页（选择 APNG → 上传 → 自动下载 `reversed.apng`），无外部资源。

### `POST /api/v1/reverse`（别名 `POST /reverse`）

上传一个 APNG，返回倒序 APNG 文件流。

**请求体形式（二选一）：**

1. 原始 APNG 字节（推荐）：
   ```bash
   curl -X POST http://127.0.0.1:8080/api/v1/reverse \
     -H 'Content-Type: image/apng' \
     --data-binary @samples/sample_512x512_240.apng \
     -o reversed.apng -D -
   ```
2. `multipart/form-data`，文件字段名 `file`：
   ```bash
   curl -X POST http://127.0.0.1:8080/api/v1/reverse \
     -F 'file=@samples/sample_512x512_240.apng;type=image/apng' \
     -o reversed.apng
   ```

**成功响应：**

- `200`，`Content-Type: image/apng`；
- `Content-Disposition: attachment; filename="reversed_apng_512.apng"`；
- 自定义头 `X-APNG-Frames: 240`、`X-APNG-Width: 512`、`X-APNG-Height: 512`；
- 传输编码 `Transfer-Encoding: chunked`（边打包边发送，不在内存攒整个输出）；
- 响应体即合法 APNG：240 个全画布帧，帧序为原片 239→0，delay 逐帧原样反转，
  `acTL.num_plays` 与原片一致（样片为 0=循环）。样片输出固定 2,898,966 字节。

**错误响应（坏片在发送 200 头之前完成全部校验，因此一律返回 JSON；
截断版在下载开始前即 400）：**

HTTP `400`（请求体超过 256 MiB 或暂存预算/写入限额为 `413`，路径未知为 `404`）：

```json
{
  "ok": false,
  "error": {
    "code": "TRUNCATED",
    "message": "fdAT#481（偏移 612198）的分块数据被截断：文件在偏移 613492 处提前结束（还需 1286 字节）",
    "offset": 612198,
    "chunk": "fdAT#481",
    "detail": "请求读取 2572 字节，实际读到 1286 字节"
  }
}
```

`offset` 为文件字节偏移（分块起始或 CRC 字段位置，见 `fcTL_field_offsets`），
`chunk` 给出块类型与序号/帧号，可直接定位出错位置。对交付截断样片，
出错位置固定为 **末 `fdAT#481` 块起始 offset=612198**（文件在 613492 EOF，
声明数据 2572 字节、仅剩 1286）。错误码：

| code | 含义 | HTTP | 触发位置示例（随附坏片） |
|---|---|---|---|
| `BAD_SIGNATURE` | PNG 签名错误 | 400 | `bad_signature.apng`，offset=0 |
| `TRUNCATED` | 分块头/数据/CRC 缺失、zlib 流或扫描线不足、缺 IEND（末帧截断） | 400 | `..._truncated.apng`：末 `fdAT#481` 起始 offset=612198，文件在 613492 EOF |
| `CRC_MISMATCH` | 分块 CRC32 不符 | 400 | `bad_crc.apng`：`IDAT#3` CRC 字段 offset=7573（块起始 91） |
| `RECT_OUT_OF_BOUNDS` | fcTL 矩形宽高≤0、偏移为负或 `x+w/y+h` 越界 | 400 | `bad_rect.apng`：帧 5 fcTL offset=18065，width=1024 |
| `UNSUPPORTED_FORMAT` | 超出输入契约（边长>512、位深≠8、颜色类型≠6、隔行等） | 400 | 测试用例覆盖 513 宽/隔行/RGB |
| `INVALID_STRUCTURE` | 块顺序/长度/序号语义等结构错误 | 400 | — |
| `IMAGE_DATA_CORRUPT` | zlib 解压失败或非法滤波类型 | 400 | — |
| `FRAME_COUNT_MISMATCH` | acTL 帧数与实际 fcTL 数不一致 | 400 | — |
| `REQUEST_TOO_LARGE` | 请求体 > 256 MiB（声明 Content-Length） | 413 | — |
| `STORAGE_LIMIT` | 暂存写入触及 RLIMIT_FSIZE 或请求暂存预算（32 MiB） | 413 | 限额下超规模输入的防御路径；两份交付样片不触发 |
| `BAD_REQUEST` | 缺少 Content-Length、multipart 格式错误等 | 400 | — |
| `INTERNAL` | 未预期服务端异常（边界兜底，不再因 EFBIG 裸奔成 500） | 500 | — |

服务无请求间状态：坏片只影响当次请求，临时目录在 `finally` 中清理；
坏片之后的下一份正常片可立即转换（HTTP 顺序测试与限额实测均覆盖
“截断 → 同进程正常片 200”）。

---

## 5. 自测与实测结果

### 5.1 自动化测试（18 项，全部通过）

```bash
$ python3 -m unittest discover -s tests -p 'test_*.py' -v
...
Ran 18 tests in ~40s
OK

# 且在 ResourceWarning 视为错误下同样通过（临时文件句柄均显式关闭）
$ python3 -W error::ResourceWarning -m unittest discover -s tests -p 'test_*.py'
Ran 18 tests in 40.295s
OK
```

覆盖：

- PNG 五种扫描线滤波（None/Sub/Up/Avg/Paeth）编解码往返一致；
- Alpha 合成公式全取值范围不越界（0–255）；
- 契约拒绝：513 宽、隔行、RGB 颜色类型、过短文件、错误签名；
- 四个交付坏片分别抛出 `TRUNCATED / BAD_SIGNATURE / CRC_MISMATCH /
  RECT_OUT_OF_BOUNDS`，且 `offset` 有效、与生成器记录的位置一致；
- 合法样片：240 帧、512²、每帧 delay 与生成时间轴逐帧相等、控制块确实包含
  局部帧/OVER/PREVIOUS/BACKGROUND 三类特征；
- **压缩暂存**：`frames.zlib` 索引 240 项且长度之和恰好覆盖文件、文件 < 32 MiB、
  单帧 blob < 32 MiB；预算耗尽时抛 `STORAGE_LIMIT`；RGBA 帧编解码往返一致；
  压缩暂存逐帧解压与 raw 一次性合成 240/240 字节相等；
- 输出结构：IHDR=8bit RGBA 非隔行、acTL=(240,0)、240 个全画布 SOURCE/NONE
  fcTL、delay 逐帧原样倒序；输出再走一次合成后与原片完整帧 `F[239-k]`
  **240/240 字节相等**；
- HTTP 端到端（真实 TCP + 线程服务器）：`/healthz`（含限额字段）、`/`、404；
  原始上传成功；multipart 上传成功；截断/CRC/越界/签名四个坏片返回 400 JSON；
  **坏片连续拒绝后再次上传正常片仍 200**。

### 5.2 输出与基线的字节一致性（本次修复的正确性核对）

重构前的基线代码在无限额环境生成的倒放输出为
`/tmp/.../ref_reversed.apng`（2,898,966 字节）。新压缩暂存管线的 CLI 输出
与之 `cmp` **逐字节相同**；HTTP raw 与 multipart（curl 与纯 urllib 客户端）
下载结果也均与该基线 **byte-identical**。即存储方式改变没有触及任何像素/
delay/分块语义。

### 5.3 限额下功能调用实测（2026-12-08，本机 Python 3.11.2 + Linux）

先复现故障：以 `ulimit -f 32768`（RLIMIT_FSIZE soft=hard=33554432）启动
**修复前**服务，两份样片均返回 `HTTP 500`：

```
正常片   → 500 {"code":"INTERNAL","message":"服务器内部错误：OSError: [Errno 27] File too large"}
           服务端栈：reverse.py finish_current_frame -> frames_out.write(canvas) EFBIG（第 33 帧附近）
截断版   → 500 同样 EFBIG（在到达末帧截断校验之前就被 240 MiB raw 暂存撑爆）
```

修复后，在同一限额下运行 `bash examples/api_examples.sh`（BASE 指向限额服务），
全部步骤通过（脚本内嵌断言）：

- 步骤 0：`/healthz` 回显 `file_write_limit_bytes=33554432`，脚本断言通过；
- 步骤 1：正常片 raw 上传 → `HTTP/1.1 200`，`X-APNG-Frames: 240`，
  输出 `/tmp/reversed.apng` 2,898,966 字节，解析 `acTL=(240,0)`、240 fcTL；
- 步骤 2：multipart → 200，`/tmp/reversed_multipart.apng` 2,898,966 字节，240 fcTL；
- 步骤 3：截断版 → `HTTP 400`，
  `code=TRUNCATED offset=612198 chunk=fdAT#481`（脚本断言位置）；
- 步骤 4：`bad_signature` → 400 `BAD_SIGNATURE offset=0`；
  `bad_crc` → 400 `CRC_MISMATCH offset=7573`；
  `bad_rect` → 400 `RECT_OUT_OF_BOUNDS offset=18065`（含矩形/画布/字段偏移）；
- 步骤 5：拒收后同一服务进程再传正常片 → 200，输出 2,898,966 字节与基线一致；
- 步骤 6：宿主机 `/tmp` 无 `apng-req-*` 残留目录（`count=0`）。
- `examples/python_client.py` 的 raw 与 multipart 两次调用均成功，
  输出与基线逐字节一致，启动时打印 `RLIMIT_FSIZE=33554432 字节（32 MiB）`。
- CLI 在 `ulimit -f 32768` 下：正常片
  `OK: 512x512 240 帧 -> ...（耗时 4.50s，plays=0）`；四个坏片均退出码 2
  并打印 code/offset/chunk，拒绝时不产生输出文件。

### 5.4 限额 / 临时盘 / RSS 实测（题目硬性指标）

`tests/measure_memory.py` 以子进程启动真实服务，并在 `preexec_fn` 中对服务
子进程设置 `RLIMIT_FSIZE=(32 MiB, 32 MiB)`（与 Compose `ulimits.fsize`、
`ulimit -f 32768` 同一内核机制），`TMPDIR` 指向独立目录以便 10 ms 轮询
`apng-req-*` 临时目录总大小/最大单文件，同时轮询 `/proc/<pid>/status`
VmRSS、结束读 VmHWM。顺序：正常片 → 截断版 → 拒收后正常片。末次运行原始输出：

```
服务已启动 pid=537 port=18094 tmpdir=/tmp/apng-limit-tmp-znkr7ht4
/healthz 上报 file_write_limit_bytes=33554432 （期望 33554432）
[正常片 512x512/240 帧]        HTTP 200 响应 2898966 字节 耗时 4.54s 本请求临时峰值 3.34 MiB VmHWM=24.3 MiB
[末帧截断变体]                  HTTP 400 响应 280 字节    耗时 4.55s 本请求临时峰值 3.26 MiB VmHWM=24.4 MiB
    截断定位：code=TRUNCATED offset=612198 chunk=fdAT#481
[拒收后同进程再请求正常片]      HTTP 200 响应 2898966 字节 耗时 4.52s 本请求临时峰值 3.34 MiB VmHWM=24.4 MiB
------------------------------------------------------------------------
采样次数 1379
单次请求临时目录峰值(全局观测) = 3.339 MiB （限制 32 MiB）
观测到最大单文件 = 2.752 MiB （RLIMIT_FSIZE 32 MiB）
采样峰值 VmRSS = 24.50 MiB
内核高水位 VmHWM = 24.42 MiB（限制 96 MiB）
请求结束后残留暂存目录数 = 0 （[]）
限额实测判定：PASS ✅（32 MiB 单文件上限下正常片 200 且帧/delay/plays 正确；
截断版下载前 400 并定位；暂存已清理；RSS 与临时占用均在预算内；拒收后同进程正常）
harness rc=0
```

另一次同构运行（port 18092）结果一致：临时峰值 3.339 MiB、最大单文件
2.752 MiB、VmHWM 24.61 MiB、残留 0、PASS。

预算构成（正常片 raw 上传形态）：`request.bin` = 614,794 B（0.586 MiB）+
`frames.zlib` = 2,885,945 B（2.752 MiB）≈ **3.34 MiB**；multipart 形态多一个
与请求体近乎等大的 `input.apng`（合计仍 ≈ 3.9 MiB 量级，远低于 32 MiB）。
RSS 距 96 MiB 上限有约 4 倍余量。

### 5.5 独立解码器交叉验证（沿用基线结论；新输出与基线字节相同）

基线开发时曾用 ffmpeg 9.0 / Pillow 13 / numpy 做独立交叉验证：ffmpeg 独立
APNG 合成器解码合法样片的 240 帧 RGBA 与本服务正向合成 `F_i` 全片最大通道差
= 2（整数混合舍入差异）；本服务输出的倒序 APNG 经 ffmpeg/Pillow 解码与落盘
帧 240/240 一致。本次重构后新输出与基线输出 `cmp` 逐字节相同，故上述
结论对当前交付同样成立。

---

## 6. 设计取舍与余量（余项）

- **磁盘换内存的方式升级为“压缩暂存 + 索引倒读”**：旧设计落 240 个原始帧
  （240 MiB 单文件），在 32 MiB `RLIMIT_FSIZE` 下必然 EFBIG；新设计每帧
  用输出同款 zlib level 6 压缩后追加到一个 `frames.zlib`（样片 2.75 MiB，
  单帧 ≤ 13.9 KiB），输出时直接复用压缩字节，既保住“正向合成一次、倒序
  直接打包”的简洁性，又让单文件与总暂存都远低于限额；像素语义与输出字节
  与旧实现完全一致（已 `cmp` 验证）。若未来输入是极端不可压缩的 512²/多帧
  人工片，`CompressedFrameStore` 的 32 MiB 预算守卫会在超限时返回
  `STORAGE_LIMIT(413)` 而不是让进程吃 EFBIG；届时可改为分片多文件/降帧/
  numpy 向量化等策略。
- **运行时零第三方依赖**：服务只用标准库，Dockerfile 不执行 pip，构建快、
  离线/弱网环境也可靠。纯 Python 合成 + 逐帧 zlib 在交付样片上端到端约
  4.5–5 s（240 帧）；极端“240 个全画布、每像素半透明 OVER”的重型片在纯
  Python 下较慢（基线微基准约 0.45 Mpx/s，63 Mpx 约 140–180 s），如需可在
  `codec.blend_over_row` 增加可选 numpy 路径（导入 numpy 后整进程
  ru_maxrss ≈ 37 MiB，仍在 96 MiB 内）并保留纯 Python 回退。
- **串行合成**：合成/压缩阶段用全局信号量串行，避免并发请求叠加 RSS/磁盘；
  输出打包阶段缓冲很小。未做高并发压测（题目指标针对单样片、两份样片各一次）。
- **输入契约严格**：非 512/RGBA8/非隔行的文件返回 `UNSUPPORTED_FORMAT`，
  不做隐式转码（题目明确输入范围）；普通无 `acTL` 的静态 PNG 会按单帧
  （默认图像=首帧）处理并输出单帧 APNG，属于额外容错。
- **本开发环境无 Docker 运行时**：沙箱内没有 `docker`/`docker-compose` CLI，
  也没有 `/var/run/docker.sock`（仅有一个无关的 `docker-entrypoint.sh`
  脚本），因此未能在此处实际执行 `docker compose build/up`。已完成：
  ① `docker-compose.yml` 结构与 `ulimits.fsize` 配置的解析核对；
  ② 用与 Docker 完全相同的内核机制（`RLIMIT_FSIZE`，脚本 `preexec_fn`
  `setrlimit` 与 `ulimit -f 32768` 两种方式）完成全部 HTTP/CLI/指标实测；
  ③ Dockerfile 指令、COPY 上下文与 `.dockerignore` 路径核对（构建所需
  `apng_reverse/ samples/ examples/ tests/ README.md requirements.txt`
  均在上下文中且未被忽略）。请在具备 Docker 的评测环境执行
  `docker compose up --build -d && bash examples/api_examples.sh` 做最终
  容器验收——Compose 已内置 32 MiB 限额，预期与第 5 节本机实测一致
  （healthz 回显 33554432、正常片 200、截断 400 offset=612198）。
- 按惯例未自动 `git commit`；全部交付改动位于 `/workspace` 工作区
  （样片为已生成的二进制文件，`samples/make_samples.py` 可随时重建）。

## 7. 一键复现实验

```bash
# 单元 + HTTP 自测（18 项；不加限额时 raw 兼容入口会写大文件，属正常）
python3 -m unittest discover -s tests -p 'test_*.py' -v
python3 -W error::ResourceWarning -m unittest discover -s tests -p 'test_*.py'

# 限额 + 临时盘峰值 + RSS 实测（脚本自行给服务子进程设置 32 MiB RLIMIT_FSIZE）
python3 tests/measure_memory.py 18092

# 限额下完整 curl 示例（先在另一个终端起限额服务，或用 Docker Compose）
( ulimit -f 32768; python3 -m apng_reverse.server --host 0.0.0.0 --port 8080 ) &
BASE=http://127.0.0.1:8080 bash examples/api_examples.sh

# 正常片 CLI 转换并核对字节（输出应与历史基线同为 2898966 字节）
( ulimit -f 32768; python3 -m apng_reverse.cli \
    samples/sample_512x512_240.apng /tmp/reversed.apng )

# 坏片定位（退出码 2，stderr 打印 code/offset/chunk）
for f in samples/sample_512x512_240_truncated.apng samples/bad/*.apng; do
  python3 -m apng_reverse.cli "$f" /tmp/x.apng || true
done

# Docker 全链路（评测环境）
docker compose up --build -d
curl -s http://127.0.0.1:8080/healthz
bash examples/api_examples.sh
docker compose down
```
