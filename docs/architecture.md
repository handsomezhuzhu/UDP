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
| `endpoint` | 读取配置、创建 socket、启动和关闭连接 | 不解析 ACK 细节 |
| `wire` | 按协议规范编码和解码头部、Payload、CRC32 | 不推进发送窗口 |
| `connection` | 维护连接状态、握手、关闭、连接超时 | 不实现具体 ARQ |
| `arq` | 停等、GBN、SR 的发送和接收逻辑 | 不决定 `cwnd` |
| `ack` | 生成累计 ACK、SACK 位图、ACK 触发策略 | 不直接重传数据 |
| `flow_control` | 计算 `rwnd` 和零窗口探测 | 不判断网络拥塞 |
| `congestion_control` | 维护 `cwnd`、`ssthresh` 和拥塞状态 | 不维护接收缓存 |
| `timer` | 管理 SYN、DATA、FIN、窗口探测和空闲定时器 | 不修改 ARQ 缓存 |
| `application` | 文件切片、文件重组、控制消息和哈希校验 | 不直接调用 UDP |
| `fault_injector` | 按配置丢包、延迟、重复、乱序、损坏 | 不参与正常协议状态 |
| `metrics` | 记录事件、计数、时间和窗口变化 | 不决定发送动作 |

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
    ack_pending          是否需要发送 ACK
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
on_application_record(record) -> list[Packet]
on_data_packet(packet, now) -> AckAction
on_ack_packet(packet, now) -> list[Packet]
on_timeout(sequence_number, now) -> list[Packet]
next_sendable_packets(budget_bytes) -> list[Packet]
```

ARQ 返回发送动作和状态变化，由连接层统一调用 socket。ARQ 不直接操作 UDP socket。

### 6.3 拥塞控制

```text
on_new_ack(acked_bytes, now)
on_duplicate_ack()
on_fast_retransmit()
on_timeout()
available_window(peer_rwnd, bytes_in_flight) -> int
snapshot() -> CongestionSnapshot
```

`on_new_ack` 只在确认推动了累计 ACK 或首次确认了新的 SACK 数据时调用。重复 ACK 不能重复增加 `cwnd`。

### 6.4 应用层

```text
send_control(command) -> TransferResult
send_file(path) -> TransferId
on_record(record) -> None
close_input() -> None
```

应用层只能通过队列或这些接口提交数据，不能直接构造可靠传输层头部。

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

每条事件日志至少包含：

```text
timestamp, role, connection_id, direction, event, seq, ack,
payload_bytes, rwnd, cwnd, rto, retransmission_count, reason
```

日志级别建议分为：

- `ERROR`：连接失败、协议状态错误、文件校验失败。
- `WARN`：丢弃异常包、重复包、重传和窗口为零。
- `INFO`：握手、关闭、文件开始和完成。
- `DEBUG`：每个数据包、ACK、窗口和定时器事件。

默认运行使用 `INFO`，实验需要 `DEBUG` 或结构化 CSV。大文件测试不能默认输出 Payload，避免日志影响吞吐量。

## 10. 建议目录结构

```text
src/
├─ common/
│  ├─ constants
│  ├─ checksum
│  ├─ sequence
│  └─ clock
├─ wire/
│  ├─ packet
│  └─ codec
├─ transport/
│  ├─ connection
│  ├─ ack_manager
│  ├─ timer_manager
│  ├─ flow_control
│  └─ congestion_control
├─ arq/
│  ├─ base
│  ├─ stop_and_wait
│  ├─ go_back_n
│  └─ selective_repeat
├─ application/
│  ├─ record
│  ├─ file_transfer
│  └─ control
├─ fault_injector/
└─ cli/
```

`arq` 模块不能直接依赖 `application` 的文件对象；`application` 只提交字节记录。这样在测试中可以用固定字节流替代文件系统，单独验证 ARQ。
