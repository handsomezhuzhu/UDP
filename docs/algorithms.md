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

**快速重传必须重发整个窗口**，不能只重发 `send_base`。GBN 接收方丢弃所有乱序报文，三个重复 ACK 同时证明了「基准报文丢失」和「其后报文都被丢弃」。只补发基准报文的话，接收方前进一个报文后会再次卡在它已经丢弃的数据上，只能等超时。实测：1% 丢包下只重发基准报文是 606 KB/s（每个丢失都要等 RTO），重发整个窗口后是 22.5 MB/s，超时数为 0。

这也说明为什么 GBN 的重传代价随丢包率上升得比 SR 快：一次丢失要重发整个窗口，而 SR 只重发那一个报文。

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

默认 `ack_delay_ms = 0`，每个 DATA 都立即 ACK。`ack_delay_ms > 0` 时接收方启用延迟 ACK（`src/rudp/file_transfer.py` 的 `TransferSession`），状态由三个变量表示：

- `ack_urgent`：本轮循环必须发出 ACK；
- `ack_deferred`：已收到但尚未确认的按序 DATA 个数；
- `ack_deadline`：第一个被推迟的 DATA 最晚的确认时刻（收到时刻 + `ack_delay_ms`）。

可以推迟的只有「按序到达」的 DATA：`receive_next` 恰好前进一个序号，且 SR 处理前后都没有乱序缓存。下列事件一律置 `ack_urgent`，立即确认：

1. 乱序、重复 DATA（前进量为 0），让发送方及时看到重复 ACK 和 SACK；
2. 填补缺口的 DATA（前进量大于 1）或仍留有乱序缓存的 DATA；
3. FIN、PROBE；
4. 接收窗口从 0 恢复或增长超过两个报文的窗口更新。

主循环每一轮按下面的顺序决定 ACK：

```text
if 本轮发出了自己的 DATA:            # ack_number 已捎带
    清除 ack_urgent / ack_deferred / ack_deadline
elif ack_urgent or ack_deferred >= 2 or now >= ack_deadline or 文件已收齐:
    发送独立 ACK 并清除状态
```

每次发送 ACK 前先释放到期的 backlog，ACK 通告的是消费后的窗口。按序交付的记录立即写入文件组装器，`FILE_END` 到达时先校验摘要并落盘，之后才可能被确认，因此落盘失败不会被发送方当作交付成功。等待超时 `_next_wait()` 会把 `ack_deadline` 纳入最近截止时间，因此单独到达的 DATA 最多被推迟约 `ack_delay_ms`，ACK 不会因为延迟策略丢失。合并两个 DATA 或计时器到期发出的 ACK 计入 `delayed_acks`；捎带不计入。

两条约束保证延迟 ACK 不破坏可靠性：`ack_delay_ms` 必须小于 `min_rto_ms`，推迟的 ACK 不会触发发送方误超时；停等模式（`--mode stop`）忽略该值，因为窗口只有一个报文，推迟 ACK 只会让每个报文多等 `ack_delay_ms`。双方的 `ack_delay_ms` 可以不同，握手不协商该值。

### 6.2 三个重复 ACK

当发送方连续收到三个携带相同 `ack_number` 且没有新的 SACK 进展的 ACK 时，判断累计 ACK 对应的下一个报文可能丢失：

1. 重传 `ack_number` 对应的未确认报文。
2. 调用拥塞控制的快速重传事件。
3. 清零重复 ACK 计数，等待 ACK 推进。
4. 同一个 `ack_number` 在没有新进展时不能无限触发快速重传。

只有不携带数据的纯 ACK 才计入重复 ACK：双向传输时同一批 DATA 会捎带完全相同的 `(ack_number, sack_bitmap)`，若也计数，无丢包时就会触发虚假快速重传（与 RFC 5681 的定义一致）。捎带的 ACK 同样携带当前 SACK 位图。

SR 中如果 SACK 已经明确指出更早缺口，优先重传最早未确认且没有被确认的报文。

## 7. RTT、RTO 和 Karn 算法

### 7.1 RTT 样本

发送方只使用「未被重传报文」的确认来更新 RTT。若报文发生过重传，收到它的 ACK 时不采集 RTT 样本，这就是 Karn 算法，避免无法判断 ACK 对应哪一次发送。

实现见 `src/rudp/rto.py`：`RttEstimator.sample()` 只由从未重传过的报文段调用（`retransmission_count == 0`），退避由 `backoff()` 单独处理。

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

接收端每次发送 ACK 时携带 `rwnd`。应用层消费缓存数据后，如果新窗口足够让对端继续发送，就发送窗口更新 ACK。

实现（`src/rudp/file_transfer.py`）把「已交付但应用尚未消费」的字节也计入接收缓存：`TransferSession.backlog` 保存已按序交付、但被消费者延迟处理的记录，`ReceiveWindow` 同时统计 backlog 和 SR 乱序缓存，因此 `rwnd` 反映的是真实剩余空间，而不是只统计乱序包。

窗口更新规则为：

```text
if previous_rwnd == 0:                       send_window_update()
elif previous_rwnd < MSS <= rwnd:            send_window_update()
elif rwnd - previous_rwnd >= threshold:      send_window_update()
```

第三条的 `threshold` 取 `max(1, min(2 * MSS, capacity // 2))`。这里有两处容易写错：

1. **阈值必须能被达到**。经典规则是「增长两个 MSS」，但如果接收缓存本身就小于两个 MSS，窗口永远增长不到这个量，更新 ACK 就永远不发。所以阈值要按缓存容量封顶。
2. **必须处理「窗口非零但装不下下一条记录」的情形**。缓存刚好等于一个记录大小时，接收方通告的往往是个非零但不够的值（例如 447 字节，而下一条记录 512 字节）。此时不能只靠「从零窗口恢复」这一条规则，而要在窗口重新能容纳一个完整报文时（`previous < MSS <= rwnd`）立即更新。

上述两条缺失时会出现真实死锁：发送方被非零但过小的窗口阻塞，探测定时器又只在 `peer_rwnd == 0` 时启动，双方都健康却只能等到空闲超时。这个死锁是随机化模糊测试（`scripts/fuzz_transfer.py`）发现的。

`transport.consumer_delay_ms`（CLI 为 `--read-delay-ms`）让已交付记录在 backlog 中停留指定毫秒，用来模拟「接收方应用读得慢」的实验场景；对端因此会看到 `rwnd` 收缩、甚至降到一个 MSS 以下而暂停发送。

### 8.1 零窗口探测

```text
if send_blocked_by_window() and has_more_to_send() and probe_timer.expired():
    send PROBE | ACK with no payload
    probe_timer.restart()
```

其中：

```text
send_blocked_by_window = peer_rwnd <= 0
                         or (pending_queue and len(pending_queue[0]) > peer_rwnd)
has_more_to_send       = pending_queue or outstanding or (outbound file not finished)
```

第二个条件覆盖「窗口非零但装不下队首报文、且没有在途数据」：此时不会再有 ACK 返回，若恰好丢失了重新打开窗口的那条窗口更新 ACK，只有探测能恢复。探测包不占用数据序号、不增加 `bytes_in_flight`，但必须携带当前 ACK。本实现使用固定 1 s 间隔；若窗口在探测间隔内被窗口更新 ACK 打开，发送方不会等到探测就能继续发送。

两个判定都必须包含额外的条件：

- `has_more_to_send` 要包含「本地还有未读完的文件」，因为窗口可能在「确认了最后一个在途报文」的那个 ACK 上归零，此时队列和 `outstanding` 都为空，但文件远未传完；
- `send_blocked_by_window` 不能只判断 `peer_rwnd == 0`，非零但装不下下一条记录的窗口同样阻塞发送，且更需要探测，因为没有任何数据在途会触发重传定时器。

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

### 9.5 测量 Tahoe 与 Reno 的差异需要注意什么

两者的差异只有一处：快速重传之后 `cwnd` 是降到 1 MSS（Tahoe）还是降到 `ssthresh + 3 MSS` 并进入快速恢复（Reno）。这个差异的代价与「传输总时间 / RTT」成反比。

本项目的实测结论（详见 [测试规范](./testing.md) 的对比实验一节）：

| 链路 | Tahoe | Reno | 结论 |
| --- | ---: | ---: | --- |
| 本机回环（RTT ≈ 0），5% 丢包 | 7.28 MB/s（中位） | 6.9 MB/s（中位） | 分不开，差异在噪声内 |
| 40 ms 单向时延 + 5% 丢包（矩阵 `T3-cc-*`） | 22092 B/s（中位，σ=19） | 22743 B/s（中位，σ=58） | Reno 高 2.9%，两组样本无重叠 |

解释：差异只体现在快速重传之后。回环上传输只经历几个往返，Tahoe 降回 1 MSS 后慢启动几个往返就补回来，窗口从未成为瓶颈；而 RTT 达到 80 ms 时，每个往返的窗口大小直接决定吞吐量，Tahoe 的「降回 1 MSS」代价就显现出来。

要得到可解释的曲线，需要满足：

1. 链路 RTT 远大于传输时间，让每个 RTT 的窗口大小真正限制吞吐量；
2. 制造多次丢包，而不是一次；
3. 用 `--trace` 导出 `cwnd` 序列，直接对比两条曲线的收敛过程，而不是只比总耗时。

把回环数据写成「Reno 更快」是不成立的；反过来，只写「高时延下 Reno 更快」而不说明链路条件同样不完整。两组数据都应给出。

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
