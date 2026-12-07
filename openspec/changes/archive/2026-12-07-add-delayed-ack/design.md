# Design

## Context

动机见 proposal.md「Why」，行为契约见 `specs/ack-policy/spec.md`。

现状（`src/rudp/file_transfer.py`）：

- 确认由布尔量 `ack_pending` 驱动。`_on_packet` 在收到 DATA / FIN / PROBE 时置位，`_maybe_send_window_update` 在窗口重新打开时置位。
- `run()` 每轮先调用 `_flush_new_data()`，有新 DATA 发出就把 `ack_pending` 清零（ACK 已经捎带在 DATA 头里），否则立即 `_send_ack()`。
- `_linger()` 有自己的小循环，每收到 DATA/FIN 都立即确认。
- `_next_wait()` 汇总重传定时器、零窗口探测和慢消费者 backlog 的截止时间，决定 `recvfrom` 等多久。
- 发送方 `CongestionController.on_new_ack(acked_bytes)` 按确认字节增长 `cwnd`；重复 ACK 判定使用 `(ack_number, sack_bitmap)` 签名。

所以「何时发 ACK」只在 `run()` 的一个位置决定，延迟 ACK 可以在这里集中实现，不需要改 ARQ 状态机。

## Goals / Non-Goals

**Goals:**

- 只改传输引擎中的确认时机，ARQ 状态机、报文格式、握手不动。
- 延迟定时器加入现有的 `_next_wait()` 截止时间计算，不引入线程。
- 默认值 0 时代码路径与现在等价，保证 86 个现有测试不受影响。

**Non-Goals:**

- 不把 ACK 策略抽成独立类或可插拔策略（只有两种策略，过早抽象）。
- 不修改 `_linger()` 的立即确认语义。

## Decisions

### D1：用「紧急 / 可延迟」两级取代单一 `ack_pending`

把布尔量 `ack_pending` 换成两个状态：

- `ack_urgent: bool`：必须本轮发送。乱序、重复、填补缺口、FIN、PROBE、窗口更新都置这一位。
- `ack_deferred_count: int` 与 `ack_deadline: float | None`：可延迟的按序 DATA 数量和最早一个的截止时间。

`run()` 中的判定：

```text
if flushed_new_data:            # 已捎带
    clear all
elif ack_urgent or deferred_count >= 2 or (deadline and now >= deadline):
    if deferred_count >= 2: metrics.delayed_acks += 1   # 合并发生
    send_ack(); clear all
```

**为什么不用单一计数器 + 时间戳**：紧急事件需要无条件立即发送，单独一位最直观，也便于测试断言「乱序时没有被延迟」。

**备选**：在 `_on_data` 里直接调用 `_send_ack()`。放弃，因为会绕过捎带逻辑，双向传输时 ACK 数反而增加。

### D2：如何判断「按序」

`_on_data` 已经记录 `expected_before = receive_next`。判定规则：

- `receive_next` 恰好前进一个序号，且（SR 模式下）`receiver.buffered_bytes == 0`、处理前也没有缓存 → 可延迟。
- `receive_next` 前进超过一个序号（填补了缺口）→ 紧急。
- 前进一个序号但 SR 仍有乱序缓存（只填补了部分缺口）→ 紧急，发送方需要及时看到新的 SACK 位图。
- 其余情况（乱序、重复，前进量为 0）→ 紧急。

前进量与 `buffered_bytes` 都是引擎已经在用的公开量，不需要读取 SR 内部结构；GBN 下前进量恒为 0 或 1，规则自然成立。

### D3：停等模式直接短路

`self.effective_ack_delay = 0 if mode == "stop" else ack_delay_ms / 1000`。所有延迟逻辑只看 `effective_ack_delay`，停等模式完全走原路径。

**为什么**：停等在途只有一个报文，延迟 ACK 只会给每个报文加 `ack_delay_ms` 而没有合并收益。这正是 TCP 中 Nagle 与延迟 ACK 交互的经典问题，报告中可以作为讨论点，但不应作为默认行为。

### D4：`delayed_acks` 的口径

只在「一个 ACK 确认了 ≥2 个按序 DATA」或「因定时器到期才发送」时加 1。被捎带吸收的确认不计入（已由现有 piggyback 逻辑覆盖，单独计会和 `ack_packets_sent` 的下降重复统计）。

### D5：校验放在 `config._validate`，上限 500 ms 且小于 `min_rto_ms`

上限保证实验配置错误时尽早失败；小于 `min_rto_ms` 保证发送方 RTO 一定大于接收方最长延迟，避免虚假超时。CLI 覆盖值走同一个校验函数（构造替换后的 `TimerConfig` 再校验），不重复写规则。

### D6：配置与实验

新增 `configs/delayed-ack.json`（在 `loss-1pct.json` 基础上 `ack_delay_ms: 10`），在 `configs/matrix.json` 增加 `T9-delayed-ack-sr` 场景，与现有 `T1-loss-1pct-sr` 直接对比。运行摘要写出生效的 `ack_delay_ms`，`summarize_results.py` 增加 `ack_delay_ms`、`delayed_acks` 两列。

## Risks / Trade-offs

- [延迟 ACK 增加 RTT 样本，RTO 略升] → 延迟上限小于 `min_rto_ms`；报告中如实给出 RTT 均值变化。
- [窗口末尾奇数个报文要等满 `ack_delay_ms`，小文件吞吐可能下降] → 这是延迟 ACK 的固有代价，实验需同时报告吞吐与 ACK 数，不只报告有利的一面。
- [SR 下 SACK 位图签名变化，延迟合并可能改变重复 ACK 序列] → 乱序/缺口一律紧急确认（D2），重复 ACK 序列与关闭延迟时相同；集成测试覆盖 1% 丢包与 10% 乱序。
- [Windows 下 `socket.settimeout` 精度约 15 ms，10 ms 延迟可能实际为 ~15 ms] → 测试只断言「ACK 数下降」和「文件完整」，不断言精确的毫秒级时间。

## Migration Plan

默认 `ack_delay_ms = 0`，现有配置与结果不变。回滚只需把配置改回 0。现有 6 个配置文件已含该字段，无需修改。
