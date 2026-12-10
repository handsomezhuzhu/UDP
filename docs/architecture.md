# 系统架构与模块接口

## 1. 架构原则

实现需要满足以下原则：

1. UDP 只负责数据报收发，可靠性逻辑全部位于项目代码中。
2. 一个连接的发送状态和接收状态分开维护，A→B 与 B→A 可以同时工作。
3. 协议状态只由传输层事件循环修改，应用层不直接修改窗口、ACK 或重传队列。
4. 报文编解码、ARQ、流量控制和拥塞控制之间通过明确接口交互，便于对比停等、GBN 和 SR。
5. 故障注入位于“编码完成、调用 UDP send 之前”，不污染协议算法。
6. 日志和统计从协议状态读取，不能为了记录数据改变协议行为。

## 2. 进程结构

推荐使用一个进程运行一个端点。A、B 使用同一份程序，通过参数选择角色和地址。

```text
                         ┌──────────────────┐
                         │ 应用层           │
                         │ 文件/控制消息    │
                         └────────┬─────────┘
                                  │ tx_queue / rx_queue
                         ┌────────▼─────────┐
                         │ 传输层事件循环   │
                         │ 唯一协议状态所有者│
                         └─┬──────┬───────┬──┘
                           │      │       │
                    ┌──────▼─┐ ┌▼──────┐ ┌▼────────┐
                    │ UDP IO │ │Timer  │ │Metrics  │
                    │ socket │ │Manager│ │Logger   │
                    └────────┘ └───────┘ └─────────┘
                           │
                    ┌──────▼──────┐
                    │ Fault Inject│ 可选
                    └──────┬──────┘
                           │
                         UDP 网络
```

实现可以使用线程、协程或事件驱动库，但必须保持同一原则：协议状态的读写有唯一顺序。最简单的实现是一个接收/定时器事件循环，应用线程只操作线程安全队列。

## 3. 模块职责

| 模块 | 主要职责 | 不负责的内容 |
| --- | --- | --- |
| `endpoint`（`rudp_endpoint.py`） | 解析命令行、加载配置、创建 socket、握手、调用传输引擎 | 不解析 ACK 细节 |
| `wire`（`packet.py`、`checksum.py`） | 按协议规范编码和解码头部、Payload、CRC32 | 不推进发送窗口 |
| `options` | 握手 TLV 选项编解码与协商 | 不做连接状态迁移 |
| `connection` | 维护连接状态、握手、关闭、连接超时 | 不实现具体 ARQ |
| `arq` | 停等、GBN、SR 的发送和接收逻辑 | 不决定 `cwnd` |
| `flow_control` | 计算 `rwnd` 和零窗口探测状态 | 不判断网络拥塞 |
| `congestion_control` | 维护 `cwnd`、`ssthresh` 和拥塞状态 | 不维护接收缓存 |
| `rto` | SRTT/RTTVAR 平滑、Karn 算法、指数退避 | 不决定重传哪些报文 |
| `application`（`records.py`） | 文件切片、文件重组、哈希校验 | 不直接调用 UDP |
| `file_transfer` | 双工事件循环：驱动发送窗口、接收交付、ACK、定时器与探测 | 不定义报文格式 |
| `fault_injector` | 按配置丢包、延迟、重复、乱序、损坏 | 不参与正常协议状态 |
| `metrics` | 记录计数、吞吐量、RTT 和窗口变化 | 不决定发送动作 |

## 4. 连接对象

连接对象保存与一个对端的全部状态。建议拆成连接级状态和方向状态。

### 4.1 连接级状态

```text
ConnectionState
    local_endpoint
    peer_endpoint
    connection_id
    lifecycle_state
    negotiated_options
    last_activity_time
    handshake_retry_count
    close_reason
```

### 4.2 单向发送状态

```text
SendState
    iss                 初始发送序号
    send_base           最早未确认序号
    send_next           下一个可用序号
    pending_queue       应用层待切片队列
    outstanding         序号 -> TxSegment
    bytes_in_flight     尚未确认的数据字节数
    peer_rwnd           对端通告的接收窗口
    cwnd                拥塞窗口，单位为字节
    ssthresh            慢启动阈值，单位为字节
    duplicate_ack_count 当前累计 ACK 的重复次数
    recovery_state      拥塞控制状态
```

### 4.3 单向接收状态

```text
ReceiveState
    irs                 对端初始接收序号
    rcv_nxt              下一个期望序号
    receive_buffer       序号 -> RxSegment
    receive_buffer_bytes 当前缓存字节数
    receive_capacity     接收缓存总容量
    delivered_offset     已交付应用层的字节位置
    ack_urgent/deferred  立即确认或等待合并的 DATA
    last_ack_sent        最近发送的 ACK 值
```

### 4.4 数据包缓存对象

```text
TxSegment
    sequence_number
    encoded_packet
    payload_length
    first_sent_at
    last_sent_at
    retransmission_count
    was_retransmitted
    acknowledged

RxSegment
    sequence_number
    payload
    received_at
```

发送缓存必须保留已经编码好的报文，重传时直接复用同一可靠序号和 Payload。若重传时重新生成序号或改变应用数据，会破坏 ACK 对应关系。

## 5. 事件循环

事件循环每次处理一个事件，处理完成后再决定是否发送新报文。事件来源包括：

| 事件 | 产生方式 |
| --- | --- |
| `APP_SEND` | 应用层向发送队列放入文件记录或控制消息 |
| `UDP_DATAGRAM` | socket 收到数据报 |
| `TIMER_TICK` | 单调时钟到达下一次定时器检查时间 |
| `APP_CLOSE` | 应用层请求关闭连接 |
| `FAULT_RELEASE` | 延迟或乱序故障注入器释放报文 |

推荐的主循环逻辑：

```text
while connection.is_running():
    event = wait_for_socket_or_timer_or_app_queue()

    if event is UDP_DATAGRAM:
        packet = wire.decode(event.bytes)
        if packet is valid:
            connection.on_packet(packet)

    if event is APP_SEND:
        connection.enqueue_application_data(event.record)

    if event is TIMER_TICK:
        connection.on_timer(now=monotonic_clock())

    connection.flush_ack_if_needed()
    connection.flush_retransmissions()
    connection.flush_new_data()
    metrics.flush_periodic_snapshot()
```

同一轮中应先处理接收到的 ACK，再决定发送新数据，避免 ACK 已经释放窗口但发送循环仍使用旧窗口。

### 5.1 实际实现

`src/rudp/file_transfer.py` 的 `TransferSession.run()` 就是上述循环的落地版本，每个 tick 依次执行：

```text
flush_new_data(now)        # 从文件取记录、按 min(rwnd, cwnd) 填充发送窗口
flush_ack_if_needed()      # 有 DATA/FIN/PROBE 到达时立即回 ACK（可捎带在 DATA 上）
finished?                  # 双向都完成则 linger 后返回
receive(next_wait(now))    # 阻塞至下一事件或最近定时器
on_packet(packet, now)     # ACK / DATA / FIN / PROBE / RST 分派
on_timers(now)             # 重传、RTO 退避、零窗口探测
```

关键点：

1. 一个循环同时驱动收发两个方向，因此双向同时传输不需要两个 socket 或两个线程。
2. `next_wait()` 取「发送定时器、探测定时器、默认 200 ms」的最小值，保证不会永久阻塞。
3. 收到报文后先处理 ACK（释放发送窗口），再处理 DATA（推进接收窗口），最后统一回 ACK。
4. 文件交付后进入 `linger` 阶段，继续应答对端重传并等待 FIN，防止最后一个 ACK 丢失造成假失败。

`Connection` 层只负责握手、关闭和 `_send` 封装（含故障注入），不参与 ARQ 与窗口决策。

## 5.2 socket 的所有权

`Connection` 默认在 `close()` 里关闭 socket，这适合「一个连接一个端口」的客户端。服务端如果复用一个监听 socket 连续服务多个连接，必须调用 `close(close_socket=False)`：否则第一次关闭就把监听 socket 释放掉，后续 `accept()` 会失败，客户端看到的是 `ConnectionResetError`。

这一点在文档里写明之前是隐式行为：接口没有说明谁拥有 socket，出了问题也很难定位。集成测试 `test_listener_reuse.py` 用一个监听 socket 连续服务三个连接来固定这个契约。

## 6. 核心接口

以下接口是语言无关的实现约定，函数名可以根据语言风格调整。

### 6.1 Wire

```text
encode(packet: Packet) -> bytes
decode(datagram: bytes) -> DecodeResult
compute_checksum(header_without_checksum, payload) -> uint32
```

`decode` 失败时返回带原因的错误，不抛出会终止整个端点进程的异常。解码结果至少包含 `TOO_SHORT`、`BAD_HEADER`、`BAD_LENGTH`、`BAD_CHECKSUM` 和 `BAD_FLAGS`。

### 6.2 ARQ

```text
queue(data: bytes) -> None
poll_new_packets(now, ack_number, receive_window, sack_bitmap, max_bytes) -> list[Packet]
on_ack(ack_number, sack_bitmap, now) -> list[Segment]
fast_retransmit(now) -> list[Packet]
timeout_packets(now, rto) -> list[Packet]
next_deadline(rto) -> float | None
```

ARQ 返回发送动作和状态变化，由传输引擎统一调用 socket。ARQ 不直接操作 UDP socket。`max_bytes` 为 `None` 时只受报文窗口限制（单元测试用），传输引擎总是传入 `min(rwnd, cwnd) - bytes_in_flight`。

### 6.3 拥塞控制

```text
on_new_ack(acked_bytes)
on_duplicate_ack() -> bool
on_fast_retransmit()
on_timeout()
send_budget(peer_rwnd, bytes_in_flight) -> int
```

`on_new_ack` 只在确认推动了累计 ACK 或首次确认了新的 SACK 数据时调用。重复 ACK 不能重复增加 `cwnd`。

### 6.4 应用层

```text
transfer(connection, config, mode, cc, send_path=..., receive_path=...) -> (send_metrics, receive_metrics)
send_file(connection, path, config, mode, cc) -> TransferMetrics
receive_file(connection, output, config, mode, cc) -> TransferMetrics
close_input() -> None
```

`send_path` 与 `receive_path` 可以同时给出，表示双向同时传输；应用层只能通过这些接口提交数据，不能直接构造可靠传输层头部。

## 7. 发送路径

发送路径分为应用记录切片、可靠报文封装和网络发送三步：

1. 应用层将文件元数据、文件片段或控制消息转换成应用记录。
2. 传输层为记录分配可靠序号，创建 `TxSegment` 并放入发送缓存。
3. 只有当 `bytes_in_flight < min(peer_rwnd, cwnd)` 且窗口内还有序号时，才编码并发送新的 DATA。
4. 发送成功后记录 `first_sent_at`、`last_sent_at` 和统计信息。
5. UDP `sendto` 失败时不把报文标记为已发送，交由错误处理逻辑决定重试或关闭连接。

重传报文不重新分配序号，不增加新的在途字节数。重传次数和重传原因单独计数。

## 8. 接收路径

接收路径必须保证坏包不会改变 ACK、窗口或缓存：

1. UDP 收到数据报。
2. 解码并验证长度、版本和 CRC32。
3. 校验来源端点和连接标识。
4. 先处理报文携带的 ACK，释放发送缓存并更新 `rwnd`、RTT 和 `cwnd`。
5. 若有 DATA、SYN 或 FIN，再交给接收方向的 ARQ。
6. 生成累计 ACK 和必要的 SACK 位图。
7. 只有按序数据才能交付应用层；SR 的乱序数据先放入缓存。
8. 记录数据包处理结果和窗口快照。

ACK 处理和 DATA 处理必须允许同一个报文同时推进两个方向的状态，例如一个 B→A 的 DATA 报文可以同时确认 A→B 的数据。

## 9. 日志与统计

v0.2.0 的实现采用「运行时计数 + 结束时一次性输出 JSON 摘要」的方式，而不是逐包写日志。原因有两个：逐包写盘会显著改变吞吐量，使实验结果不可比；JSON 摘要已经包含报告所需的全部指标。

每次传输的摘要字段见 `src/rudp/metrics.py`：

```text
role, mode, cc, duration_ms, bytes_total, bytes_delivered, goodput_bytes_per_s,
bytes_sent, bytes_received, data_packets_sent, data_packets_received,
ack_packets_sent, ack_packets_received, retransmissions, fast_retransmits,
timeouts, duplicate_data, out_of_order, checksum_errors, unknown_packets,
rwnd_min, rwnd_max, cwnd_min, cwnd_max,
rtt_avg_ms, rtt_min_ms, rtt_max_ms, rtt_samples
```

`--log` 输出 `{ok, role, mode, cc, duration_ms, transfers[]}`；`scripts/run_scenario.py` 再补充运行上下文（种子、哈希、返回码、stderr）。

如需逐包调试，可在开发时临时在 `TransferSession._on_packet()` 与 `_transmit()` 中加打印；生产路径不应默认开启，避免日志 I/O 改变吞吐量。大文件测试不能输出 Payload。

## 10. 当前目录结构（v0.2.0）

```text
src/
├─ rudp_endpoint.py        命令行入口，A/B 共用
└─ rudp/
   ├─ constants.py         报文常量与 flags
   ├─ sequence.py          模 2^32 序号运算
   ├─ checksum.py          CRC32
   ├─ packet.py            报头编解码与校验
   ├─ options.py           握手 TLV
   ├─ rto.py               RTT/RTO 估计
   ├─ connection.py        连接状态机与收发封装
   ├─ flow_control.py      接收窗口记账
   ├─ congestion_control.py Tahoe / Reno
   ├─ metrics.py           传输指标
   ├─ fault_injector.py    确定性故障注入
   ├─ file_transfer.py     双工传输引擎
   ├─ arq/
   │  ├─ stop_and_wait.py
   │  ├─ go_back_n.py
   │  └─ selective_repeat.py
   └─ application/
      └─ records.py
```

`architecture.md` 早期草案中的 `clock.py`、`timers.py`、`ack.py`、`cli/` 没有单独成文件：定时器逻辑由各 ARQ 的 `next_deadline()` 与 `file_transfer` 的事件循环承担，ACK 生成集中在 `file_transfer._send_ack()`，命令行集中在 `rudp_endpoint.py`。这样减少了跨模块的状态所有权，代价是 `file_transfer.py` 承担了较多编排职责。

`arq` 模块不依赖 `application` 的文件对象；`application` 只提交字节记录。测试中可以用固定字节流替代文件系统，单独验证 ARQ。
