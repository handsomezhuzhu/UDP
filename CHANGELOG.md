# 变更日志

本文件记录项目的版本演进。协议语义相关变更必须同时修改 `docs/` 与测试。

## v0.7.0（当前版本）

### 新增

- **元数据分片**：`max_payload` 小于一条 `FILE_META` 时不再直接失败，而是切成 `META_PART` 记录；文件大小随 blob 传输。实测最小可用 payload 从 53 字节降到 **22 字节**。
- **`FILE_END` 精简**：不再重复摘要（从 53 字节降到 21 字节）。接收端本来就要自己算 SHA-256，和发送方给的值比较证明不了任何事。
- **PAUSE / RESUME 真正生效**：收到 `PAUSE` 后停止排队新记录，重传定时器照常运行；纯发送端也能解析 `CONTROL`。
- **延迟抖动**：故障注入器新增 `jitter_ms`（在 `delay_ms` 之上叠加均匀随机延迟），补上 `T3-jitter` 场景。
- **提交打包**：`scripts/package_submission.py` 生成「组号-组长姓名.zip」，A/B 各自可独立运行，缺报告或 PPT 时返回非零。
- **`--version`**：输出协议实现版本。
- **对比曲线**：`plot_windows.py --compare --compare-prefix 2` 把 Tahoe/Reno 的曲线叠加到同一张图。
- **模糊测试**：`scripts/fuzz_transfer.py` 在配置空间随机采样。

### 修复

- **非零但过小的窗口死锁**：窗口装不下下一条记录时，探测定时器不启动、窗口更新阈值也达不到，传输只能等空闲超时。模糊测试在 40 次迭代内发现 3 次。
- **序号回绕从未在真实传输中测过**：新增跨 2^32 的端到端用例。
- **RST 只发一次**：丢失后对端要等满空闲超时（60.2 s → 0.9 s）。
- **CONTROL 记录归属错误**：`PAUSE` 也会置位 `cancelled`；旧传输的 `CANCEL` 会中止当前传输。
- **`run()` 失败不清理临时文件**；`OutboundStream` 未释放文件句柄（Windows 上源文件无法删除）。
- **`window_violations` 归属错误**：接收侧事件被写进发送侧摘要。
- **`algorithms.md` 第 7、8 章被误删**：已按代码重写恢复。
- **两个错误计数没进汇总 CSV**（`unknown_packets` / `window_violations`）。
- **`--cc none` 伪造 `cwnd`**、**空窗口伪重复 ACK**、**GBN 快速重传只补基准**、**重复 ACK 计数被 SACK 清零**、**发送窗口从未填满**、**握手高丢包必然失败**、**ICMP 端口不可达杀进程**、**监听 socket 只能服务一个连接**、**编解码器拒绝自己构造的报文**、**`recvfrom` 缓冲硬编码 2048**、**配置带 BOM 解析失败**——详见 `docs/contribution.md` 的缺陷表。

### 变更

- **实验矩阵**：改为「一次只变一个自变量」，拥塞控制对比移至高时延链路（`T3-cc-*`），新增 `T3-jitter`、`T6-corrupt`、`T7-slow-consumer`，共 **16 个场景 × 3 次**。
- **`ReceiveWindow` 成为窗口记账的唯一来源**；`probe` 条件改为「窗口装不下下一条记录」。
- 指标计时改用 `time.perf_counter()`；`goodput` 无有效测量时输出 `null`。
- **测试**：142 个（单元 + 集成），另加随机化模糊测试与打包检查。

## v0.6.0（当前版本）

### 修复

- **重复 ACK 计数**：只有 SACK 有新进展的 ACK 之前会被当成「有新数据被确认」而清零计数，计数器永远到不了 3，快速重传在 SR 下一次也不触发。后果是 Tahoe 与 Reno 实测完全相同（两者唯一的区别就在这条路径），恢复全靠超时。改为按 RFC 5681 只看累计 ACK 是否推进；5% 丢包下 SR 从 154 KB/s 提升到 558 KB/s。
- **GBN 快速重传只重发基准报文**：GBN 接收方丢弃所有乱序报文，只补发基准会让接收方前进一个报文后再次卡住。改为重发整个窗口；1% 丢包下从 606 KB/s（每次丢失都等 RTO）提升到 22.5 MB/s，超时数降为 0。
- **空窗口下的伪重复 ACK**：窗口排空后每个 ACK 都带 `ack_number == send_base`，三个陈旧 ACK 就会触发对已确认数据的重传。现在要求必须有在途数据。
- **同时关闭**：`close()` 只等待自己 FIN 的 ACK，同时关闭时两端的 FIN 互相顶掉，双方都耗光重试。现在先确认对端 FIN、进入 `CLOSING`；`ConnectionState` 补上了文档里写过但代码里不存在的 `CLOSING`。
- **零窗口探测提前停止**：探测只检查发送队列，窗口可能在「确认最后一个在途报文」的 ACK 上归零，此时队列为空但文件未传完，探测停摆，窗口更新 ACK 一旦丢失只能等空闲超时。改为同时检查「文件是否读完」。
- **`--cc none` 伪造 `cwnd`**：把接收缓存容量当成拥塞窗口上报，生成一条平直的假曲线。现在 `cwnd_min/max` 留空、曲线写 0。
- **高精度计时**：Windows 的 `time.monotonic()` 分辨率约 15.6 ms，256 KiB 回环传输只占一个刻度，`duration_ms` 量化成 0 或 16，吞吐量算出来是 0 或噪声。指标改用 `time.perf_counter()`（协议定时器仍用 `monotonic`）。
- **`goodput` 的 0 值污染**：接收端未解码 `FILE_META` 前交付字节为 0，被当成 0 B/s 样本写进统计，把中位数拉到 0。现在无有效测量时为 `null`。
- **汇总重复计数**：非双工运行会从两端各记一份，聚合时把每次运行算了两遍。现在 CSV 增加 `direction` 列，聚合按「场景 × 角色 × 方向」分组。

### 变更

- **`ReceiveWindow` 成为窗口记账的唯一来源**：`TransferSession` 之前自己维护容量和 backlog 计数并重复计算，两套模型可能不一致。现已接入共享对象，乱序缓存也计入接收窗口占用。
- **`--time-wait`**：`timer.time_wait_ms` 之前被校验、被文档描述，但没有任何代码读取。现已接入，默认值从 6000 ms 改为 250 ms——这里不是 TCP 的 2×MSL，TIME-WAIT 只需要吸收一个重传的 FIN，6 秒会让每次运行多等 6 秒。
- **实验矩阵改为一次只变一个自变量**：此前 `T2` 同时改变 ARQ 模式和拥塞算法，差异无法归因。现在 ARQ 对比固定 Reno，拥塞控制对比固定 SR，并补上 `T5-delayed-ack`。
- **测试**：101 个（69 单元 + 32 集成），新增重复 ACK 计数、GBN 整窗重传、同时关闭、TIME-WAIT 补发、探测存活、`ReceiveWindow` 溢出记账、延迟 ACK 策略等用例。

## v0.5.0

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
