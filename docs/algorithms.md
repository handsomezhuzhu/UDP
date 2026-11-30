# 核心算法与伪代码

## 1. 记号

本文使用以下记号：

| 记号 | 含义 |
| --- | --- |
| `MSS` | 一个 DATA 报文可携带的最大应用数据字节数 |
| `snd_una` | 最早尚未被累计确认的序号，即 `send_base` |
| `snd_nxt` | 下一个尚未分配的序号，即 `send_next` |
| `rcv_nxt` | 接收方下一个期望序号 |
| `rwnd` | 对端通告的接收窗口，单位为字节 |
| `cwnd` | 本地拥塞窗口，单位为字节 |
| `flight` | 尚未确认的数据字节数 |
| `W` | 当前允许的最大可靠报文数 |

所有序号判断使用 [协议规范](./protocol.md) 的模 `2^32` 比较，伪代码中的 `before(a, b)` 不是普通整数 `<`。

## 2. 公共发送规则

无论使用哪种 ARQ，发送新数据都必须满足：

```text
effective_bytes = min(peer_rwnd, cwnd)
send_budget = effective_bytes - bytes_in_flight
```

此外还要满足可靠报文窗口限制：

```text
outstanding_packet_count < W
```

发送循环：

```text
flush_new_data(now):
    while pending_queue is not empty:
        if bytes_in_flight >= min(peer_rwnd, cwnd):
            break
        if outstanding_packet_count >= W:
            break

        record = pending_queue.peek()
        segment = make_segment(record, sequence_number=send_next)
        packet = make_data_packet(segment, ack=rcv_nxt, sack=sack_bitmap())
        udp_send(packet)

        outstanding[send_next] = TxSegment(
            packet=packet,
            first_sent_at=now,
            last_sent_at=now,
            payload_length=segment.length,
            retransmission_count=0
        )
        send_next = send_next + 1 (mod 2^32)
        bytes_in_flight += segment.length
        pending_queue.consume(segment)
```

控制报文 SYN 和 FIN 也要占用序号，但不计入应用 `bytes_in_flight`；它们有自己的控制定时器。

`pending_queue` 必须一次填充到当前有效窗口，而不是每轮只取一条记录。实现中若每轮只排队一条，发送方将永远只有一个报文在途：滑动窗口、`cwnd` 增长和延迟 ACK 的「每两个报文一次确认」全部失效，吞吐量被锁死在「一个报文一个 RTT」。`TransferSession._flush_new_data()` 因此按 `min(peer_rwnd, window_packets × MSS)` 预填队列。

## 3. 停等协议

停等模式只允许一个可靠报文处于未确认状态。

```text
W = 1
send_base = send_next
```

发送方流程：

1. 从应用队列取一个片段，发送 `DATA(seq=send_next)`。
2. 启动 RTO 定时器。
3. 收到使用序号回绕比较判断为推进了 `send_base` 的 ACK 后，删除缓存并发送下一个片段。
4. 定时器到期后用原序号重传。
5. 重复 ACK 或旧 ACK 不改变发送状态。

接收方收到 DATA：

```text
if packet.seq == rcv_nxt:
    deliver(packet.payload)
    rcv_nxt = rcv_nxt + 1
    send ACK(ack=rcv_nxt)
elif before(packet.seq, rcv_nxt):
    send ACK(ack=rcv_nxt)       # 重复数据
else:
    send ACK(ack=rcv_nxt)       # 停等模式不接受乱序
```

停等模式首先验证报文校验、序号、重复包和超时器，不能为了追求吞吐量跳过这个基线。

## 4. Go-Back-N

### 4.1 发送方

GBN 只为 `send_base` 维护一个重传计时器。收到累计 ACK 后，窗口整体滑动。

```text
on_gbn_ack(ack, now):
    if before(ack, send_base):
        return OLD_ACK

    if ack == send_base:
        duplicate_ack_count += 1
        if duplicate_ack_count == 3:
            congestion.on_fast_retransmit()
            retransmit(send_base, reason=FAST_RETRANSMIT)
        return DUPLICATE_ACK

    if before(send_next, ack):
        return INVALID_ACK

    newly_acked_bytes = 0
    seq = send_base
    while before(seq, ack):
        segment = outstanding.remove(seq)
        newly_acked_bytes += segment.payload_length
        if segment.retransmission_count == 0:
            rtt.observe(now - segment.first_sent_at)
        seq = seq + 1

    send_base = ack
    bytes_in_flight -= newly_acked_bytes
    duplicate_ack_count = 0
    congestion.on_new_ack(newly_acked_bytes, now)
    restart_base_timer_if_needed()
    return PROGRESS
```

`ack_number` 是下一个期望序号，因此 ACK=ack 代表 `[send_base, ack)` 中的报文已确认。第一次 ACK 推进时，必须正确处理 `send_base` 等于 `ack` 的边界。

### 4.2 接收方

```text
on_gbn_data(packet):
    if packet.seq == rcv_nxt:
        deliver(packet.payload)
        rcv_nxt = rcv_nxt + 1
        send_ack(ack=rcv_nxt)
    else:
        # 乱序或重复数据都不交付
        send_ack(ack=rcv_nxt)
```

### 4.3 超时处理

```text
on_gbn_timeout(now):
    congestion.on_timeout()
    for seq in outstanding from send_base to send_next:
        retransmit(outstanding[seq], reason=TIMEOUT)
    rto.backoff()
    restart_base_timer()
```

GBN 的重传量可能包含已经到达接收方的后续报文，这正是和 SR 做性能对比的重点。

## 5. Selective Repeat

### 5.1 接收窗口

SR 接收方维护 `rcv_nxt` 和乱序缓存。有效接收区间为：

```text
[rcv_nxt, rcv_nxt + W)
```

处理逻辑：

```text
on_sr_data(packet, now):
    if before(packet.seq, rcv_nxt):
        # 已经交付过或已经滑过窗口
        send_ack_with_sack()
        return DUPLICATE

    if not in_receive_window(packet.seq):
        send_ack_with_sack()
        return OUT_OF_WINDOW

    if packet.seq in receive_buffer:
        send_ack_with_sack()
        return DUPLICATE

    receive_buffer[packet.seq] = RxSegment(packet.payload, now)
    receive_buffer_bytes += packet.payload_length

    while rcv_nxt in receive_buffer:
        segment = receive_buffer.remove(rcv_nxt)
        deliver(segment.payload)
        receive_buffer_bytes -= segment.payload_length
        rcv_nxt = rcv_nxt + 1

    send_ack_with_sack()
    return ACCEPTED
```

接收方交付应用层的顺序始终是 `rcv_nxt` 的顺序。乱序缓存只能用于等缺失报文到达，不能直接交付。

### 5.2 SACK 生成

```text
make_sack_bitmap():
    bitmap = 0
    for i in range(0, 32):
        seq = rcv_nxt + 1 + i
        if seq in receive_buffer:
            bitmap |= (1 << i)
    return bitmap
```

累计 ACK 推进后重新计算位图，不能把旧位图左移后直接复用，因为中间可能有多个连续报文被一次性释放。

### 5.3 发送方 ACK 处理

```text
on_sr_ack(packet, now):
    newly_acked = []

    if before(packet.ack_number, send_base):
        return OLD_ACK
    if before(send_next, packet.ack_number):
        return INVALID_ACK

    # 先处理累计 ACK
    seq = send_base
    while before(seq, packet.ack_number):
        if seq in outstanding and not outstanding[seq].acknowledged:
            outstanding[seq].acknowledged = true
            newly_acked.append(outstanding[seq])
        seq = seq + 1

    # 再处理 SACK。bit i 对应 ack_number + 1 + i
    for i in range(0, 32):
        if packet.sack_bitmap & (1 << i):
            seq = packet.ack_number + 1 + i
            if seq in outstanding and not outstanding[seq].acknowledged:
                outstanding[seq].acknowledged = true
                newly_acked.append(outstanding[seq])

    for segment in newly_acked:
        if segment.retransmission_count == 0:
            rtt.observe(now - segment.first_sent_at)
        bytes_in_flight -= segment.payload_length
        congestion.on_new_ack(segment.payload_length, now)

    while send_base in outstanding and outstanding[send_base].acknowledged:
        outstanding.remove(send_base)
        send_base = send_base + 1

    update_duplicate_ack_counter(packet.ack_number, newly_acked)
    schedule_missing_segments(packet)
```

在途字节的定义必须与 ACK 处理一致。收到 SACK 后，被 SACK 确认的报文不再占用 `bytes_in_flight`，但如果累计 ACK 尚未推进，`send_base` 仍然不能滑过缺失报文。

### 5.4 SR 超时

```text
on_sr_timeout(seq, now):
    segment = outstanding[seq]
    if segment.acknowledged:
        return

    # 同一轮定时器检查中只调用一次 on_timeout；多个到期报文共用这次减窗。
    congestion.on_timeout_once_per_timer_round()
    retransmit(segment, reason=TIMEOUT)
    segment.retransmission_count += 1
    segment.last_sent_at = now
    rto.backoff()
```

每个未确认报文可以独立计时，也可以使用最小堆保存 `last_sent_at + rto`。定时器到期后一次处理所有到期报文，但每个报文只触发一次拥塞窗口减小，避免同一轮超时重复执行多次减窗。

## 6. ACK 和快速重传

### 6.1 ACK 发送策略

`ack_delay_ms = 0`（默认）时每个按序到达的 DATA 立即确认，这是 V1 规则。设为正数后启用延迟 ACK：

```text
on_in_order_data(now):
    pending_ack_segments += 1
    if ack_delay == 0 or not delivered or pending_ack_segments >= 2 or rwnd == 0:
        send_ack_now()
    elif ack_deadline is None:
        ack_deadline = now + ack_delay
```

四条立即确认的例外都有明确理由：

1. `ack_delay == 0` 即关闭该优化。
2. 乱序或重复报文必须立刻 ACK：发送方的快速重传依赖连续重复的累计 ACK，延迟会掩盖缺口。
3. 已累计两个按序报文，达到「每两个 DATA 一次 ACK」的上限。
4. 接收窗口降到 0，必须让发送方立刻知道要停。

ACK 不能因为延迟策略丢失：`ack_deadline` 参与 `next_wait()` 的计算，事件循环最迟在到期时发送；等待窗口结束进入 `linger` 阶段前也会先把挂起的 ACK 冲刷出去，否则传输的最后一个 `FILE_END` 会等到对端重传。配置校验要求 `ack_delay_ms < min_rto_ms`，避免延迟本身就触发重传。

延迟 ACK 的收益取决于 RTT 与延迟的相对大小，本仓库的实测结果可以直接写进报告：

| 链路 | 立即 ACK | 40 ms 延迟 ACK | 现象 |
| --- | ---: | ---: | --- |
| 本机回环（RTT ≈ 0） | 17.5 MB/s，ACK/DATA = 1.00 | 8.7 MB/s，ACK/DATA = 0.51 | ACK 减半，但延迟成了瓶颈，吞吐量腰斩 |
| 40 ms 单向时延 | 27.9 KB/s，ACK/DATA = 1.01 | 27.8 KB/s，ACK/DATA = 0.60 | ACK 减少 40%，吞吐量几乎不变 |

结论：延迟 ACK 的收益在「延迟远小于 RTT」的链路上才体现；在回环这种 RTT 接近零的环境里，它只会推迟窗口推进。实验中必须注明所用链路，否则「延迟 ACK 减少 ACK 数量」这一结论无法解释吞吐量的变化。

### 6.2 三个重复 ACK

判断依据只有一个：**累计 ACK 是否推进**。凡是 `ack_number` 与当前 `send_base` 相同、且没有推进 `send_base` 的 ACK，都计为一个重复 ACK，无论它的 SACK 位图是否报告了新的乱序数据。

这一点容易写错。若把「SACK 有新进展」当成「有新数据被确认」而清零计数，计数器永远到不了 3，快速重传一次也不会触发，重传全部退化为等超时。本仓库早期版本正是如此，导致：

| 现象 | 后果 |
| --- | --- |
| `fast_retransmits` 恒为 0 | Tahoe 与 Reno 的实测结果完全相同，因为两者唯一的差异就是快速重传后的处理 |
| 恢复完全依赖 RTO | 5% 丢包下 SR 吞吐量只有 154 KB/s，修复后为 558 KB/s |

修复后同一 ACK 签名只允许触发一次快速重传（`fast_retransmitted_for` 记住已重传的 `ack_number`），避免重复 ACK 引起重传风暴。

当发送方连续收到三个携带相同 `ack_number` 的 ACK 时，判断累计 ACK 对应的下一个报文可能丢失：

1. 重传 `ack_number` 对应的未确认报文。
2. 调用拥塞控制的快速重传事件。
3. 清零重复 ACK 计数，等待 ACK 推进。
4. 同一个 `ack_number` 在没有新进展时不能无限触发快速重传。

SR 中如果 SACK 已经明确指出更早缺口，优先重传最早未确认且没有被确认的报文。

## 7. RTT、RTO 和 Karn 算法

### 7.1 RTT 样本

发送方只使用“未被重传报文”的确认来更新 RTT。若报文发生过重传，收到它的 ACK 时不采集 RTT 样本，这就是 Karn 算法，避免无法判断 ACK 对应哪一次发送。

### 7.2 平滑估计

第一次有效样本为 `R` 时：

```text
SRTT = R
RTTVAR = R / 2
RTO = SRTT + 4 * RTTVAR
```

后续样本为 `R` 时：

```text
RTTVAR = (1 - beta) * RTTVAR + beta * abs(SRTT - R)
SRTT = (1 - alpha) * SRTT + alpha * R
RTO = SRTT + 4 * RTTVAR
```

推荐 `alpha = 1/8`、`beta = 1/4`，并限制：

```text
RTO_MIN = 200 ms
RTO_MAX = 3 s
INITIAL_RTO = 1 s
```

这些值是实验起点，不是协议正确性的前提。高延迟场景需要在报告中说明参数改变。

### 7.3 指数退避

超时后：

```text
RTO = min(2 * RTO, RTO_MAX)
```

确认取得新的发送进展后，再使用新的 RTT 样本恢复 RTO 估计。快速重传不必增加 RTO，除非之后发生真正超时。

## 8. 流量控制

接收缓存容量为 `receive_capacity`，当前已缓存字节为 `receive_buffer_bytes`：

```text
rwnd = max(receive_capacity - receive_buffer_bytes, 0)
```

接收端每次发送 ACK 时携带 `rwnd`。应用层消费缓存数据后，如果新窗口大于最近通告窗口的一半，或者从零窗口恢复，发送窗口更新 ACK。

实现（`src/rudp/file_transfer.py`）把「已交付但应用尚未消费」的字节也计入接收缓存：`TransferSession.backlog` 保存已按序交付、但被消费者延迟处理的记录，`_buffered_bytes()` 返回 `backlog_bytes + SR 乱序缓存`，因此 `rwnd` 反映的是真实剩余空间，而不是只统计乱序包。

窗口更新规则为：

```text
if previous_rwnd == 0 and rwnd > 0:          send_window_update()
elif rwnd - previous_rwnd >= 2 * MSS:        send_window_update()
```

阈值取两个 MSS（本实现为 `2 * max_payload`），避免每消费一条记录就发一个 ACK。窗口更新是普通 ACK，不占序号，也不需要单独定时器。

`transport.consumer_delay_ms`（CLI 为 `--read-delay-ms`）让已交付记录在 backlog 中停留指定毫秒，用来模拟「接收方应用读得慢」的实验场景；对端因此会看到 `rwnd` 收缩、甚至降到一个 MSS 以下而暂停发送。

### 8.1 零窗口探测

```text
if peer_rwnd == 0 and has_more_to_send() and probe_timer.expired():
    send PROBE | ACK with no payload
    probe_timer.restart()
```

探测包不占用数据序号、不增加 `bytes_in_flight`，但必须携带当前 ACK。本实现使用固定 1 s 间隔；若窗口在探测间隔内被窗口更新 ACK 打开，发送方不会等到探测就能继续发送。

`has_more_to_send()` 的判定必须包含「本地还有未读完的文件」，不能只看发送队列：

```text
has_more_to_send = pending_queue or outstanding or (outbound file not finished)
```

原因是窗口可能在「确认了最后一个在途报文」的那个 ACK 上归零。此时 `pending_queue` 和 `outstanding` 都为空，但文件远未传完。如果探测只依赖队列非空，它会在这里停摆，而窗口更新 ACK 一旦丢失就再无补救手段，只能等到空闲超时失败。加上「文件未读完」这个条件后，探测会一直进行到对端重新开窗或传输真正结束。

## 9. 拥塞控制

拥塞窗口和接收窗口共同限制发送速度。建议将 `cwnd`、`ssthresh` 和状态转换写成独立类，便于运行 Tahoe/Reno 对比。

### 9.1 慢启动和拥塞避免

初始参数：

```text
cwnd = 2 * MSS
ssthresh = 16 * MSS
state = SLOW_START
```

新 ACK 确认 `acked_bytes` 后：

```text
if state == SLOW_START:
    cwnd += acked_bytes
    if cwnd >= ssthresh:
        state = CONGESTION_AVOIDANCE

if state == CONGESTION_AVOIDANCE:
    cwnd += max(1, MSS * acked_bytes / cwnd)
```

实现时用整数运算，至少增加 1 字节，避免小窗口下增长停滞。只有新的确认进展能够增加 `cwnd`，重复 ACK 不增加。

### 9.2 Tahoe

```text
on_timeout_or_fast_retransmit:
    ssthresh = max(cwnd / 2, 2 * MSS)
    cwnd = MSS
    state = SLOW_START
```

### 9.3 Reno

超时：

```text
ssthresh = max(cwnd / 2, 2 * MSS)
cwnd = MSS
state = SLOW_START
```

三个重复 ACK：

```text
ssthresh = max(cwnd / 2, 2 * MSS)
cwnd = ssthresh + 3 * MSS
state = FAST_RECOVERY
retransmit(missing_sequence)
```

快速恢复期间每增加一个重复 ACK，临时增加一个 MSS；收到推进累计 ACK 的新 ACK 后：

```text
cwnd = ssthresh
state = CONGESTION_AVOIDANCE
```

如果没有足够的重复 ACK 或实验中 ACK 位图导致重复 ACK 语义不稳定，可以先只实现超时减窗和 Reno 的快速重传，报告中明确限制。

### 9.4 防止过度发送

`cwnd` 可以随确认增长，但一次事件循环发送的数据仍然受 `send_budget` 和最大报文数限制。不得在一个循环中因为连续处理多个 ACK 而无限发送，建议每轮最多补发当前有效窗口内的数据。

## 10. 故障注入

为了验证协议而不是只验证理想网络，故障注入器放在编码和 UDP 发送之间。每个报文经过一次决定：

```text
drop -> duplicate -> corrupt -> delay/reorder -> udp_send
```

故障注入使用固定随机种子，记录每个报文的决定。支持：

- 随机丢包率
- ACK 单独丢包率
- 固定序号丢包
- 固定次数重复
- 延迟范围
- 乱序概率
- Payload 单字节损坏

故障注入器只能影响实际网络发送，不能修改发送缓存中的原始报文。否则重传时无法判断是网络损坏还是缓存已经损坏。
