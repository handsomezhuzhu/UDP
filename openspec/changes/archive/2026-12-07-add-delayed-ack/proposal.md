# Proposal

## Why

课程要求（`docs/course-requirements.md` 第 66 行）把延迟 ACK 列为可选优化，`docs/algorithms.md` 6.1 节也给出了策略，但目前接收方对每个 DATA 都立即回一个独立 ACK。更严重的是，`timer.ack_delay_ms` 已经出现在 `src/rudp/config.py` 和全部 6 个场景配置中并通过校验，却没有任何代码读取它——这是一个「看起来可配置、实际被静默忽略」的选项，与「未实现的能力不得声称具备」的项目约束冲突。

## What Changes

- 让 `timer.ack_delay_ms` 真正生效：取值大于 0 时，接收方对按序到达的 DATA 推迟发送独立 ACK，最多推迟 `ack_delay_ms` 毫秒；每累计两个未确认的按序 DATA 立即发送一次 ACK。
- 以下情况始终立即 ACK，不受延迟影响：乱序 DATA、重复 DATA、使 SACK 缺口被填补的 DATA、FIN、零窗口探测（PROBE）、窗口更新、linger 阶段的重传应答。保证快速重传与零窗口恢复的语义不变。
- 发送方本轮有新 DATA 要发时，挂起的 ACK 继续捎带在 DATA 上，同时清除延迟定时器（沿用现有捎带逻辑）。
- 停等模式（`--mode stop`）下延迟 ACK 不生效：在途只有一个报文，延迟只会让每个报文多等 `ack_delay_ms`，没有可合并的 ACK。
- 配置校验增加上限：`0 <= ack_delay_ms <= 500`，并要求小于 `min_rto_ms`，避免延迟 ACK 触发发送方超时。
- 命令行新增 `--ack-delay-ms N` 覆盖配置值（与 `--read-delay-ms` 的方式一致）。
- 指标新增 `delayed_acks`（因延迟被合并或推迟的 ACK 次数），运行摘要和 `summarize_results.py` 输出包含该字段。
- 新增场景配置 `configs/delayed-ack.json` 与矩阵场景，用于对比实验。
- 默认值保持 `0`，现有场景与测试的行为不变。

### 用于证明效果的实验与指标

- 同一 1% 丢包、SR + Reno、256 KiB 场景下，`ack_delay_ms = 0` 与 `ack_delay_ms = 10` 各跑 3 次。
- 对比接收方 `ack_packets_sent`（预期下降约一半）、`delayed_acks`、goodput 均值/中位数（预期基本不变或略有变化，需如实报告）、`fast_retransmits` 与 `retransmissions`（预期不劣化）。
- 结果通过 `summarize_results.py --aggregate` 输出，作为报告中「延迟 ACK」一节的表格。

### 不在本次范围内

- 握手阶段协商延迟 ACK（延迟 ACK 是接收方本地策略，发送方无需知道，不改变报文格式和选项 TLV）。
- 发送方针对延迟 ACK 的 ABC（Appropriate Byte Counting）调整：现有 `on_new_ack(acked_bytes)` 已按字节增长 `cwnd`，一个 ACK 确认两个报文时增长量不会丢失。
- 自适应延迟（根据 RTT 动态调整延迟时长）、XOR FEC、其它 V6 扩展。

## Capabilities

### New Capabilities

- `ack-policy`: 接收方何时、以何种方式发送确认（立即 ACK、延迟 ACK、捎带 ACK、必须立即确认的事件），以及相关配置与可观测指标。

### Modified Capabilities

（无。仓库目前没有已归档的 OpenSpec 规格。）

## Impact

- 代码：`src/rudp/file_transfer.py`（`ack_pending` 处理、`_next_wait` 增加 ACK 定时器截止时间、`_on_data` 区分按序/乱序）、`src/rudp/config.py`（校验上限）、`src/rudp/metrics.py`（`delayed_acks`）、`src/rudp_endpoint.py`（`--ack-delay-ms`）、`scripts/summarize_results.py`（输出列）。
- 配置：新增 `configs/delayed-ack.json`，`configs/matrix.json` 增加对比场景。
- 文档：`docs/algorithms.md` 6.1 节改为描述实际实现，`docs/README.md` 功能表把延迟 ACK 标为已实现，`docs/testing.md` 增加验收项，`README.md` 参数表，`CHANGELOG.md`。
- 测试：单元测试（配置校验、指标字段）与真实 UDP 集成测试（ACK 数量下降、乱序立即 ACK、无丢包/有丢包下文件完整）。
- 协议：报文格式、选项 TLV 与握手均不变；与旧版本端点互通。
- 依赖：无新增。
