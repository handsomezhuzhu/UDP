# 连接与传输状态机

## 1. 状态机范围

状态机只描述连接生命周期和每个方向的关键事件。数据报的可靠性由 ARQ 模块处理，连接状态机负责决定哪些类型的报文在当前阶段合法。

连接两端各自维护一个本地发送序号空间和一个本地接收序号空间，因此同一个连接可以同时处于“本地正在发送数据”和“本地等待对端数据”的状态。

## 2. 连接生命周期

```mermaid
stateDiagram-v2
    [*] --> CLOSED
    CLOSED --> LISTEN: B bind()
    CLOSED --> SYN_SENT: A connect()
    LISTEN --> SYN_RECEIVED: 收到合法 SYN
    SYN_SENT --> ESTABLISHED: 收到合法 SYN-ACK
    SYN_SENT --> SYN_SENT: SYN-ACK 超时/重发 SYN
    SYN_RECEIVED --> ESTABLISHED: 收到最终 ACK
    SYN_RECEIVED --> SYN_RECEIVED: SYN 或 ACK 超时
    ESTABLISHED --> FIN_WAIT_1: 本地发送缓冲清空且 close()
    ESTABLISHED --> CLOSE_WAIT: 收到对端 FIN
    FIN_WAIT_1 --> FIN_WAIT_2: 收到对端对 FIN 的 ACK
    FIN_WAIT_1 --> CLOSING: 收到对端 FIN
    FIN_WAIT_2 --> TIME_WAIT: 收到对端 FIN
    CLOSE_WAIT --> LAST_ACK: 本地应用 close()
    CLOSING --> TIME_WAIT: 收到最终 ACK
    LAST_ACK --> CLOSED: 收到最终 ACK
    TIME_WAIT --> CLOSED: TIME_WAIT 到期
    ESTABLISHED --> RESET: 协议错误/重传超限/空闲超时
    SYN_SENT --> RESET: 握手重试超限
    SYN_RECEIVED --> RESET: 握手重试超限
    RESET --> CLOSED: 清理状态
```

如果渲染环境不支持 Mermaid，可以按照以下状态表实现。

| 状态 | 允许接收 | 主要动作 | 退出条件 |
| --- | --- | --- | --- |
| `CLOSED` | 无 | 清理连接对象 | 主动 connect 或 bind |
| `LISTEN` | SYN | 创建连接，回复 SYN-ACK | 收到 SYN |
| `SYN-SENT` | SYN-ACK、RST | 校验 ACK，回复最终 ACK | 握手成功或重试超限 |
| `SYN-RECEIVED` | ACK、重复 SYN、RST | 等待最终 ACK；重复 SYN 重发 SYN-ACK | 收到合法 ACK |
| `ESTABLISHED` | DATA、ACK、FIN、RST | 正常双向传输 | close、FIN、RST |
| `FIN-WAIT-1` | ACK、FIN、DATA、RST | 等待本地 FIN 被确认；仍处理对端数据 | 收到 ACK 或 FIN |
| `FIN-WAIT-2` | DATA、FIN、RST | 等待对端 FIN | 收到 FIN 或超时 |
| `CLOSE-WAIT` | ACK、DATA、RST | 等待应用层关闭本地发送方向 | 应用调用 close |
| `LAST-ACK` | ACK、RST | 等待本地 FIN 被确认 | 收到最终 ACK |
| `CLOSING` | ACK、RST | 同时关闭时等待 ACK | 收到最终 ACK |
| `TIME-WAIT` | 重复 FIN、旧 ACK | 重发最终 ACK，不接受新数据 | 时间到期 |
| `RESET` | 无 | 发送 RST（如仍可发送）并释放资源 | 清理完成 |

## 3. 三次握手

### 3.1 A 主动连接

```text
A                                                   B
|                                                   |
| SYN(seq=iss_a, ack=0)                             |
|--------------------------------------------------->|
|                                                   |
|                 SYN-ACK(seq=iss_b, ack=iss_a+1)   |
|<---------------------------------------------------|
|                                                   |
| ACK(ack=iss_b+1)                                  |
|--------------------------------------------------->|
|                                                   |
|                 ESTABLISHED                       |
```

A 发送 SYN 后进入 `SYN-SENT`，B 收到合法 SYN 后进入 `SYN-RECEIVED`。最终 ACK 到达 B 后，双方进入 `ESTABLISHED`。

### 3.2 丢包和重复

- SYN 丢失：A 的 SYN 定时器到期后重发相同序号的 SYN。
- SYN-ACK 丢失：B 保持 `SYN-RECEIVED`，A 超时重发 SYN；B 对重复 SYN 重发相同 SYN-ACK。
- 最终 ACK 丢失：B 的 SYN-ACK 定时器到期后重发 SYN-ACK；A 对重复 SYN-ACK 重发最终 ACK。
- 收到错误连接标识或非法 ACK：丢弃并记录，不推进连接状态。
- 握手重试达到 `max_handshake_retries`：发送 RST（如果可能）并进入 `RESET`。

实现中还有三条容易漏掉的规则，缺任何一条都会让「对端仍在重试」时本地先放弃：

1. **B 收到重复 SYN 时重置重试预算**：重复 SYN 说明 A 还活着、还在试。若把它计入失败次数，高丢包下两端会各自耗尽预算而互相指责。
2. **B 收到 DATA 视为握手完成的隐式确认**：数据只可能在 A 认为连接已建立之后发出。若坚持等那个可能已丢失的最终 ACK，A 已经开始传数据而 B 还在重发 SYN-ACK。
3. **A 收到重复 SYN-ACK 时重发最终 ACK**：`connect()` 返回后由传输会话的事件循环负责（见 `TransferSession._resend_final_ack`）。没有这条，B 会一直重试一个早已成功的握手。

另外，Windows 在收到 ICMP 端口不可达时会让下一次 `recvfrom` 抛 `ConnectionResetError`（WSAECONNRESET）。这只代表**一个报文**丢了，不代表 socket 坏了，必须当作丢包继续等待，否则单次 ICMP 就会终止整个握手或传输。

## 4. 数据发送状态

连接进入 `ESTABLISHED` 后，发送方向可以处于以下内部状态：

| 状态 | 含义 |
| --- | --- |
| `SEND_IDLE` | 没有待发送应用数据或窗口不可用 |
| `SEND_READY` | 有待发送数据且有效窗口大于零 |
| `SEND_WAIT_ACK` | 存在未确认数据，等待 ACK 或定时器 |
| `SEND_RETRANSMIT` | 发生超时、快速重传或选择性缺口重传 |
| `SEND_FIN_PENDING` | 应用关闭，但仍有数据等待确认 |
| `SEND_FIN_SENT` | FIN 已发送，等待确认 |

状态转移的关键规则：

1. `SEND_READY` 只在 `min(peer_rwnd, cwnd) > bytes_in_flight` 时发送新的 DATA。
2. 发送第一个未确认数据后进入 `SEND_WAIT_ACK`。
3. ACK 推进时释放缓存，再回到 `SEND_READY` 或 `SEND_IDLE`。
4. 超时或快速重传时进入 `SEND_RETRANSMIT`，完成重传后回到 `SEND_WAIT_ACK`。
5. 应用调用 close 只设置 `FIN_PENDING`，不能绕过未确认数据直接发送 FIN。

## 5. 数据接收状态

接收方向的关键状态如下：

| 状态 | 条件 | 动作 |
| --- | --- | --- |
| `RECV_IN_ORDER` | `seq == rcv_nxt` | 接收、交付、推进 `rcv_nxt` |
| `RECV_DUPLICATE` | `seq < rcv_nxt` | 不交付，回复当前 ACK |
| `RECV_OUT_OF_ORDER` | `seq > rcv_nxt` 且在窗口内 | SR 缓存并发送 SACK；GBN 丢弃 |
| `RECV_OUT_OF_WINDOW` | 序号不在可接收窗口 | 丢弃并回复当前 ACK |
| `RECV_CORRUPTED` | CRC32 失败 | 丢弃，不修改 ACK 或缓存 |
| `RECV_FIN` | FIN 序号等于 `rcv_nxt` | 推进序号、回复 ACK、通知连接状态机 |

## 6. 接收 FIN 与半关闭

收到对端 FIN 不代表本地不能继续发送数据。处理流程如下：

1. 如果 FIN 序号等于 `rcv_nxt`，推进接收序号并回复 ACK。
2. 将连接状态从 `ESTABLISHED` 转为 `CLOSE-WAIT`。
3. 通知应用层对端发送方向已结束。
4. 本地应用仍可发送剩余数据和 FIN。
5. 应用调用 close 后发送本地 FIN，进入 `LAST-ACK`。

如果 FIN 乱序到达，SR 可以暂存 FIN，待前面的 DATA 交付后再处理；GBN 只回复当前累计 ACK，FIN 超时后由对端重发。

## 7. 连接关闭示例

### 7.1 A 先关闭

```text
A                                                   B
| FIN(seq=200)                                      |
|--------------------------------------------------->|
|                                                   |
|                 ACK(ack=201)                      |
|<---------------------------------------------------|
|                                                   |
|                 FIN(seq=700)                      |
|<---------------------------------------------------|
|                                                   |
| ACK(ack=701)                                      |
|--------------------------------------------------->|
|                                                   |
| TIME-WAIT                                         |
```

### 7.2 同时关闭

双方都发送 FIN 后可能同时处于 `FIN-WAIT-1`。收到对端 FIN 时，先确认对端 FIN，再等待自己的 FIN 得到确认，最后进入 `TIME-WAIT`。

实现（`Connection.close`）按以下顺序处理收到的报文：

```text
收到 FIN：
    若 seq == rcv_nxt：rcv_nxt += 1
    state = CLOSING
    立即回 ACK(ack=rcv_nxt)
收到 CH 且无 FIN、且 ack == fin_seq + 1：
    state = TIME_WAIT，关闭握手完成
收到 FIN|ACK 且 ack == fin_seq + 1：
    对端 FIN 同时带上了对我们 FIN 的确认，直接进 TIME_WAIT
```

关键在于**必须先确认对端的 FIN**。早期实现只等待自己 FIN 的 ACK，同时关闭时两端的 FIN 互相「顶掉」，双方都收不到期望的 ACK，只能耗光重试次数。现在同一场景在一个往返内完成（实测耗时从 ≥300 ms 的重试退避降到 <100 ms）。

### 7.3 TIME-WAIT 的时长

本项目的 `time_wait_ms` 默认 **250 ms**，不是 TCP 的 2×MSL。原因：TIME-WAIT 在这里唯一要吸收的是「对端重传的 FIN」，没有其他需要保护的数据。取 6 s 会让每次运行多等 6 秒，直接污染所有吞吐量数据。该窗口内收到重传的 FIN 会立即补发 ACK；窗口结束后关闭 socket。

需要更强的健壮性时，用 `--time-wait` 或配置项显式调大，文档和实验记录必须写明所用值。

## 8. 超时和异常状态

每个控制状态都要有退出条件，不能无限等待：

| 定时器 | 推荐初值 | 超时动作 |
| --- | ---: | --- |
| SYN 重传 | `INITIAL_RTO` | 重传 SYN 或 SYN-ACK，指数退避 |
| GBN 基准数据包 | 自适应 RTO | 重传所有未确认数据 |
| SR 单包 | 自适应 RTO | 重传到期数据包 |
| ACK 延迟 | 10 ms | 发送独立 ACK |
| 零窗口探测 | 1 s | 发送 PROBE，间隔指数增加 |
| 空闲连接 | 30 s 起 | 保活或关闭，按配置决定 |
| TIME-WAIT | `timer.time_wait_ms`（默认 250 ms） | 重发最终 ACK，超时后清理连接 |

重传超限、连接空闲超时或协议状态无法恢复时，进入 `RESET`。释放连接前必须记录 `close_reason`，便于区分网络丢包、对端关闭和本地错误。
