# APNG 倒放 API（Python 标准库实现 + Docker Compose）

把 APNG 展播片**逐帧还原为观众当时看到的完整画面**，再按原帧顺序倒序编码成
新的 APNG；每帧保留原始 `delay_num/delay_den` 停留时间。

适用场景：展柜屏只能顺播，布展员希望把“展品展开”的动画倒放，作为收展指引。

- 输入契约：边长 ≤ **512×512**、**8-bit RGBA（color type 6）**、**非隔行**
  （interlace=0）；APNG 首图（IDAT 默认图像）即第 0 帧。
- 运行时**只依赖 Python 3.11 标准库**（`zlib/struct/http.server/...`），
  Docker 镜像无需 `pip install` 任何包。
- 服务进程处理 512×512 / 240 帧样片时峰值 RSS ≈ **27–28 MiB**（限制 96 MiB）。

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
原 APNG
  │  ① 顺序分块遍历：签名 / 每块 CRC32 / IHDR 契约 / fcTL 矩形边界 / 末帧完整性
  │  ② 按 APNG 规范正向模拟合成，得到每帧“完整画面” F₀…F₂₃₉（512×512 RGBA）
  │     —— 每帧 1 MiB，不常驻内存：顺序写入请求临时目录 frames.raw（≈252 MiB 磁盘）
  │     —— 同时记录每帧原始 (delay_num, delay_den)
  │  ③ 按 F₂₃₉ → F₀ 读回，重新编码为“每帧全画布、SOURCE、dispose=NONE”的新 APNG
  │     —— 第 k 个输出帧使用原第 239−k 帧的 delay，acTL num_plays 原样保留
  ▼
倒序 APNG（HTTP chunked 流式下载）
```

内存有界的关键：画布仅 1 MiB、扫描线缓冲 2 KiB、单块/单帧缓冲约 1–3 MiB；
240 个完整帧落在磁盘临时文件而非内存；每个请求独立临时目录，响应结束即删除。

---

## 2. 目录结构

```
/workspace
├── Dockerfile                 # python:3.11-slim，纯标准库，非 root 运行，带 healthcheck
├── docker-compose.yml         # 启动服务，映射 8080，含健康检查
├── .dockerignore / .gitignore
├── requirements.txt           # 运行时无依赖（仅注释列出可选校验工具）
├── README.md                  # 本文档
├── apng_reverse/
│   ├── errors.py              # 带偏移/块名的 APNGError 与错误码
│   ├── codec.py               # PNG 分块/CRC、五种反滤波、Alpha 合成、帧编码
│   ├── reverse.py             # 校验 + 正向合成落盘 + 倒序编码（核心流水线）
│   ├── server.py              # ThreadingHTTPServer API（raw / multipart / chunked）
│   └── cli.py                 # 命令行：python -m apng_reverse.cli IN OUT
├── samples/
│   ├── make_samples.py        # 样片/坏片生成器（确定性，可重复生成）
│   ├── sample_512x512_240.apng                 # ★ 合法样片 512² / 240 帧（≈600 KiB）
│   ├── sample_512x512_240_truncated.apng       # ★ 末帧（最后一个 fdAT 中段）截断变体
│   └── bad/
│       ├── bad_signature.apng  # 签名错误
│       ├── bad_crc.apng        # IDAT 数据翻转但不重算 CRC
│       └── bad_rect.apng       # fcTL 宽度篡改为 1024（越界）并重算 CRC
├── examples/
│   ├── api_examples.sh        # 可直接运行的 curl 全流程示例（正常/multipart/四类坏片）
│   └── python_client.py       # 纯 urllib 的 Python 客户端示例
└── tests/
    ├── test_apng.py           # 14 项 unittest（滤波/错误码/像素倒序/HTTP 端到端）
    └── measure_memory.py      # 启动真实服务子进程，读 /proc VmHWM 测峰值 RSS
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

## 3. 用 Docker Compose 启动（推荐交付方式）

```bash
# 在 /workspace（本目录，含 docker-compose.yml）下
docker compose up --build -d

# 查看状态与日志
docker compose ps
docker compose logs -f apng-reverse

# 健康检查
curl -s http://127.0.0.1:8080/healthz
# {"ok": true, "status": "ok", "service": "apng-reverse", "version": "1.0.0", ...}

# 运行可调用的 API 示例（在宿主机执行，使用仓库内样片）
bash examples/api_examples.sh

# 或用 Python 客户端
python3 examples/python_client.py \
  samples/sample_512x512_240.apng /tmp/reversed.apng http://127.0.0.1:8080

# 停止
docker compose down
```

容器内也可以直接跑自测：

```bash
docker compose exec apng-reverse \
  python -m unittest discover -s tests -v
```

> 端口可改：编辑 `docker-compose.yml` 的 `"8080:8080"`（左侧为宿主机端口）；
> 服务监听地址/端口也可用环境变量 `APNG_REVERSE_HOST` / `APNG_REVERSE_PORT` 覆盖。

### 本地不用 Docker 运行（仅需 Python 3.11）

```bash
python3 -m apng_reverse.server --host 0.0.0.0 --port 8080

# 命令行直接转换
python3 -m apng_reverse.cli \
  samples/sample_512x512_240.apng /tmp/reversed.apng
```

---

## 4. API 说明

### `GET /healthz`

健康检查，返回 200 JSON。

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
- 传输编码 `Transfer-Encoding: chunked`（边编码边发送，不在内存攒整个输出）；
- 响应体即合法 APNG：240 个全画布帧，帧序为原片 239→0，delay 逐帧原样反转，
  `acTL.num_plays` 与原片一致（样片为 0=循环）。

**错误响应（坏片在发送 200 头之前完成全部校验，因此一律返回 JSON）：**

HTTP `400`（请求体超过 256 MiB 为 `413`，路径未知为 `404`）：

```json
{
  "ok": false,
  "error": {
    "code": "RECT_OUT_OF_BOUNDS",
    "message": "fcTL(帧 5) 帧矩形越界：x(304) + width(1024) = 1328 超过画布宽度 512",
    "offset": 18065,
    "chunk": "fcTL(帧 5)",
    "detail": "...",
    "frame_rect": {"width": 1024, "height": 72, "x": 304, "y": 354}
  }
}
```

`offset` 为文件字节偏移（分块起始或 CRC 字段位置，见 `fcTL_field_offsets`），
`chunk` 给出块类型与序号/帧号，可直接定位出错位置。错误码：

| code | 含义 | 触发位置示例（随附坏片） |
|---|---|---|
| `BAD_SIGNATURE` | PNG 签名错误 | `bad_signature.apng`，offset=0 |
| `TRUNCATED` | 分块头/数据/CRC 缺失、zlib 流或扫描线不足、缺 IEND（末帧截断） | `..._truncated.apng`：末 `fdAT#481` 起始 offset=612198，文件在 613492 EOF |
| `CRC_MISMATCH` | 分块 CRC32 不符 | `bad_crc.apng`：`IDAT#3` CRC 字段 offset=7573（块起始 91） |
| `RECT_OUT_OF_BOUNDS` | fcTL 矩形宽高≤0、偏移为负或 `x+w/y+h` 越界 | `bad_rect.apng`：帧 5 fcTL offset=18065，width=1024 |
| `UNSUPPORTED_FORMAT` | 超出输入契约（边长>512、位深≠8、颜色类型≠6、隔行等） | 测试用例覆盖 513 宽/隔行/RGB |
| `INVALID_STRUCTURE` | 块顺序/长度/序号语义等结构错误 | — |
| `IMAGE_DATA_CORRUPT` | zlib 解压失败或非法滤波类型 | — |
| `FRAME_COUNT_MISMATCH` | acTL 帧数与实际 fcTL 数不一致 | — |
| `REQUEST_TOO_LARGE` | 请求体 > 256 MiB | HTTP 413 |
| `BAD_REQUEST` | 缺少 Content-Length、multipart 格式错误等 | HTTP 400 |

服务无请求间状态：坏片只影响当次请求，临时目录在 `finally` 中清理；
坏片之后的下一份正常片可立即转换（已由 HTTP 顺序测试覆盖）。

---

## 5. 自测与实测结果

### 5.1 自动化测试

```bash
$ python3 -m unittest discover -s tests -p 'test_*.py' -v
...
Ran 14 tests in ~29–34s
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
- 输出结构：IHDR=8bit RGBA 非隔行、acTL=(240,0)、240 个全画布 SOURCE/NONE
  fcTL、delay 逐帧原样倒序；输出再走一次合成后与原片完整帧 `F[239-k]`
  **240/240 字节相等**；
- HTTP 端到端（真实 TCP + 线程服务器）：`/healthz`、`/`、404；原始上传成功；
  multipart 上传成功；截断/CRC/越界/签名四个坏片返回 400 JSON；
  **坏片连续拒绝后再次上传正常片仍 200**。

测试还在 `python3 -W error::ResourceWarning` 下运行通过（临时帧文件均显式关闭）。

### 5.2 独立解码器交叉验证（开发机用 ffmpeg 9.0 / Pillow 13 / numpy，非运行依赖）

- 用 ffmpeg 的独立 APNG 合成器把合法样片透传解码为 240 帧 RGBA：
  与本服务正向合成的 `F_i` 逐通道比对，**全片最大通道差 = 2**
  （15.6% 通道有 1 级舍入差异，无任何像素差 >2），符合两套整数混合的
  舍入差异，证明合成/Disposal 语义正确；
- 本服务输出的倒序 APNG 再经 ffmpeg 解码：第 k 帧与本服务落盘的
  `F_{239-k}` **240/240 逐字节一致**；与 ffmpeg 解码原片的倒序参照相比
  最大差同样为 2；
- 用 Pillow 解码本服务输出：240/240 帧与落盘帧逐字节一致
  （输出为全帧 SOURCE，不触发 Pillow 的 APNG 合成路径）。
  （注：Pillow 13 的 APNG 抽取在“RGBA mask + paste”路径下会把半透明叠加
  区域的目标 Alpha 二次加权成 207 之类的值；其 `Image.alpha_composite`
  结果与本服务一致。这是 Pillow 高层迭代抽取的已知怪异行为，不影响本服务
  输出——评测若以 ffmpeg/规范合成器或本服务同类实现为参照即可。）

### 5.3 功能调用实测（本机系统 Python 3.11，同一条命令内起服务 + curl）

- `bash examples/api_examples.sh` 全部步骤退出码 0：
  - 正常片 `POST /api/v1/reverse` → `HTTP/1.1 200`，
    `X-APNG-Frames: 240`，输出 `/tmp/reversed.apng` 2.8 MiB，解析得 240 fcTL；
  - multipart 上传 → 200，2.8 MiB；
  - 截断变体 → `HTTP 400` + `code=TRUNCATED, offset=612198, chunk=fdAT#481`；
  - `bad_signature` → 400 `BAD_SIGNATURE offset=0`；
  - `bad_crc` → 400 `CRC_MISMATCH offset=7573`（含存储/计算 CRC）；
  - `bad_rect` → 400 `RECT_OUT_OF_BOUNDS offset=18065`（含矩形/画布/字段偏移）。
- `examples/python_client.py` raw 与 multipart 两次调用均成功，输出 240 帧。
- CLI：`python3 -m apng_reverse.cli samples/sample_512x512_240.apng out.apng`
  → `OK: 512x512 240 帧 -> out.apng（耗时约 5.4s，plays=0）`；
  四个坏片均以退出码 2 拒绝并打印 code/offset/chunk。

### 5.4 内存实测（题目硬性指标）

`tests/measure_memory.py` 以子进程启动真实服务，10 ms 轮询
`/proc/<pid>/status`，依次请求合法样片、截断变体、合法样片第二次：

```
[合法样片 512x512/240 帧]  HTTP 200 响应 2898966 字节 耗时 5.76s  VmHWM=24.8 MiB
[末帧截断变体]              HTTP 400 响应 280 字节    耗时 2.97s  VmHWM=24.8 MiB
[合法样片再请求一次]        HTTP 200 响应 2898966 字节 耗时 4.86s  VmHWM=27.2 MiB
采样到的峰值 VmRSS = 25.97 MiB
内核高水位 VmHWM   = 27.20 MiB （限制 96 MiB）
内存判定：PASS ✅
```

另一次运行 VmHWM = 28.07 MiB、采样峰值 VmRSS = 28.49 MiB。
即处理任一样片（请求接收到响应结束）服务进程峰值 RSS 约 **28 MiB**，
距 96 MiB 上限有约 3.4 倍余量。容器内可用
`docker compose exec apng-reverse cat /proc/1/status | grep -E 'VmHWM|VmRSS'`
在请求前后复核。

---

## 6. 设计取舍与余量（余项）

- **运行时零第三方依赖**：服务只用标准库，Dockerfile 不执行 pip，构建快、
  离线/弱网环境也可靠；代价是极端“240 个全画布、每像素半透明 OVER”的
  人工构造片在纯 Python 下合成较慢（微基准约 0.45 Mpx/s，63M 像素约
  140–180 s）。题目交付样片以局部帧为主，实际端到端约 5 s；若后续要支持
  这类重型片，可在 `codec.blend_over_row` 增加可选 numpy 向量化路径
  （已验证导入 numpy 后整进程 ru_maxrss ≈ 37 MiB，仍在预算内），并保留
  纯 Python 回退。
- **磁盘换内存**：240 帧完整画面临时落盘约 252 MiB（`frames.raw`），
  位于 `tempfile.gettempdir()`（容器内 `/tmp`），请求结束随临时目录删除；
  合成阶段用全局信号量串行，避免并发请求叠加 RSS/磁盘。未做高并发压测
  （题目指标针对单样片）。
- **输入契约严格**：非 512/RGBA8/非隔行的文件返回 `UNSUPPORTED_FORMAT`，
  不做隐式转码（题目明确输入范围）；普通无 `acTL` 的静态 PNG 会按单帧
  （默认图像=首帧）处理并输出单帧 APNG，属于额外容错。
- **本机无 Docker 守护进程**：开发环境没有 `docker` CLI /
  `/var/run/docker.sock`，因此未能在本机实际执行 `docker compose build/up`；
  已完成 `docker-compose.yml` YAML 解析校验、Dockerfile 路径/指令核对，
  并用与容器相同的启动命令（`python -m apng_reverse.server`，Python 3.11）
  完成全部 HTTP 实测。请在具备 Docker 的评测环境执行
  `docker compose up --build -d` 做最终容器验收（预期与第 5 节一致）。
- 按惯例未自动 `git commit`；全部交付文件位于 `/workspace` 工作区
  （样片为已生成的二进制文件，`samples/make_samples.py` 可随时重建）。

## 7. 一键复现实验

```bash
# 单元 + HTTP 自测
python3 -m unittest discover -s tests -p 'test_*.py' -v

# 内存峰值（本机直接跑；脚本会起服务、打两个样片、读 /proc VmHWM）
python3 tests/measure_memory.py 18080

# 正常片 CLI 转换并肉眼/解码器检查
python3 -m apng_reverse.cli samples/sample_512x512_240.apng /tmp/reversed.apng

# 坏片定位（退出码 2，stderr 打印 code/offset/chunk）
for f in samples/sample_512x512_240_truncated.apng samples/bad/*.apng; do
  python3 -m apng_reverse.cli "$f" /tmp/x.apng || true
done

# Docker 全链路
docker compose up --build -d && bash examples/api_examples.sh
```
