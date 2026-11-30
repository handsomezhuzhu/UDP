# 测试规范与实验设计

本项目最终使用 Python 实现。测试需要区分协议单元测试和真实 UDP 端到端测试。前者可以使用 mock 或内存构造报文，后者必须启动 A、B 两个独立端点并通过真实 UDP socket 通信，课程作业验收以端到端结果为准。

## 1. 测试目标

测试需要同时证明两件事：

1. 可靠性机制在丢包、重复、乱序、损坏和 ACK 丢失时仍然能恢复正确文件。
2. 滑动窗口、流量控制和拥塞控制确实改变了传输行为，并且指标可以解释这种变化。

测试不能只在无丢包环境下比较最终文件大小；必须验证内容、顺序、重复数据、重传和窗口变化。

## 2. 测试分层

### 2.1 单元测试

单元测试不依赖真实网络，直接驱动状态机和缓存。

| 编号 | 模块 | 测试内容 |
| --- | --- | --- |
| U-WIRE-01 | 编解码 | 合法头部和 Payload 编码后能完全解码 |
| U-WIRE-02 | 编解码 | 改动任意字节后 CRC32 校验失败 |
| U-WIRE-03 | 编解码 | 过短、长度不一致、未知版本均返回错误 |
| U-WIRE-04 | 编解码 | 默认上限是协议上限（可编码 9000 字节），超过 UDP 数据报容量才拒绝（`test_packet.py`） |
| U-SEQ-01 | 序号 | 普通序号先后比较正确 |
| U-SEQ-02 | 序号 | `0xffffffff` 回绕到 `0` 后窗口判断正确 |
| U-ACK-01 | ACK | 累计 ACK 推进多个发送缓存条目 |
| U-ACK-02 | ACK | 旧 ACK、重复 ACK 不重复释放缓存 |
| U-ACK-03 | SACK | 位图按 `ack + 1 + i` 解析 |
| U-RX-01 | 接收缓存 | SR 乱序缓存后按序交付 |
| U-RX-02 | 接收缓存 | 重复数据不重复交付 |
| U-RX-03 | 接收缓存 | 窗口外数据不进入缓存 |
| U-RX-04 | 接收缓存 | GBN 接收端乱序丢弃、重复包计数（`test_go_back_n.py`） |
| U-OPT-01 | 握手选项 | TLV 编解码往返、空 Payload 视为默认参数（`test_options.py`） |
| U-OPT-02 | 握手选项 | 协商取较小值；ARQ 模式不一致时拒绝（`test_options.py`） |
| U-OPT-03 | 握手选项 | 非法 TLV 与不支持的版本被拒绝（`test_options.py`） |
| U-TIMER-01 | 定时器 | 超时只重传尚未确认报文（`test_go_back_n.py`） |
| U-RTO-01 | RTO | 首样本、平滑、退避和上下界（`test_rto.py`） |
| U-RTO-02 | RTO | 非法（负数、NaN）样本被拒绝（`test_rto.py`） |
| U-CC-01 | 拥塞控制 | 慢启动和拥塞避免增长正确 |
| U-CC-02 | 拥塞控制 | Tahoe 超时和快速重传减窗正确 |
| U-CC-03 | 拥塞控制 | Reno 快速恢复状态转移正确 |
| U-FLOW-01 | 流量控制 | 接收缓存满时通告零窗口 |
| U-FLOW-02 | 流量控制 | 窗口恢复后发送方继续发送 |
| U-ACK-04 | 延迟 ACK | 延迟为 0 时立即确认；延迟为正时首包挂起、次包立即确认；乱序包立即确认；`ack_deadline` 参与 `next_wait()`（`test_delayed_ack.py`） |
| U-ACK-05 | 重复 ACK | 仅 SACK 进展的 ACK 仍计为重复；累计推进才清零；同一 `ack_number` 只触发一次快速重传（`test_duplicate_ack.py`） |
| U-APP-02 | 应用记录 | CONTROL 命令编解码往返；空 Body、未知命令、错误类型均被拒绝（`test_control_records.py`） |
| U-APP-03 | 应用记录 | 收到 CANCEL 立即失败并删除临时文件；STATUS 接受但忽略（`test_control_records.py`） |
| U-APP-04 | 应用记录 | 元数据超过一个 payload 时切成 META_PART，拼接后大小与摘要不变（`test_file_transfer.py`） |
| U-FAULT-01 | 故障注入 | 全丢包率不发包、重复与乱序顺序正确（`test_fault_injector.py`） |
| U-METRIC-01 | 指标 | 摘要含吞吐量与 RTT 统计，可落盘（`test_metrics.py`） |
| U-CONF-01 | 配置 | 合法配置加载、非法参数与 BOM 处理（`test_config.py`） |
| U-CONF-02 | 配置 | `max_payload` 超过 1200 时发出分片警告，等于 1200 时不警告（`test_config.py`） |
| U-OPT-04 | 握手选项 | 接收缓存小于一个报文时收缩协商出的 `max_payload`（`test_options.py`） |
| U-APP-01 | 应用记录 | `FILE_META` 放不进单个 Payload 时本地报错并说明所需字节数（`test_file_transfer.py`） |

### 2.2 双端集成测试

集成测试启动真实 A、B 端点，使用本机回环、局域网或虚拟机网络。测试日志中必须记录 A、B 的绑定地址和对端地址，证明测试经过 UDP socket。

| 编号 | 场景 | 预期结果 | 对应测试 |
| --- | --- | --- | --- |
| I-CONN-01 | 无丢包三次握手 | 双端进入 `ESTABLISHED` | `test_connection.py` |
| I-CONN-02 | 握手选项协商 | 双端使用相同 ARQ 模式与较小窗口 | `test_windowed_transfer.py` |
| I-CONN-03 | 真实 UDP 数据报 | 编码后的报文经 socket 往返后可完全解码 | `test_udp_socket.py` |
| I-DATA-01 | 小文件无丢包（停等） | SHA-256 一致 | `test_file_transfer.py` |
| I-DATA-02 | 无丢包 GBN 大文件 | 内容、长度、哈希一致 | `test_windowed_transfer.py` |
| I-DATA-03 | 无丢包 SR 大文件 | 内容、长度、哈希一致 | `test_windowed_transfer.py` |
| I-DATA-04 | 空文件 | 只传 `FILE_META` 与 `FILE_END`，哈希一致 | `test_windowed_transfer.py` |
| I-DATA-05 | DATA 丢失 | 触发超时重传，最终一致 | `test_windowed_transfer.py` |
| I-DATA-06 | ACK 丢失 | 发送方重传，接收方不重复交付 | `test_stop_and_wait.py`、`test_windowed_transfer.py` |
| I-DATA-07 | DATA 乱序 | SR 缓存后恢复，哈希一致 | `test_windowed_transfer.py` |
| I-DATA-08 | 顺序双向传输 | 两个方向先后完成且哈希一致 | `test_windowed_transfer.py` |
| I-DATA-09 | 同时双向传输 | 同一 socket 双向并行完成且哈希一致 | `test_windowed_transfer.py` |
| I-DATA-10 | 延迟 ACK 传输 | 20 ms 延迟下传输成功、无多余超时，且 ACK 数少于 DATA 数 | `test_delayed_ack.py` |
| I-ERR-01 | 本地配置错误 | 发送端建不起传输时发 RST，对端立刻失败而不是等空闲超时 | `test_windowed_transfer.py` |
| I-ERR-02 | 重传上限触发 | 发送 3 次 RST，对端在毫秒级失败并收到原因，而不是等空闲超时 | `test_failure_propagation.py` |
| I-FLOW-04 | 暂停与恢复 | `PAUSE` 后发送端字节数停止增长，`RESUME` 后传完且哈希一致 | `test_pause_resume.py` |
| I-FLOW-05 | 跨线程控制请求 | 另一线程以 1 kHz 交替 pause/resume 不破坏队列，传输仍完成 | `test_concurrent_control.py` |
| I-FLOW-06 | 跨线程取消 | 另一线程取消 1 MiB 传输，接收端立即失败并删除临时文件 | `test_concurrent_control.py` |
| I-FLOW-07 | 接收缓存恰好一个记录 | 发送方被「窗口装不下下一条记录」阻塞时靠探测/窗口更新恢复，不等到空闲超时 | `test_tiny_window.py` |
| I-DATA-11 | 报文损坏 | 25% 损坏率下握手仍能建立并完成传输，坏包计入 `checksum_errors` 且不交付 | `test_corruption.py` |
| I-DATA-12 | 极小 payload | `max_payload = 43` 时元数据分片、文件仍能完整传输（`test_windowed_transfer.py`） |
| I-CONN-04 | 重复 SYN-ACK | 已建立后再收到 SYN-ACK 会重发最终 ACK | `test_corruption.py` |
| I-CONN-05 | 一个监听 socket 服务多连接 | `close(close_socket=False)` 后 socket 仍可用 | `test_listener_reuse.py` |
| I-CLOSE-01 | FIN 丢失 | 关闭流程重传并结束 | `test_flow_control.py` |
| I-CLOSE-02 | 同时关闭 | 双端先互认 FIN 再进 `TIME-WAIT`，一个往返内完成 | `test_flow_control.py` |
| I-CLOSE-03 | TIME-WAIT 内重传 FIN | 关窗前的重复 FIN 会收到新的 ACK | `test_flow_control.py` |
| I-FLOW-01 | 接收方慢读 | 发送方受 `rwnd` 限制，不无限增加缓存 | `test_flow_control.py` |
| I-FLOW-02 | 接收方零窗口 | 发送方暂停数据并通过 PROBE 或窗口更新恢复 | `test_flow_control.py` |
| I-FLOW-03 | 窗口关闭且无在途数据 | 文件未读完时仍持续发送 PROBE | `test_flow_control.py` |

上表中 `I-CLOSE-01`、`I-FLOW-01`、`I-FLOW-02` 已有自动化用例（`tests/integration/test_flow_control.py`）：丢掉第一个 FIN 后 `close()` 必须重传并完成；慢消费者场景下发送方必须观察到 `rwnd` 收缩到 0 且不能靠超时推进；零窗口时 `PROBE | ACK` 必须真的发出。`I-CLOSE-02`（双方同时关闭）与 `I-CLOSE-03`（TIME-WAIT 内重传 FIN）也有用例。同时关闭必须先确认对端的 FIN 再等自己的 ACK；测试断言一个往返内完成（<300 ms），而重试退避至少要 3×100 ms。TIME-WAIT 时长默认 250 ms 并在文档中说明了它不是 TCP 的 2×MSL，报告应如实引用这两个数字。

### 2.3 测试命令

```powershell
$env:PYTHONPATH = "src"
python -m unittest discover -s tests/unit -v
python -m unittest discover -s tests/integration -v
python -m unittest discover -s tests -v
```

集成测试全部使用真实 `127.0.0.1` UDP socket，不依赖 mock socket。故障场景通过覆写 `FaultInjector.transmit` 的测试子类实现确定性丢包，不依赖随机概率。

### 2.4 随机化端到端模糊测试

手写用例只能覆盖事先想到的组合。`scripts/fuzz_transfer.py` 在整个配置空间里随机采样：ARQ 模式、`max_payload`、接收缓存、窗口大小、拥塞算法、ACK 延迟、消费延迟，以及丢包/ACK 丢包/重复/乱序/损坏五种故障率。它对每次运行只断言一条**必须永远成立**的不变量：

1. 收到的文件与源文件逐字节相同；
2. 两端都不抛出异常；
3. 接收端在关闭后达到 `CLOSED`。

```powershell
$env:PYTHONPATH = "src"
python scripts/fuzz_transfer.py --iterations 40 --seed 7
```

它的价值是真实的：第一次跑 40 次迭代就发现了 3 次失败，全部是「接收缓存刚好等于一个记录大小时传输卡到空闲超时」的死锁 —— 这是所有手写用例都没覆盖到的形状。修复后同一批种子全部通过。

失败时的输出包含该次运行的完整配置（模式、payload、缓存、窗口、拥塞算法、两种延迟、五种故障率）和耗时，可以直接复制成新的回归用例。

## 3. 故障注入

### 3.1 注入位置

故障注入器位于可靠传输层编码之后、UDP `sendto` 之前。这样可以分别测试：

- 数据报丢失
- ACK 丢失
- 报文重复
- 延迟和乱序
- Payload 或头部损坏

注入器不能直接删除发送缓存中的报文，也不能修改接收方的协议状态。

### 3.2 可复现配置

每次实验必须记录：

```text
random_seed
mode
cc_algorithm
max_payload
window_packets
receive_buffer_bytes
initial_rto_ms
drop_rate
ack_drop_rate
duplicate_rate
reorder_rate
corrupt_rate
delay_ms
input_file_sha256
```

随机故障使用固定种子。固定序号丢包用于验证确定性场景，例如只丢失序号 10；随机丢包用于观察统计性能。

`scripts/run_scenario.py` 会把上述配置路径、随机种子、输入与输出 SHA-256、A/B 两端返回码和 stderr 一起写入 `results/raw/<run_id>/summary.json`，因此一次运行的完整上下文不会丢失。

### 3.3 乱序注入的实现

`reorder_rate` 采用「扣留—释放」方式：命中乱序的报文被暂存，下一报文立即发出，随后立刻补发被扣留的报文。接收端因此在线上真实观察到「后发先至」，而不是在进程内重排函数调用顺序。该实现同步、无需额外线程，故障注入器仍只影响 `sendto` 之前的真实数据报。若扣留的报文长期没有后续报文触发释放，可调用 `FaultInjector.flush()` 主动释放。

## 4. 网络条件矩阵

每个条件至少运行三次，并保存每次原始日志。

| 场景 | 丢包 | 单向延迟 | 抖动 | 乱序 | 带宽 | 主要观察 |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| T0 理想链路 | 0% | 1 ms | 0 ms | 0% | 不限 | 正确性和最高吞吐量 |
| T1 轻度丢包 | 1% | 20 ms | 0 ms | 0% | 10 Mbps | 基础重传行为 |
| T2 中度丢包 | 5% | 50 ms | 10 ms | 0% | 5 Mbps | GBN/SR 差异 |
| T3 高延迟 | 1% | 100 ms | 30 ms | 0% | 2 Mbps | RTO 和窗口利用率 |
| T4 乱序 | 2% | 50 ms | 20 ms | 10% | 5 Mbps | SR 乱序缓存 |
| T5 突发丢包 | 2% | 50 ms | 0 ms | 0% | 5 Mbps | 连续报文丢失 |
| T6 窄带宽 | 0% | 50 ms | 0 ms | 0% | 512 Kbps | `cwnd` 和 `rwnd` |
| T7 慢接收方 | 0% | 20 ms | 0 ms | 0% | 10 Mbps | 零窗口和窗口更新 |

Linux 虚拟机可以使用 `tc netem` 设置链路属性；如果实验环境不能修改路由器，就使用项目内的故障注入器完成确定性丢包、延迟和损坏测试，并在报告中区分两种实验来源。

### 4.1 仓库内已实现的场景

`configs/matrix.json` 按「一次只变一个自变量」组织，每个场景重复 3 次：

| 对比目的 | 场景名 | 配置文件 | ARQ / 拥塞控制 | 文件大小 |
| --- | --- | --- | --- | ---: |
| ARQ 基线（无丢包） | `T0-ideal-sr` / `T0-ideal-gbn` / `T0-ideal-stop` | `configs/no_loss.json` | SR·GBN·停等 / Reno·Reno·none | 256 KiB / 256 KiB / 64 KiB |
| 轻度丢包下的 ARQ 差异 | `T1-arq-gbn` / `T1-arq-sr` | `configs/loss-1pct.json` | GBN / SR，均 Reno | 256 KiB |
| 中度丢包下的 ARQ 差异 | `T2-arq-gbn` / `T2-arq-sr` | `configs/loss-5pct.json` | GBN / SR，均 Reno | 256 KiB |
| 拥塞控制差异 | `T3-cc-tahoe` / `T3-cc-reno` | `configs/high-delay-loss.json` | 均 SR / Tahoe·Reno | 128 KiB |
| 高时延（1% 丢包） | `T3-delay-1pct` | `configs/high-delay.json` | SR / Reno | 128 KiB |
| 抖动 | `T3-jitter` | `configs/jitter.json` | SR / Reno | 128 KiB |
| 乱序 | `T4-reorder` | `configs/reorder-10pct.json` | SR / Reno | 256 KiB |
| 延迟 ACK | `T5-delayed-ack` | `configs/delayed-ack.json` | SR / Reno | 256 KiB |
| 慢接收方 | `T7-slow-consumer` | `configs/slow-consumer.json` | SR / Reno | 64 KiB |
| 双向同时传输 | `T8-duplex` | `configs/loss-1pct.json` | SR / Reno | 128 KiB |

`configs/corrupt-10pct.json` 覆盖 10% 报文损坏场景（CRC 必定失败），用于验证「坏包不交付、靠重传恢复」，是唯一会让握手也丢包的场景。

**矩阵设计原则**：早期版本把 `T2-loss-5pct-gbn` 设成 GBN+Tahoe、`T2-loss-5pct-sr` 设成 SR+Reno，一次改了两个自变量，差异无法归因。现在 ARQ 对比固定拥塞算法为 Reno，拥塞控制对比固定 ARQ 为 SR。

带宽与抖动（T5、T6）需要虚拟机或路由器侧的 `tc netem` 支持，仓库内的故障注入器不模拟带宽限制，报告中必须区分这两类实验来源。

Python 本地测试命令、端到端运行命令和微基准约定见 [Python 实现约定](./python.md)。

## 5. 性能指标

### 5.1 正确性

- 接收文件 SHA-256 等于发送文件 SHA-256。
- 接收文件长度等于原文件长度。
- 应用层交付序号连续。
- 应用层不重复交付。
- CRC32 失败的数据包不进入接收缓存。
- 连接失败时有明确的错误码和关闭原因。

### 5.2 传输性能

```text
completion_time = transfer_end - transfer_start
goodput = delivered_application_bytes / completion_time
retransmission_rate = retransmitted_bytes / total_sent_bytes
packet_loss_recovery = retransmissions / injected_lost_packets
```

还要记录：

- 总报文数和总字节数
- DATA、ACK、SYN、FIN 数量
- 重传次数和重传字节数
- 平均 RTT、最小 RTT、最大 RTT
- RTO 随时间变化
- `cwnd`、`rwnd` 和 `bytes_in_flight` 随时间变化
- 接收缓存峰值
- CPU 时间和内存峰值（条件允许时）

### 5.3 日志字段

每次运行由 `--log` 输出一个 JSON 摘要，字段与 `src/rudp/metrics.py` 的 `TransferMetrics.summary()` 一致：

```text
role,mode,cc,duration_ms,bytes_total,bytes_delivered,goodput_bytes_per_s,
bytes_sent,bytes_received,data_packets_sent,data_packets_received,
ack_packets_sent,ack_packets_received,retransmissions,fast_retransmits,
timeouts,duplicate_data,out_of_order,checksum_errors,unknown_packets,
rwnd_min,rwnd_max,cwnd_min,cwnd_max,rtt_avg_ms,rtt_min_ms,rtt_max_ms,
rtt_samples,window_samples
```

`goodput_bytes_per_s` 在没有有效测量时为 `null` 而不是 0：接收端未解码 `FILE_META` 前交付字节数为 0，而 Windows 的 `time.monotonic()` 分辨率约 15.6 ms，256 KiB 回环传输只占一个时钟刻度。把这两种情况都当成 0 或 16 ms 会把吞吐量算成 0 或几十 MB/s 的噪声。指标时间戳因此改用 `time.perf_counter()`（协议定时器仍用 `time.monotonic()`）。

`scripts/run_scenario.py` 在此之上再记录 `run_id`、场景名、随机种子、输入/输出 SHA-256、A/B 两端返回码与 stderr，写入 `results/raw/<run_id>/summary.json`。`scripts/summarize_results.py` 把全部摘要归并成 31 列的 CSV，并用 `--aggregate`（默认 `results/tables/aggregate.csv`）按场景与角色输出三次重复的统计量：`runs`、`successes`、`goodput_mean/median/stdev`、`retransmissions_mean`、`timeouts_mean`、`rtt_avg_mean`、`cwnd_max_mean`、`rwnd_min_mean`、`wall_clock_mean`。只有一次运行时 `goodput_stdev` 留空——把单样本的标准差写成 0 会让人以为测量完全稳定。

### 5.4 窗口时间序列

最小值和最大值画不出 `cwnd`—时间曲线，因此 `--trace` 会额外输出窗口序列 CSV：

```text
elapsed_ms,cwnd_bytes,rwnd_bytes,flight_bytes
0.000,4800,4096,64
125.000,8464,4096,1200
```

采样在每次发送尝试之后进行（此时 `flight_bytes` 才有意义），间隔 10 ms、上限 4000 点。使用 `--cc none` 时没有拥塞窗口，`cwnd_bytes` 恒为 0、`cwnd_min/cwnd_max` 保持为空，避免把接收缓存容量伪装成拥塞窗口。`scripts/run_scenario.py` 默认对 A、B 两端都开启 trace，双向运行时接收方向写到 `*-receive.csv`，避免覆盖；绘图脚本同时匹配两种文件名。

`scripts/plot_windows.py --input results/raw --output results/figures` 把每份 CSV 渲染成一张独立 SVG（不依赖任何第三方绘图库），可直接嵌入报告 PDF。

加 `--compare` 会额外按场景叠加一张对比图；配合 `--compare-prefix 2` 可以把 `T3-cc-tahoe` 和 `T3-cc-reno` 合并成同一张 `cwnd` 曲线图，正是报告里 Tahoe/Reno 对比需要的形式。`--compare-key` 可切换为 `rwnd` 或 `flight`。

## 6. 对比实验

report 至少包含下列图表或表格：

1. 停等、GBN、SR 在 T0、T1、T2 下的完成时间和有效吞吐量。
2. GBN 与 SR 在相同丢包序列下的重传字节数。
3. Tahoe 与 Reno 的 `cwnd`—时间曲线（T2 场景 `cwnd` 指标已有，曲线由 `scripts/plot_windows.py` 生成）。
4. 不同 `window_packets` 对吞吐量和缓存占用的影响。
5. 不同 `receive_buffer_bytes` 对 `rwnd` 和发送速率的影响（T7 慢消费者场景即为此设计）。
6. 不同延迟下自适应 RTO 的变化（T3 高时延场景）。
7. 双向同时发送时两个方向的 goodput 和重传率（T8 场景）。

对比实验必须固定文件、Payload 大小、随机种子和网络条件，只改变待比较的协议参数。

`configs/matrix.json` 已按这个原则组织，`scripts/run_matrix.py` + `scripts/summarize_results.py --aggregate` 一次跑完并把结果整理成
`runs/successes/goodput_mean/median/stdev` 表格。当前基线数据（本机回环，3 次重复）可用于报告对照：

| 场景 | ARQ / 拥塞控制 | goodput 中位数 | 重传 | 超时 |
| --- | --- | ---: | ---: | ---: |
| T0-ideal | GBN / Reno | 23.0 MB/s | 0 | 0 |
| T0-ideal | SR / Reno | 22.5 MB/s | 0 | 0 |
| T0-ideal | 停等 / none | 9.0 MB/s（64 KiB） | 0 | 0 |
| T1 (1% 丢包) | GBN / Reno | 23.2 MB/s | 20 | 0 |
| T1 (1% 丢包) | SR / Reno | 22.5 MB/s | 2 | 0 |
| T2 (5% 丢包) | GBN / Reno | 207 KB/s | 39 | 5 |
| T2 (5% 丢包) | SR / Reno | 599 KB/s | 12 | 2 |

结论要点：

- 1% 丢包下两者都很快，但重传量差 10 倍（20 vs 2），GBN 用「多发」换来了和 SR 相同的吞吐量。
- 5% 丢包下差距拉开到 2.9 倍，因为 GBN 每次丢失都要重发整个窗口，而窗口往往还没被后续 ACK 覆盖。
- 本机回环的绝对数值远高于真实网络，报告应主要比较**同环境内的相对差异**，不要把这些数字当作链路吞吐量。
- Tahoe 与 Reno 的差异**取决于链路**：回环上无法区分，高时延链路上 Reno 稳定占优。矩阵里的 `T3-cc-*` 因此改到 `configs/high-delay-loss.json`（单向 40 ms + 5% 丢包），回环数据保留在下方作为反例。

**回环（RTT ≈ 0）无法区分。** 在 5% 随机丢包的回环配置上，中位数是 599.6 KB/s 与 592.3 KB/s，差异落在标准差内。受控实验（1 MiB、`cwnd` 初始 32 MSS、只丢第 20 个报文一次、各 3 次）同样分不开：Tahoe 7.28 / 6.62 / 7.27 MB/s，Reno 6.92 / 6.81 / 3.79 MB/s，两者都只有 1 次快速重传。原因是回环 RTT 只有微秒级，Tahoe 把 `cwnd` 降到 1 MSS 后，慢启动几个往返就补回来了。

**高时延链路可以区分（矩阵当前配置）。** `T3-cc-*`，单向 40 ms、5% 丢包、128 KiB、各 3 次：

| 算法 | goodput 均值 | 中位数 | 标准差 | 重传 | 超时 |
| --- | ---: | ---: | ---: | ---: | ---: |
| Tahoe | 22085.8 B/s | 22091.8 | 19.4 | 9.0 | 3.0 |
| Reno | 22716.2 B/s | 22743.2 | 57.7 | 8.0 | 2.0 |

Reno 的中位数高 **2.9%**，两组样本**没有重叠**（Reno 均值减一个标准差 22658 > Tahoe 均值加一个标准差 22105），超时也少一次。差距不大但可复现，这是可以写进报告的结论：在高时延链路上，Reno 的快速恢复避免了 Tahoe 那种「降回 1 MSS 再慢启动」的代价。

**画图。** `scripts/plot_windows.py --compare --compare-prefix 2` 会把 `T3-cc-tahoe` 与 `T3-cc-reno` 的 6 条 `cwnd` 曲线合并到同一张 `compare-T3-cc-cwnd.svg` 上，直接用于报告的对比图。

**结论边界**：回环上的「两者一样快」不是算法等价，而是测量条件不足以暴露差异。报告应同时给出两组数据并解释原因，只挑有利的一组是不成立的。

4. 不同 `window_packets` 对吞吐量和缓存占用的影响。
5. 不同 `receive_buffer_bytes` 对 `rwnd` 和发送速率的影响（T7 慢消费者场景即为此设计）。
6. 不同延迟下自适应 RTO 的变化（T3 高时延场景）。
7. 双向同时发送时两个方向的 goodput 和重传率（T8 场景）。

对比实验必须固定文件、Payload 大小、随机种子和网络条件，只改变待比较的协议参数。

`configs/matrix.json` 已按这个原则组织，`scripts/run_matrix.py` + `scripts/summarize_results.py --aggregate` 一次跑完并把结果整理成
`runs/successes/goodput_mean/median/stdev` 表格。当前基线数据（本机回环，3 次重复）可用于报告对照：

| 场景 | ARQ / 拥塞控制 | goodput 中位数 | 重传 | 超时 |
| --- | --- | ---: | ---: | ---: |
| T0-ideal | GBN / Reno | 23.0 MB/s | 0 | 0 |
| T0-ideal | SR / Reno | 22.5 MB/s | 0 | 0 |
| T0-ideal | 停等 / none | 9.0 MB/s（64 KiB） | 0 | 0 |
| T1 (1% 丢包) | GBN / Reno | 23.2 MB/s | 20 | 0 |
| T1 (1% 丢包) | SR / Reno | 22.5 MB/s | 2 | 0 |
| T2 (5% 丢包) | GBN / Reno | 207 KB/s | 39 | 5 |
| T2 (5% 丢包) | SR / Reno | 599 KB/s | 12 | 2 |

结论要点：

- 1% 丢包下两者都很快，但重传量差 10 倍（20 vs 2），GBN 用「多发」换来了和 SR 相同的吞吐量。
- 5% 丢包下差距拉开到 2.9 倍，因为 GBN 每次丢失都要重发整个窗口，而窗口往往还没被后续 ACK 覆盖。
- 本机回环的绝对数值远高于真实网络，报告应主要比较**同环境内的相对差异**，不要把这些数字当作链路吞吐量。
- Tahoe 与 Reno 的差异**取决于链路**：回环上无法区分，高时延链路上 Reno 稳定占优。报告必须写清测的是哪一种，不能把回环结论当成普遍结论。

**回环（RTT ≈ 0）无法区分。** T2（5% 随机丢包）的中位数是 599.6 KB/s 与 592.3 KB/s，差异落在标准差内。受控实验（1 MiB、`cwnd` 初始 32 MSS、只丢第 20 个报文一次、各 3 次）同样分不开：

| 算法 | goodput（3 次） | 快速重传 | 超时 |
| --- | --- | ---: | ---: |
| Tahoe | 7.28 / 6.62 / 7.27 MB/s | 1 | 0 |
| Reno | 6.92 / 6.81 / 3.79 MB/s | 1 | 0 |

原因是回环 RTT 只有微秒级，1 MiB 传输只经历少数几个往返；Tahoe 把 `cwnd` 降到 1 MSS 后，慢启动每个 RTT 翻倍，几个往返就补回来了，窗口从未成为瓶颈。

**高时延链路可以区分。** 把单向时延设为 40 ms（RTT ≈ 80 ms）、5% 丢包、128 KiB、各 3 次：

| 算法 | goodput（3 次） | 中位数 | 快速重传 | 超时 |
| --- | --- | ---: | ---: | ---: |
| Tahoe | 23238 / 22345 / 22397 B/s | 22397 | 6 | 3 |
| Reno | 23884 / 23821 / 23832 B/s | 23832 | 6 | 2 |

Reno 的中位数高 **6.4%**，且两组样本**没有重叠**（Reno 最低 23821 > Tahoe 最高 23238），超时也少一次。这是可以写进报告的结论：在高时延链路上，Reno 的快速恢复避免了 Tahoe 那种「降回 1 MSS 再慢启动」的代价。

复现方式：在 `configs/high-delay.json` 基础上把 `congestion.algorithm` 分别设为 `tahoe` / `reno`，用 `scripts/run_scenario.py --mode sr --size 131072` 各跑 3 次。

**结论边界**：回环上的「两者一样快」不是算法等价，而是测量条件不足以暴露差异。报告应同时给出两组数据并解释原因，而不是只挑有利的一组。

4. 不同 `window_packets` 对吞吐量和缓存占用的影响。
5. 不同 `receive_buffer_bytes` 对 `rwnd` 和发送速率的影响（T7 慢消费者场景即为此设计）。
6. 不同延迟下自适应 RTO 的变化（T3 高时延场景）。
7. 双向同时发送时两个方向的 goodput 和重传率（T8 场景）。

对比实验必须固定文件、Payload 大小、随机种子和网络条件，只改变待比较的协议参数。

`configs/matrix.json` 已按这个原则组织，`scripts/run_matrix.py` + `scripts/summarize_results.py --aggregate` 一次跑完并把结果整理成
`runs/successes/goodput_mean/median/stdev` 表格。当前基线数据（本机回环，3 次重复）可用于报告对照：

| 场景 | ARQ / 拥塞控制 | goodput 中位数 | 重传 | 超时 |
| --- | --- | ---: | ---: | ---: |
| T0-ideal | GBN / Reno | 23.0 MB/s | 0 | 0 |
| T0-ideal | SR / Reno | 22.5 MB/s | 0 | 0 |
| T0-ideal | 停等 / none | 9.0 MB/s（64 KiB） | 0 | 0 |
| T1 (1% 丢包) | GBN / Reno | 23.2 MB/s | 20 | 0 |
| T1 (1% 丢包) | SR / Reno | 22.5 MB/s | 2 | 0 |
| T2 (5% 丢包) | GBN / Reno | 207 KB/s | 39 | 5 |
| T2 (5% 丢包) | SR / Reno | 599 KB/s | 12 | 2 |

结论要点：

- 1% 丢包下两者都很快，但重传量差 10 倍（20 vs 2），GBN 用「多发」换来了和 SR 相同的吞吐量。
- 5% 丢包下差距拉开到 2.9 倍，因为 GBN 每次丢失都要重发整个窗口，而窗口往往还没被后续 ACK 覆盖。
- 本机回环的绝对数值远高于真实网络，报告应主要比较**同环境内的相对差异**，不要把这些数字当作链路吞吐量。
- Tahoe 与 Reno 的差异在本项目的测量条件下**无法可靠区分**，报告必须如实写出，不能为了「体现对比」而挑有利样本。

Tahoe 与 Reno 在 T2（5% 随机丢包）下的中位数分别为 599.6 KB/s 与 592.3 KB/s，差异落在标准差以内。为了确认这不是随机波动造成的假象，另外做了一个受控实验：1 MiB 文件、初始 `cwnd = 32 MSS`、`ssthresh = 64 MSS`、**只丢第 20 个 DATA 报文一次**（不是随机丢包），各跑 3 次。

| 算法 | goodput（3 次） | 快速重传 | 超时 |
| --- | --- | ---: | ---: |
| Tahoe | 7.28 / 6.62 / 7.27 MB/s | 1 | 0 |
| Reno | 6.92 / 6.81 / 3.79 MB/s | 1 | 0 |

即使是受控单丢包，两者也没有稳定差异，Reno 还出现了一次明显离群值。原因可以解释：

1. 回环 RTT 只有微秒级，1 MiB 传输只经历少数几个往返。Tahoe 在快速重传后把 `cwnd` 降到 1 MSS，但慢启动每个 RTT 翻倍，涨回 64 MSS 只需要 6 个 RTT —— 在回环上总共不过几毫秒。
2. 两者唯一的区别是快速重传后的窗口处理；一次丢包只产生一次这样的机会，其代价被整个传输时间摊薄。
3. 要观察出差异，需要「RTT 远大于传输时间」的链路（例如 T3 的 40 ms 时延）配合多次丢包，让每个 RTT 的窗口大小真正成为瓶颈。

因此报告的正确写法是：**说明本实现中两种算法都会执行快速重传，但在本机回环条件下窗口恢复速度不是瓶颈，因此观测不到显著差异，并给出上述受控实验数据作为依据**。把这写成「Reno 优于 Tahoe」是不成立的结论。若要做真正的对比，应把 `T2-cc-*` 放到高时延链路（`configs/high-delay.json`）上重跑。

## 7. 验收门槛

### 必须通过

- 无丢包小文件和大文件传输成功。
- 1% 随机丢包下文件传输成功。
- 人工丢失 DATA 和 ACK 后能够恢复。
- 重复和乱序数据不会导致应用层重复或错序交付。
- CRC32 错误不会污染最终文件。
- 双向同时传输能够完成。
- 接收窗口能够限制发送方。
- 代码和文档中的 ACK 语义一致。
- A、B 源码能够按运行点分别打包并启动。
- 实验结果包含原始日志、配置、随机种子和可复现命令。
- 报告能够展示网络条件变化对时延、丢包、拥塞和整体性能的影响。

### 推荐通过

- 5% 丢包和高延迟场景下 SR 仍能完成传输。
- SR 的重传量低于 GBN。
- Tahoe 和 Reno 的窗口曲线具有可解释差异。
- 序号回绕测试通过。
- 零窗口探测能够恢复。

### 失败时的定位顺序

1. 检查两端 `magic/version/header_len/payload_length`。
2. 检查 CRC32 是否在发送和接收端采用同样的字节范围。
3. 检查 `ack_number` 是否按“下一个期望序号”解释。
4. 检查重复包是否重新 ACK 但没有重复交付。
5. 检查 `bytes_in_flight` 是否在累计 ACK 和 SACK 时只减少一次。
6. 检查 RTO 是否使用单调时钟和 Karn 算法。
7. 最后再检查拥塞控制，不要用调大 RTO 掩盖序号或 ACK 错误。

## 7.5 提交打包

`scripts/package_submission.py` 按课程要求生成「组号-组长姓名.zip」，内含：

```text
A/            运行点 A 的完整源码 + 运行说明.md + run.ps1 / run.sh
B/            运行点 B 的完整源码 + 运行说明.md + run.ps1 / run.sh
shared/       测试、文档、脚本
report/       技术报告 PDF 与 PPT（若已生成）
manifest.json 归档清单：组号、组长、文件列表、Python 版本、协议版本
```

```powershell
$env:PYTHONPATH = "src"
python scripts/package_submission.py --group 12 --leader 林洪宽 --check   # 只检查缺什么
python scripts/package_submission.py --group 12 --leader 林洪宽           # 生成 submission/12-林洪宽.zip
```

两条命令都会列出仍缺失的材料（报告 PDF、PPT）。**缺材料时返回非零**，避免交出一个看似完整、实则缺少报告或 PPT 的压缩包。

`run.ps1` / `run.sh` 只设置 `PYTHONPATH`、不预设任何业务参数——早期版本把 `--role` 写进包装脚本，导致文档里每条命令都变成重复参数错误。已实测：解压后只用 A、B 两个目录即可完成一次真实传输且哈希一致。

## 8. 实验结果保存

运行脚本自动创建以下目录：

```text
results/
├─ raw/          每次运行一个子目录：input.bin、a.json、b.json、a-window.csv、b-window.csv、summary.json
├─ tables/       summarize_results.py 生成的 summary.csv 与 aggregate.csv
├─ figures/      plot_windows.py 生成的 SVG 窗口曲线
└─ README.md     实验环境、命令和结果说明
```

原始日志要保留配置和输入文件哈希。图表可以重新生成，不能只提交图片而没有可追溯的原始数据。

`results/` 默认被 `.gitignore` 忽略，提交材料时需要单独打包原始数据，或在 `results/README.md` 中给出重新生成全部数据的完整命令。
