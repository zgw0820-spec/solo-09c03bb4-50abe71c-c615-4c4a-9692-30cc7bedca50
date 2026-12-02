# MPTCP 双专线发送端演练（FastAPI）

网管核对“双专线传制品、断一路后哪些字节换路补发”的演练页。应用级模拟
MPTCP 发送端的两级确认与换路补发，**不是内核 MPTCP**，但完整呈现题目要求
的确认、窗口、回收与补发语义。

页面提供两种模式（页头切换，切换即开新一轮）：

- **两级确认模式（legacy，默认）**：原有模型——DATA_ACK 手填，发送只受
  各路自己的 8 KiB TCP 窗口约束，含断流/重连/补发全流程。
- **接收窗模式（rwnd，本次新增）**：每轮从空状态开始、两路保持在线。
  两路新发段都不能越过**同一个**接收窗右沿（右沿 = 下一待读 DSN + 8 KiB），
  各路同时仍受自己的 TCP 窗口限制；网页点选已发段模拟乱序/重复到达，
  接收端按收齐的连续前缀**自动回报 DATA_ACK**（代替手填）；TCP ACK 仍由
  网管提交，两种确认都不移动右沿；填字节数试读、遇缺口即停并显示实际
  读出区间，读出多少放开多少额度并立即续发。也可直接打开
  `http://localhost:8000/?mode=rwnd` 进入该模式的全新一轮。

## 一、模型与两级确认

| 层级 | 确认 | 作用 |
|------|------|------|
| 子流级 | 各子流自己的 **TCP ACK**（累积，独立 TCP 序号空间） | 只释放**该子流自己**的发送窗口，推进 `snd_una` |
| 连接级 | **DATA_ACK**（累积，按数据序号 DSN） | 表示对端在 MPTCP 层收齐数据 |

**正文（payload）字节回收条件（两级都满足）**：
某 DSN 区间收到覆盖它的 DATA_ACK，并且**所有发过该字节、当前在线**的子流
都已在 TCP 层确认过，才能从 32 KiB 正文缓存中回收。只有 DATA_ACK、或只有
TCP ACK，都不会回收。

**断流补发**：断开某路时，把该路“已发送但尚未获 DATA_ACK”的 DSN 区间
交给另一路补发——

- 数据序号 **DSN 沿用原值**（对端按 DSN 去重/重组）；
- TCP 序号与发送窗口**用补发路自己的**；
- 补发复用原 payload 字节（引用计数，不复制数据），缓存余量不被额外占用；
- 补发路窗口不足时先进入补发队列，待其 TCP ACK 腾出窗口后自动发出。

## 二、目录结构

```
app/
  engine.py            # MPTCP 发送端模拟引擎（两级确认/窗口/补发/回收 + 接收窗模式）
  main.py              # FastAPI 路由
  static/index.html    # 单页演练界面（原生 HTML/JS，无构建步骤）
tests/test_drill.py         # 7 个端到端测试（TestClient，含交错 ACK 断线补发）
tests/test_recv_window.py   # 9 个接收窗模式测试（停发/乱序到达/自动 ACK/试读续发）
scripts/demo_http.py          # 仅用标准库、对真实 HTTP 服务跑的两级确认演练
scripts/demo_recv_window.py   # 仅用标准库、对真实 HTTP 服务跑的接收窗演练
Dockerfile
docker-compose.yml
requirements.txt
run.sh                 # 无 Docker 时的本地启动脚本
```

## 三、启动

### Docker Compose（推荐交付方式）

```bash
docker compose up --build
# 浏览器打开 http://localhost:8000
```

### 本地直接运行（无 Docker 环境）

```bash
./run.sh                 # 自动建 .venv、装依赖、起 uvicorn
# 或手动：
python3 -m venv .venv
.venv/bin/python /tmp/get-pip.py    # 若系统 venv 缺 ensurepip
.venv/bin/pip install -r requirements.txt
.venv/bin/uvicorn app.main:app --host 0.0.0.0 --port 8000
```

## 四、HTTP 接口

| 方法 | 路径 | 说明 |
|------|------|------|
| GET  | `/api/state` | 全量状态（`mode`、`receiver` 接收窗状态、缓存、两路窗口/区间/段表、事件流） |
| POST | `/api/write` | `{"size": 2048}` 分段写入制品，自动调度发送 |
| POST | `/api/subflow/{A|B}/disconnect` | 断开一路，在途未确认区间移交补发 |
| POST | `/api/subflow/{A|B}/reconnect` | 重连，新代次、新 TCP ISS、窗口重置 |
| POST | `/api/subflow/{A|B}/tcp-ack` | `{"ack_no": n}` 子流级累积 TCP ACK（两种模式都由网管手工提交） |
| POST | `/api/data-ack` | `{"ack_dsn": n}` 连接级累积 DATA_ACK（**仅 legacy 模式**；rwnd 模式返回 400） |
| POST | `/api/recv/arrive` | `{"segment_id": 12}` 点选已发段模拟到达接收端；重复点选计为重复到达（仅 rwnd） |
| POST | `/api/recv/read` | `{"size": 4096}` 试读：从 `read_nxt` 取连续已到数据、遇缺口即停，推进右沿并立即续发（仅 rwnd） |
| POST | `/api/reset` | 重置演练；可选 body `{"mode": "legacy"|"rwnd"}`，不带 body 默认 legacy |

## 五、页面展示内容

- 页头模式切换：**两级确认模式** / **接收窗模式**（切换即 `POST /api/reset`
  开新一轮；`/?mode=rwnd` 深链直接进入接收窗新一轮）；
- 连接级：`write_nxt`、`DATA_ACK`（rwnd 下标注“接收端自动”）、
  `reclaim_base`、缓存已用/余量（32 KiB）、待发区间、补发队列；
- 每路子流：在线状态/代次、累计 TCP ACK 字节、累计发送、代发补发字节、
  `snd_una`/`send_nxt`、窗口占用与余量、本路在途 DSN 区间、每段的
  DSN 区间 / TCP 序号区间 / 原始或补发标记 / 确认状态；rwnd 下段表
  每行多出“模拟到达 / 再次到达（重复）”按钮；
- **接收窗面板（rwnd）**：`read_nxt`、接收窗大小、**接收窗右沿
  `rwnd_right`（= read_nxt + 8 KiB，高亮）**、自动 DATA_ACK、点选到达/
  重复计数、试读次数/累计读出、重组缓存已到未读区间、最近一次试读的
  请求量与**实际读出区间**（缺口时黄色提示）；下方是同尺 DSN 轨道：
  琥珀色虚线区为共享接收窗、蓝/黄竖线为 read_nxt 与右沿，A/B 两条
  车道上每个已发段都是可点块（虚线斜纹=已发未达，绿色✓=已到达，
  再点同一块即模拟重复到达），绿色块为接收重组缓存；
- 事件流：写入、发送、补发、TCP ACK、自动 DATA_ACK、到达/重复到达、
  试读、回收、断流、重连、重置全程留痕。

## 六、接收窗模式语义与推荐演练脚本

模型要点（`app/engine.py` 中 `ReceiverWindow` 与 `_pump_locked` 的
rwnd 预算）：

1. 每轮 `reset({"mode":"rwnd"})`：`read_nxt = INITIAL_DSN = 4000`，
   `RECV_WIN = 8 KiB`，故右沿初始为 **12192**；A/B 均在线、无任何历史。
2. 调度时每段预算 = `min(本路 TCP 窗口余量, MSS=2048, rwnd_right - 队首 DSN)`。
   即**两路共用同一 DSN 右沿**，且各自再受 8 KiB TCP 窗口约束；
   legacy 模式不加右沿约束，行为与旧版完全一致。
3. 点选段 → `POST /api/recv/arrive {"segment_id": id}`：把该段 DSN
   区间并入接收端 `received`（曾经收到并集，用于重复判定）与 `arrived`
   （当前重组缓存）；随后从 `data_ack_point` 沿连续前缀扫描，自动推进
   `DATA_ACK`。乱序点选会留下缺口，前缀不推进；对已收到区间的段再次
   点选记为 `duplicate_count`，去重且不改任何点。
4. 试读 → `POST /api/recv/read {"size": n}`：从 `read_nxt` 在 `arrived`
   中取连续字节，最多 n；遇第一个缺口（或已到区间耗尽）即停，返回
   `last_read.ranges`（始终是从 read_nxt 起的单个连续区间）。读出的
   字节从重组缓存扣除、`read_nxt` 前进 k，右沿随之右移 k，并立即
   `_pump_locked()` 续发。
5. TCP ACK 走原有 `/api/subflow/{A|B}/tcp-ack`，只推进本路 `snd_una`、
   释放本路 TCP 窗口；自动 DATA_ACK 与 TCP ACK 都不写 `read_nxt`，
   因此**两种确认都不移动接收窗右沿**。发送端 32 KiB 正文缓存仍按
   原有“DATA_ACK + 所有在线发送路 TCP 确认”两级条件回收。

推荐在页面上的核对序列（即 `scripts/demo_recv_window.py` 的脚本）：

| 步骤 | 操作 | 预期 |
|------|------|------|
| 1 | 切到接收窗模式，连写 8 段 × 2 KiB（16 KiB） | 仅 DSN `[4000,12192)` 内 4 段发出（A/B 各 2 段、各 4 KiB）；两路 TCP 窗口各余 4 KiB；pending `[[12192,20384)]`；右沿 12192 —— **TCP 有余量仍停发** |
| 2 | 轨道上按 `[8096,10144)`→`[10144,12192)`→再点后者（重复）→`[6048,8096)`→`[4000,6048)` | 缺口期间自动 DATA_ACK 停在 4000；最后一段补齐后自动 DATA_ACK=12192；重复计数 1；右沿仍 12192 |
| 3 | 试读 4096 B | 实际读出 `[4000,8096)`；read_nxt=8096、右沿=16288；立即续发 `[12192,14240)`(A)、`[14240,16288)`(B)，共 6 段，pending `[[16288,20384)]` |
| 4 | 再试读 8192 B | `[8096,12192)` 之后新段未达，**遇缺口只读出 4096 B**，实际区间 `[8096,12192)`；read_nxt=12192、右沿=20384；剩余 `[16288,18336)`(A)、`[18336,20384)`(B) 立即发完，pending 清空，两路 TCP 窗口均占满 |
| 5 | 点选新 4 段到达 | 自动 DATA_ACK 推进到 20384；右沿不变 |
| 6 | 网管对 A/B 分别 TCP ACK 到各自 send_nxt | 两级确认齐备，32 KiB 正文缓存全部回收（used=0） |

## 七、测试与实测结果

```bash
.venv/bin/python tests/test_drill.py          # 原 7 个端到端测试（直接运行）
.venv/bin/python tests/test_recv_window.py   # 新增 9 个接收窗测试
.venv/bin/python -m pytest tests/ -q          # 全部 16 个
.venv/bin/python -I scripts/demo_http.py          # 对已启动服务跑两级确认演练
.venv/bin/python -I scripts/demo_recv_window.py    # 对已启动服务跑接收窗演练
```

本次改动后的自测结果（在交付环境内实测）：

- `pytest tests/ -q`：**16 passed**（原 7 个全绿 + 新增 9 个）；两个测试
  文件用 `python tests/...` 直接运行均 `OK`。
- 用 `.venv/bin/uvicorn app.main:app --host 127.0.0.1 --port 8000` 起真实
  服务后：`scripts/demo_recv_window.py` 全部断言通过，输出与上表数字逐行
  一致（停发时两路 `tcp_win_avail=4096`、右沿 12192；乱序/重复后自动
  ACK=12192；两次试读实际区间 `[4000,8096)`、`[8096,12192)` 与续发
  段数 4→6→8；最终 TCP ACK 后 `buffer.used=0`）。
- 原 `scripts/demo_http.py` 对同一服务回归通过（`/api/reset` 不带 body
  默认 legacy，断线补发/两级回收断言全过）。
- 页面脚本用 Node `--check` 做语法校验通过；另用 jsdom 加载真实
  `index.html` 并把 `fetch` 指向上述真实服务，模拟深链进入、8 次写入、
  轨道块真实点击（乱序+重复）、试读按钮点击、段表按钮点击、模式页签
  切换，**30/30 项 DOM 接线检查通过**（右沿文本、块数量、横幅区间、
  计数、面板显隐、新一轮清空均符合预期）。
- `docker-compose.yml` 已通过 YAML 解析校验，healthcheck 仍指向
  `/api/state`；新功能只使用 requirements 中已有的
  fastapi/pydantic/uvicorn，**未新增依赖**，`Dockerfile` 复制整个
  `app/` 目录即包含新代码。

## 八、关键参数（`app/engine.py`）：正文缓存上限 `BUFFER_LIMIT=32 KiB`、
段大小 `DEFAULT_MSS=2048`、每路 TCP 窗口 `DEFAULT_WIN=8 KiB`、
接收窗 `RECV_WIN=8 KiB`（右沿 = `read_nxt + RECV_WIN`）、
初始 DSN `4000`、A/B 两路 TCP 初始序号 `1000/2000`。
