# 变更日志

本文件记录项目的版本演进。协议语义相关变更必须同时修改 `docs/` 与测试。

## v0.5.0（当前版本）

### 修复

- **发送窗口从未填满**：每轮循环只把一条记录放进发送队列，发送方永远只有一个报文在途，滑动窗口、`cwnd` 增长和延迟 ACK 的分组全部失效。改为按 `min(peer_rwnd, window_packets × MSS)` 预填队列后，理想链路吞吐量 8.4 MB/s → 17.5 MB/s，5% 丢包 SR 59 KB/s → 167 KB/s，SR 终于体现出优于 GBN 的理论优势。

### 新增

- **延迟 ACK**：`timer.ack_delay_ms` 之前只被读取和校验，没有任何代码使用。现在按「最多延迟 N 毫秒或两个按序报文」工作，乱序/重复数据、接收窗口归零和 `ack_delay_ms=0` 时立即确认；截止时间参与事件循环调度，`linger` 前会冲刷挂起的 ACK。校验要求 `ack_delay_ms < min_rto_ms`。
- **`configs/delayed-ack.json`**：40 ms 延迟 ACK 的对比配置。
- **测试**：`test_delayed_ack.py`（策略单测 + 端到端传输），测试总数 86 → 92。

## v0.4.1


### 新增

- **按场景统计**：`summarize_results.py --aggregate` 输出 `runs/successes/goodput_mean/median/stdev` 等，直接对应报告的三次重复表格。
- **同时关闭用例**：补上 `I-CLOSE-02`，`docs/testing.md` 验收表的每一行现在都有自动化证据。

### 修复

- `--cc none` 时不再把接收缓存容量当作 `cwnd` 上报（`cwnd_min/max` 留空，曲线写 0）。
- 双向运行产生的 `*-window-receive.csv` 之前不会生成图，绘图脚本已匹配该文件名。

## v0.4.0


### 新增

- **窗口时间序列**：`TransferMetrics` 以 10 ms 间隔采样 `cwnd`/`rwnd`/在途字节，限 4000 点，`--trace` 输出 CSV；`run_scenario.py` 为每次运行自动开启。
- **接收端窗口采样**：接收方向也记录 `rwnd`，报告可以画出接收窗口随时间的变化。
- **SVG 曲线**：`scripts/plot_windows.py` 不依赖第三方库，把每份 CSV 渲染成一张可直接嵌入 PDF 的图。

### 变更

- `summary()` 增加 `window_samples` 字段。
- `.gitignore` 用 `.tmp*/` 覆盖所有临时实验目录。

## v0.3.0


### 新增

- **慢消费者与流量控制实验**：`transport.consumer_delay_ms`（CLI `--read-delay-ms`）把已交付记录暂存在 backlog 中，使接收窗口真实收缩到 0 再恢复；`configs/slow-consumer.json` 与 `T7-slow-consumer` 场景补上了原先缺失的流量控制实验。
- **窗口更新 ACK**：窗口从 0 恢复或增长超过两个 MSS 时主动发送 ACK，发送方不必等 1 s 的零窗口探测。
- **FIN 到达时强制排空 backlog**：对端已发 FIN 时不再等待模拟的消费延迟，避免误报「peer closed before sending the whole file」。
- **窗口时间序列与曲线**：`--trace` 输出 `elapsed_ms,cwnd_bytes,rwnd_bytes,flight_bytes` CSV，`scripts/plot_windows.py` 渲染为无第三方依赖的 SVG，补上了报告要求的 `cwnd`—时间曲线。
- **测试**：新增 `tests/integration/test_flow_control.py`（慢消费者窗口收缩、零窗口 PROBE、FIN 丢失重传、非法延迟拒绝）与 CLI 参数校验用例，测试总数 72 → 86。

### 变更

- `transfer()` 与 `TransferSession` 接受 `consumer_delay_ms` 覆盖配置值。
- `docs/algorithms.md` 的流量控制一节改为描述真实实现（backlog 记账、窗口更新阈值）。
- `docs/testing.md` 的验收表把 `I-CLOSE-01`、`I-FLOW-01`、`I-FLOW-02` 标记为已有自动化证据。

## v0.2.0

### 新增

- **双工传输引擎** `src/rudp/file_transfer.py`：单一事件循环同时驱动发送与接收，支持「双向同时传输」，ACK 可捎带在 DATA 报头。
- **握手选项协商** `src/rudp/options.py`：TLV 编码 `max_payload / receive_buffer / arq_mode / cc_mode / sack_bits / window_packets`，ARQ 模式不一致时回 RST 并失败，不静默降级。
- **RTT/RTO 估计** `src/rudp/rto.py`：RFC 6298 平滑、Karn 算法、指数退避、上下界钳制。
- **指标系统** `src/rudp/metrics.py`：吞吐量、重传、超时、重复/乱序、`cwnd`/`rwnd`、RTT 统计，输出 JSON。
- **GBN 接收端** `GoBackNReceiver`：显式实现「乱序丢弃、只交付 `rcv_nxt`」并统计重复/乱序。
- **SR 接收端字节记账** `buffered_bytes`，为接收窗口通告提供真实占用。
- **快速重传接口** `fast_retransmit()`（GBN/SR），并加「同一 ACK 签名只触发一次」门控。
- **乱序故障注入**：扣留—释放式实现 `reorder_rate`，同步、无额外线程。
- **linger 收尾阶段**：文件交付后继续应答重传并等待 FIN，修复末包 ACK 丢失导致的假失败。
- **实验脚本**：`scripts/run_scenario.py`、`run_matrix.py`、`summarize_results.py`。
- **场景配置**：`configs/reorder-10pct.json`、`configs/high-delay.json`，`configs/matrix.json` 扩展为 9 场景 × 3 次。
- **测试**：新增选项、RTO、指标、乱序注入、GBN 接收端、SR 记账、文件重组、CLI 端到端、丢包/ACK 丢失/乱序恢复、空文件、同时双向等用例，测试总数 34 → 72。
- **文档**：新增 `README.md`、`CHANGELOG.md`。

### 变更

- `--mode gbn` / `--mode sr` 由「明确报错」改为真正接入 UDP 发送路径（此前只有停等在 socket 上可用）。
- CLI `--input` 与 `--output` 同时给出时执行双向同时传输，不再是顺序两段式。
- 配置读取改用 `utf-8-sig`，兼容 Windows 编辑器写入的 BOM。
- 新增可选配置项 `timer.linger_ms`（默认 1500 ms）。
- `pyproject.toml` 增加 `rudp-endpoint` 控制台入口、readme、分类信息。
- CI 从自建 runner 改为 `ubuntu-latest`，新增配置校验、场景冒烟、汇总与安装后入口检查。

### 修复

- 末包 ACK 丢失导致「已收到文件却报超时」。
- 同一轮定时器内多个超时重复减窗，导致 SR 在突发丢包后 `cwnd` 塌陷。
- `reorder_rate` 配置项此前未实现。
- 乱序注入扣留的报文可能滞留到基准定时器到期，使每个发送窗口的末包都等到 RTO：现在 socket 一空闲就释放扣留报文，10% 乱序场景从 10.5 s 降到 1.7 s，且观察到的乱序包从 10 个增加到 47 个。
- 配置文件带 BOM 时 `json.loads` 报错。
- 停止等待在双工场景下独占 socket，阻塞反向数据接收。

### 兼容性

- 线上报文格式（44 字节头部、flags、序号/ACK 语义、应用记录头）**未改变**，v0.1 端点仍可解析 v0.2 报文。
- 握手新增 TLV Payload；对端 Payload 为空时按默认参数处理，保持向后兼容。
- 配置新增可选字段 `timer.linger_ms`，旧配置文件无需修改即可运行。

## v0.1.0

- 报文编解码、CRC32、序号回绕运算。
- 三次握手与关闭。
- 停等协议、GBN/SR 纯状态机（未接入 socket）。
- 流量控制记账、Tahoe/Reno 拥塞控制状态机。
- 五种故障注入。
- 文档骨架与 CI。
