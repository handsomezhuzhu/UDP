# ack-policy Specification

## Purpose

规定接收方何时、以何种方式发送确认：立即 ACK、延迟 ACK、捎带 ACK，以及无论延迟策略如何都必须立即确认的事件，并让 ACK 行为可配置、可观测。

## Requirements

### Requirement: 延迟 ACK 由 ack_delay_ms 控制

端点 SHALL 读取 `timer.ack_delay_ms`（毫秒）作为延迟 ACK 的最长推迟时间；命令行 `--ack-delay-ms N` 给出时 SHALL 覆盖配置值。取值为 0 时端点 SHALL 对每个 DATA 立即确认，行为与引入延迟 ACK 之前一致。

#### Scenario: 默认配置保持立即 ACK
- **WHEN** 配置中 `ack_delay_ms` 为 0 且未给出 `--ack-delay-ms`
- **THEN** 接收方每收到一个 DATA 就在同一轮事件循环内发出确认，`delayed_acks` 为 0

#### Scenario: 命令行覆盖配置
- **WHEN** 配置中 `ack_delay_ms` 为 0，命令行给出 `--ack-delay-ms 10`
- **THEN** 端点按 10 ms 的延迟 ACK 策略运行，运行摘要中记录的延迟取值为 10

### Requirement: 延迟 ACK 取值校验

端点 SHALL 拒绝不满足 `0 <= ack_delay_ms <= 500` 或不满足 `ack_delay_ms < min_rto_ms` 的配置，并在开始握手前以错误退出，不得静默截断或忽略。

#### Scenario: 超出上限被拒绝
- **WHEN** 配置文件中 `ack_delay_ms` 为 600
- **THEN** 加载配置失败，错误信息指出 `ack_delay_ms` 的合法范围

#### Scenario: 不小于最小 RTO 被拒绝
- **WHEN** `min_rto_ms` 为 200 且 `ack_delay_ms` 为 200
- **THEN** 加载配置失败，错误信息指出 `ack_delay_ms` 必须小于 `min_rto_ms`

#### Scenario: 命令行非法值被拒绝
- **WHEN** 命令行给出 `--ack-delay-ms -1`
- **THEN** 进程以参数错误退出，不建立连接

### Requirement: 按序 DATA 的确认可被推迟

当 `ack_delay_ms > 0` 且 ARQ 模式为 GBN 或 SR 时，接收方对推进了 `rcv_nxt` 的按序 DATA SHALL 推迟发送独立 ACK；累计两个未确认的按序 DATA 时 SHALL 立即发送一个累计 ACK；最早一个未确认 DATA 到达后经过 `ack_delay_ms` 仍未发送确认时 SHALL 发送独立 ACK。

#### Scenario: 两个按序 DATA 合并为一个 ACK
- **WHEN** `ack_delay_ms` 为 10，接收方连续收到序号 n 与 n+1 的按序 DATA
- **THEN** 接收方只发送一个 `ack_number = n+2` 的 ACK，`delayed_acks` 加 1

#### Scenario: 单个 DATA 在延迟到期后被确认
- **WHEN** `ack_delay_ms` 为 10，接收方收到一个按序 DATA 后 10 ms 内没有其它 DATA 到达，本端也没有 DATA 要发送
- **THEN** 接收方在到达后约 10 ms 发送独立 ACK，确认不会因延迟策略被遗漏

### Requirement: 特定事件必须立即确认

无论 `ack_delay_ms` 取值，接收方在下列事件发生时 SHALL 在同一轮事件循环内发送 ACK，并清除挂起的延迟：收到乱序 DATA、重复 DATA、填补已有缺口的 DATA、FIN、零窗口探测，需要发送窗口更新，以及文件交付后的 linger 阶段收到重传。

#### Scenario: 乱序 DATA 立即产生重复 ACK
- **WHEN** `ack_delay_ms` 为 10，接收方期望序号 n 却收到 n+1
- **THEN** 接收方立即发送 `ack_number = n` 的 ACK（SR 模式携带标记 n+1 的 SACK 位图）；发送方收到的重复 ACK 序列与 `ack_delay_ms` 为 0 时相同，快速重传判定不受影响

#### Scenario: 填补缺口立即确认
- **WHEN** `ack_delay_ms` 为 10，SR 接收方已缓存 n+1 后收到缺失的 n
- **THEN** 接收方立即发送 `ack_number = n+2` 的 ACK

#### Scenario: FIN 立即确认
- **WHEN** `ack_delay_ms` 为 10，接收方收到对端 FIN
- **THEN** 接收方立即确认 FIN，关闭流程耗时不因延迟 ACK 增加

### Requirement: 捎带优先于独立延迟 ACK

当存在挂起的确认且本端在同一轮事件循环中有 DATA 发出时，端点 SHALL 把确认捎带在该 DATA 上，并清除挂起的延迟，不再额外发送独立 ACK。

#### Scenario: 双向传输中确认被捎带
- **WHEN** `ack_delay_ms` 为 10，双向同时传输，接收方收到一个按序 DATA 后本端立即有 DATA 要发送
- **THEN** 该 DATA 的 `ack_number` 覆盖刚收到的报文，之后不再为它发送独立 ACK

### Requirement: 停等模式不使用延迟 ACK

当 ARQ 模式为停等时，端点 SHALL 忽略 `ack_delay_ms`，对每个 DATA 立即确认。

#### Scenario: 停等模式下立即确认
- **WHEN** `--mode stop` 且 `ack_delay_ms` 为 10
- **THEN** 接收方对每个 DATA 立即发送 ACK，`delayed_acks` 为 0

### Requirement: 延迟 ACK 不影响可靠性与互通

启用延迟 ACK 时，文件 SHALL 在无丢包、丢包、乱序场景下完整送达且 SHA-256 校验通过；报文格式、握手选项 SHALL 保持不变，启用与未启用延迟 ACK 的端点 SHALL 能相互传输。

#### Scenario: 丢包场景下传输完整
- **WHEN** 使用 `configs/loss-1pct.json`、SR + Reno、`ack_delay_ms` 为 10 传输 256 KiB 文件
- **THEN** 接收文件的 SHA-256 与发送文件一致

#### Scenario: 与未启用延迟 ACK 的端点互通
- **WHEN** A 端 `ack_delay_ms` 为 0，B 端 `ack_delay_ms` 为 10，双向同时传输
- **THEN** 两个方向的文件都完整送达

### Requirement: 延迟 ACK 可观测

运行摘要 SHALL 包含接收方向的 `delayed_acks`（被推迟或合并的确认次数）和 `ack_packets_sent`，以及本次运行生效的 `ack_delay_ms`；`summarize_results.py` 的汇总输出 SHALL 包含这些字段。

#### Scenario: 启用延迟 ACK 后独立 ACK 数下降
- **WHEN** 无丢包、SR、256 KiB 文件，分别以 `ack_delay_ms` 为 0 和 10 运行
- **THEN** 后者接收方的 `ack_packets_sent` 明显少于前者，且 `delayed_acks` 大于 0

#### Scenario: 汇总输出包含新字段
- **WHEN** 对包含延迟 ACK 运行结果的目录执行 `summarize_results.py`
- **THEN** 输出 CSV 含 `ack_delay_ms` 与 `delayed_acks` 列
