# 变更日志

本文件记录项目的版本演进。协议语义相关变更必须同时修改 `docs/` 与测试。

## v0.5.0（当前版本）

### 新增

- **延迟 ACK**：`timer.ack_delay_ms > 0` 时接收方对按序 DATA 推迟独立 ACK，每两个按序 DATA 至少确认一次，单个 DATA 最多等待 `ack_delay_ms`；乱序、重复、填补缺口、FIN、PROBE 和窗口更新仍立即确认，能捎带时不单独发送。停等模式忽略该值（见 `docs/algorithms.md` 6.1 节）。
- **命令行 `--ack-delay-ms N`**：覆盖配置文件中的 `timer.ack_delay_ms`，非法值以参数错误退出。
- **指标**：`summary()` 与 `summarize_results.py` 输出新增 `ack_delay_ms`、`delayed_acks` 两列。
- **实验**：`configs/delayed-ack.json` 与 `T9-delayed-ack-sr` 场景，与 `T1-loss-1pct-sr` 对照；本机回环下接收方 ACK 数 226 → 134，goodput 无可见差异。
- **测试**：新增 `tests/integration/test_delayed_ack.py`（8 个用例）及配置、CLI、指标相关用例，测试总数 86 → 111。

### 修复

- `timer.ack_delay_ms` 之前被读入配置却从未使用，现在真正生效，并校验 `[0, 500]` 且小于 `min_rto_ms`。
- **发送窗口无法填满**：`_flush_new_data` 之前只在 `pending` 为空时才取下一条记录，每轮循环最多发出一个新 DATA，GBN/SR 实际上近似每 RTT 一个报文的 ACK 时钟。现在预先排队最多一个窗口的报文，窗口可以一次填满。此前版本的吞吐量实验结果应在新版本上重新测量。
- **虚假快速重传**：同一批 DATA 捎带相同的 `(ack_number, sack_bitmap)`，之前会被对端当作重复 ACK，无丢包双向传输两端各触发约 28 次快速重传。现在与 TCP（RFC 5681）一致，只有不携带数据的纯 ACK 才计入重复 ACK。
- **捎带 ACK 缺少 SACK 位图**：SR 发送 DATA 时现在携带与独立 ACK 相同的当前 SACK 位图，避免对端重传已缓存的报文。
- **批内报文提前超时**：每个 DATA 以自身实际发送时刻计时；事件循环在运行重传定时器前先处理 socket 中已到达的全部报文（到期的 ACK 逐个发送，不额外合并）。
- **小接收窗口卡死**：接收循环在发送 ACK 前先消费 backlog，ACK 通告的是消费后的窗口；窗口从「放不下一个报文」恢复到「能放下一个报文」时也主动发送窗口更新（之前增量低于两个报文的阈值时不发送，发送方既不能发也不会探测）。
- **落盘前确认 `FILE_END`**：按序交付的记录立即写入文件组装器，`FILE_END` 到达时先校验并提交文件，再允许确认；提交失败（摘要不符、`os.replace` 出错）时发送方不会认为文件已交付。慢消费者只体现在 backlog 的字节与期限上：每条记录按自身期限释放窗口，backlog 清空前会话不算完成，因此慢读耗时和窗口曲线不受影响，也不会因推迟确认 `FILE_END` 引起发送方超时。
- **窗口更新 ACK 丢失后卡死**：对端窗口非零但装不下队首报文、且没有在途数据时，发送方也会每 1 s 发送 PROBE，丢失一条窗口更新不再导致 `transfer idle timeout`。
- **顺序双向传输误读下一轮首包**：本轮会话完成后不再继续非阻塞读取，留给下一次 `receive_file()`。
- **直接构造的 `Config` 绕过校验**：`TransferSession`/`transfer()` 现在总是校验最终生效的 `ack_delay_ms`。
- `test_sr_recovers_from_ack_loss` 不再断言必然超时：窗口内有多个报文时，后续累计 ACK 会覆盖丢失的 ACK。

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
