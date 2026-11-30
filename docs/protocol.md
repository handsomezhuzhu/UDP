# 可靠 UDP 协议规范

## 1. 设计范围

本协议是运行在 UDP Payload 之上的简化可靠传输协议。它只负责两个端点之间的连接管理、可靠传输、流量控制、拥塞控制和统计，不提供加密、身份认证或多路复用。

协议的主要目标是用课程中学习过的机制构造一个可观察、可测试的传输层：序号、累计确认、滑动窗口、超时重传、选择性重传、接收窗口和 AIMD 拥塞控制。

V1 的实现模式可以是停等或 Go-Back-N；V2 在同一报文格式上增加 Selective Repeat 和 SACK。模式由连接建立时协商，双方必须使用相同模式。

## 2. 端点标识和连接标识

一个端点由 UDP 地址和端口表示：

```text
endpoint = ip_address:udp_port
```

V1 默认使用 IPv4。A 端主动连接 B 端，B 端先绑定本地地址并进入监听状态。一次连接由以下信息共同识别：

```text
(local_endpoint, peer_endpoint, connection_id)
```

`connection_id` 为连接发起方生成的非零 `uint32`。B 在 `SYN-ACK` 中原样返回，后续报文必须携带相同值。收到未知连接标识的报文时，端点丢弃报文并增加 `unknown_connection` 统计；是否发送 `RST` 由实现配置决定，默认不主动响应。

## 3. UDP 数据报布局

每个 UDP 数据报由一个固定长度的可靠传输层头部和可选 Payload 组成。V1 头部固定为 44 字节，所有整数采用网络字节序（big-endian），禁止直接序列化带有编译器填充的结构体。

### 3.1 固定头部

| 偏移 | 长度 | 字段 | 类型 | 取值或含义 |
| ---: | ---: | --- | --- | --- |
| 0 | 2 | `magic` | `uint16` | 固定为 `0x5255`，表示 Reliable UDP |
| 2 | 1 | `version` | `uint8` | 当前为 `1` |
| 3 | 1 | `flags` | `uint8` | 报文类型和控制标志 |
| 4 | 2 | `header_len` | `uint16` | V1 固定为 `44` |
| 6 | 4 | `connection_id` | `uint32` | 逻辑连接标识 |
| 10 | 4 | `sequence_number` | `uint32` | 本报文序号；纯 ACK 不消耗序号 |
| 14 | 4 | `ack_number` | `uint32` | 下一个期望收到的可靠序号 |
| 18 | 4 | `sack_bitmap` | `uint32` | 累计 ACK 之后的乱序接收位图 |
| 22 | 4 | `receive_window` | `uint32` | 接收方剩余缓存，单位为字节 |
| 26 | 2 | `payload_length` | `uint16` | Payload 字节数 |
| 28 | 4 | `reserved` | `uint32` | V1 必须置零，解码时忽略 |
| 32 | 8 | `timestamp` | `uint64` | 单调时钟时间戳或诊断标记 |
| 40 | 4 | `checksum` | `uint32` | CRC32，计算时本字段置零 |

推荐的最大 Payload 为 1200 字节，最大 UDP 数据报为 1244 字节。这个大小小于常见链路的 IPv4 MTU，能够避免依赖 IP 分片。`payload_length` 不能超过配置的最大值。

实现区分三档上限，混淆它们会导致「配置允许但代码拒绝」：

| 上限 | 值 | 由谁执行 |
| --- | ---: | --- |
| 推荐值 | 1200 | 配置默认值，避免 IP 分片 |
| 协议可编码上限 | 65463（65507 − 44） | `packet.encode` / `decode` 的默认参数 |
| 实际生效上限 | 配置值与握手协商值的较小者 | `config._validate` 与握手 |

编解码器只负责拒绝「线上格式表示不了」的报文，不应把推荐值当成硬限制——早期版本正是如此，导致配置 `max_payload = 9000` 时传输层构造出报文后被自己的编解码器拒绝。同时 `recvfrom` 的缓冲区必须按协议上限（`RECV_BUFFER_SIZE`）分配，否则大于约 2 KiB 的报文会被操作系统截断（Windows 上抛 `WSAEMSGSIZE`）。

超过 1200 仍然合法，但会触发 IP 分片：任一分片丢失都会丢掉整个数据报，等效丢包率被放大。配置加载时会对此发出 `RuntimeWarning`。

### 3.2 flags

| 标志 | 值 | 说明 |
| --- | ---: | --- |
| `SYN` | `0x01` | 建立连接请求或响应 |
| `ACK` | `0x02` | 头部中的确认字段有效；DATA 可以同时携带 ACK |
| `DATA` | `0x04` | Payload 是应用数据 |
| `FIN` | `0x08` | 发送方不再发送新的应用数据 |
| `RST` | `0x10` | 连接异常终止 |
| `PROBE` | `0x20` | 零窗口探测 |
| `META` | `0x40` | Payload 是传输元数据；可与 `DATA` 同时使用 |
| `KEEPALIVE` | `0x80` | 保活或空闲检测报文 |

组合规则如下：

- `SYN`、`FIN`、`RST`、`PROBE`、`KEEPALIVE` 不能携带文件数据。
- `DATA` 可以和 `ACK`、`META` 组合。
- `SYN-ACK` 使用 `SYN | ACK`。
- 普通纯确认使用 `ACK`，Payload 长度为零。
- 未知标志位直接丢弃并记录 `invalid_flags`。

## 4. 序号和确认语义

### 4.1 序号空间

序号为 32 位无符号整数，按模 `2^32` 回绕。每个方向独立维护自己的序号空间。

- `SYN` 占用一个序号。
- `DATA` 占用一个序号。
- `FIN` 占用一个序号。
- 纯 `ACK` 不占用序号，发送时可以把 `sequence_number` 填为当前 `send_next`。

连接发起方的第一个 SYN 使用初始发送序号 `iss_a`，B 的 SYN-ACK 使用 `iss_b`。双方收到 SYN 后都把对端的下一个期望序号设为 `iss + 1`。

### 4.2 累计 ACK

`ack_number` 采用“下一个期望序号”的语义。若 `ack_number = k`，表示序号小于 `k` 的可靠报文已经按序收到并完成接收处理，下一个希望收到的是 `k`。

连接建立示例：

```text
A → B  SYN(seq=100)
B → A  SYN-ACK(seq=500, ack=101)
A → B  ACK(ack=501)
A → B  DATA(seq=101, ack=501)
```

这样可以避免“最高连续序号”在连接刚建立或序号为零时需要额外使用哨兵值。

### 4.3 SACK 位图

V1 头部提供 32 位位图。位 `i`（从最低位开始）表示序号：

```text
sack_sequence(i) = ack_number + 1 + i
```

位图只描述累计 ACK 之后的乱序数据包。比如 `ack_number = 22`，序号 23 已收到而 22 尚未收到，则 `sack_bitmap` 的第 0 位为 1。

收到序号 22 后，接收方将累计 ACK 推进；原来的位图需要按新的 `ack_number` 重新计算，不能直接沿用旧位图。

为了保证位图和序号比较无歧义，V2 的有效发送窗口最多为 32 个数据包。即使以后扩展更大的位图，也必须满足：序号空间至少是最大有效窗口的两倍。

### 4.4 序号回绕比较

普通整数大小比较不能处理序号回绕。两序号的距离必须小于 `2^31`，并使用有符号差值判断先后：

```text
seq_before(a, b) = signed_int32(a - b) < 0
seq_before_or_equal(a, b) = signed_int32(a - b) <= 0
```

窗口判断使用序号距离：

```text
0 <= seq_distance(rcv_nxt, seq) < receive_window_packets
```

测试必须覆盖 `0xffffffff` 到 `0x00000000` 的回绕情况。

## 5. 校验和和解码规则

CRC32 覆盖整个可靠传输层报文：固定头部和 Payload。计算前将 `checksum` 字段置零。发送端把计算结果写回头部；接收端重新计算并比较。

接收路径必须按以下顺序检查：

1. UDP 数据报长度至少为 44 字节。
2. `magic`、`version`、`header_len` 正确。
3. `payload_length` 与实际报文长度一致。
4. `payload_length` 没有超过配置的最大值。
5. `checksum` 正确。
6. 来源地址、端口和 `connection_id` 与连接状态匹配。
7. flags 组合合法。
8. 序号处于当前接收窗口或属于可安全确认的旧报文。

前五步失败的报文不得修改任何协议状态，也不得交付应用层。校验失败默认静默丢弃，只增加 `checksum_error` 计数；发送方依靠超时检测丢失。

## 6. 连接控制报文

### 6.1 建立连接

```text
A → B  SYN(seq=iss_a, ack=0, payload=options)
B → A  SYN-ACK(seq=iss_b, ack=iss_a+1, payload=options)
A → B  ACK(seq=send_next_a, ack=iss_b+1)
```

握手 Payload 使用简单的 TLV 参数。编码为 1 字节 `options_version`（当前为 `1`），随后是若干个 `type(1) | length(1) | value(length)` 三元组：

| 参数 | 类型 | 长度 | 说明 |
| --- | --- | ---: | --- |
| `max_payload` | `uint16` | 2 | 最大应用 Payload，必须提供 |
| `receive_buffer` | `uint32` | 4 | 接收缓存字节数 |
| `arq_mode` | `uint8` | 1 | `0=stop-and-wait, 1=GBN, 2=SR` |
| `cc_mode` | `uint8` | 1 | `0=none, 1=Tahoe, 2=Reno` |
| `sack_bits` | `uint8` | 1 | 停等与 GBN 为 0，SR 为 32 |
| `window_packets` | `uint8` | 1 | 最大在途报文数 |

编码实现见 `src/rudp/options.py`。`max_payload` 是唯一必须出现的参数；缺少其它参数时使用默认值。Payload 为空表示对端只支持默认参数，此时双方按本地配置的默认值通信。

双方对参数取兼容范围的交集：

```text
max_payload      = min(本地, 对端)
receive_buffer   = min(本地, 对端)
if receive_buffer < max_payload:          # 窗口放不下一个完整报文
    max_payload  = receive_buffer
sack_bits        = min(本地, 对端)
window_packets   = min(本地, 对端)
cc_mode          = min(本地, 对端)        # 取更保守的算法
arq_mode         必须完全相同
```

最后那条 `max_payload` 收缩规则是必需的：如果接收缓存比一个最大报文还小，通告出去的窗口永远装不下一个包，发送方会一直等到空闲超时。双方无法改变对方的缓存大小，只能把共用的 MSS 缩小到窗口以内。

`arq_mode` 不一致说明两端的接收逻辑不兼容（GBN 接收方会丢弃 SR 发送方的乱序包，导致无限重传），因此**不允许降级**：收到不兼容选项的一端立即发送 `RST` 并终止握手，错误原因写入日志。其它 TLV 非法（未知类型、长度不符、版本不支持）同样回 `RST`。

SYN、SYN-ACK 和最终 ACK 都需要超时重传。重复收到 SYN-ACK 时，A 重发最终 ACK；B 在收到重复 SYN 时重发 SYN-ACK。

### 6.2 关闭连接

发送方只有在本地应用队列为空、发送缓冲区全部确认后才发送 FIN。FIN 采用当前 `send_next` 的序号，收到对端对 FIN 的累计确认后才推进发送状态。

正常关闭示例：

```text
A → B  FIN(seq=200, ack=700)
B → A  ACK(ack=201)
B → A  FIN(seq=700, ack=201)
A → B  ACK(ack=701)
```

FIN 的具体连接状态转移见 [状态机](./state-machine.md)。关闭报文丢失时，依靠重复发送和超时退出；一方不能因为本地已经发送 FIN 就立即丢弃仍在接收的数据。

## 7. ARQ 模式

### 7.1 停等

停等模式将有效发送窗口限制为一个可靠报文。发送一个 DATA 后，只有收到推进了 `ack_number` 的 ACK 才发送下一个 DATA。重复 DATA 只重新发送 ACK，不向应用交付两次。

### 7.2 Go-Back-N

接收方只接受 `rcv_nxt`，乱序报文丢弃并返回当前累计 ACK。发送方只为最早未确认报文维护定时器，超时后从 `send_base` 重传所有未确认报文。

### 7.3 Selective Repeat

接收方可以在接收窗口内缓存乱序报文，并用 SACK 位图报告已经收到的报文。发送方为未确认报文分别记录发送时间，只重传超时或被缺口指示的报文。

SR 的接收窗口不能超过 SACK 能覆盖的范围。V2 默认最多 32 个数据包，接收缓存不足时通过 `receive_window` 降低发送方有效窗口。

## 8. 流量控制和拥塞控制字段

`receive_window` 使用字节作为单位，表示从接收缓存当前占用位置开始还能接受的应用数据量。发送方的可用发送额度为：

```text
effective_window = min(peer_rwnd, cwnd)
sendable = effective_window - bytes_in_flight
```

`cwnd` 是本地状态，不写入报文；对端只能通过 ACK 中的 `receive_window` 影响流量控制。拥塞控制的具体更新规则见 [核心算法](./algorithms.md)。

当 `receive_window = 0` 时，发送方停止新的 DATA，周期性发送 `PROBE | ACK`。探测包不携带应用数据，不改变发送序号；收到窗口恢复的 ACK 后继续发送。

## 9. 应用 Payload

传输层 DATA 的 Payload 采用一个简单的应用记录格式，使文件传输和控制消息能够共用连接。

### 9.1 应用记录头

| 偏移 | 长度 | 字段 | 含义 |
| ---: | ---: | --- | --- |
| 0 | 1 | `kind` | 应用记录类型 |
| 1 | 4 | `transfer_id` | 一次文件传输或控制会话标识 |
| 5 | 8 | `offset` | 文件数据偏移；控制消息为 0 |
| 13 | 8 | `total_size` | 文件总大小；控制消息为 0 |
| 21 | N | `body` | 记录内容 |

应用记录头长度为 21 字节，因此文件 DATA 的最大 Body 为 `max_payload - 21`。

### 9.2 kind

| 值 | 类型 | Body 内容 |
| ---: | --- | --- |
| 1 | `FILE_META` | 文件名长度、文件名和 SHA-256（不重复文件大小） |
| 2 | `FILE_CHUNK` | 文件数据片段 |
| 3 | `FILE_END` | 空；结束标记，大小由 `total_size` 字段给出 |
| 4 | `CONTROL` | 单字节命令：`1 = PAUSE`、`2 = RESUME`、`3 = CANCEL` |
| 5 | `STATUS` | 状态信息；本版本接受但忽略 |
| 6 | `META_PART` | 元数据分片，`offset` 为片内偏移，`total_size` 为整体长度 |

### 9.2.1 元数据分片

`max_payload` 可能小于一条 `FILE_META` 所需的空间（文件名 + 摘要）。此时发送端把元数据打包成 `8 字节文件大小 | 2 字节名长 | 文件名 | 32 字节摘要` 的 blob，再按 Body 容量切成若干 `META_PART`。接收端按 `offset` 收集，全部到达后拼接并解析。

三条规则：

1. **文件大小放在 blob 里**（8 字节前缀），不能放在 `META_PART` 的 `total_size` 字段——那个字段描述的是 blob 长度，分片时两者不同。
2. **分片不能有空洞**：拼接时若某片起点大于已覆盖长度，直接报错，不猜测。
3. **`FILE_END` 不再重复摘要**。旧实现把它放进记录体，使该记录固定 53 字节，`max_payload` 较小时根本发不出去；而接收端本来就要自己计算 SHA-256，拿发送方给的值和发送方给的值比较也证明不了任何事。现在的比较是「`FILE_META` 声明的摘要」对「接收端实际算出的摘要」，那才有意义。

文件名只保留文件名部分，不接受路径分隔符和 `..`。接收端根据 `transfer_id` 和 `offset` 写入临时文件，收到 `FILE_END` 后计算 SHA-256，校验通过再改名为最终文件。

实现细节（`src/rudp/file_transfer.py`）：

- 临时文件命名为 `.<输出名>.<transfer_id>.part`，与目标文件同目录，保证 `os.replace` 是原子替换。
- 只接受 `Path(name).name == name` 且不为 `.`、`..` 的文件名，防止路径穿越。
- 每收到一个 `FILE_CHUNK` 都校验 `offset` 等于已接收字节数，并拒绝超过 `FILE_META` 声明大小的数据。
- 只有 `FILE_END` 的大小、摘要与 `FILE_META` 一致，并且累计 SHA-256 匹配时，才把临时文件改名为目标文件；任何异常都会删除临时文件。
- 同一连接上出现第二个 `transfer_id` 或重复的 `FILE_META` 视为协议错误，直接终止传输。
- `CONTROL` 和 `STATUS` 记录在本版本中被接受但不处理，为后续扩展保留。

V1 要求一个应用记录可以放入一个 DATA Payload。需要传输更大的控制消息时，后续版本再增加应用层分片，不能在 V1 中默默截断。

### 9.3 CONTROL 记录的语义

`CONTROL` 的 Body 恰好是一个字节，取值来自 `ControlCommand`。控制记录作为普通可靠数据发送，因此不可能越过它前面的文件片段提前到达。

收到 `CANCEL` 时接收端必须**立即**以明确错误终止并删除临时文件，而不是忽略：

- 早期实现把 `CONTROL` 当作「接受但忽略」，对端以为取消生效，实际传输仍在继续，最终保存出一个用户已经放弃的文件；
- 若改成等待空闲超时才发现，则要白白耗掉几十秒，且错误信息指向网络故障而非取消。

`PAUSE` 和 `RESUME` 改变发送节奏：

- 收到 `PAUSE` 后发送方**停止排队新的记录**，但重传定时器照常运行——已发出的未确认数据仍然受保护，暂停不能变成一次需要靠空闲超时才能发现的停滞；
- 收到 `RESUME` 后恢复；
- 纯发送端（没有配置输出文件）也必须解析 `CONTROL`：否则对端发来的暂停/取消会以「收到文件数据但没有配置输出文件」这种误导性错误终止会话。只有真正的文件数据才会被拒绝。

### 9.3.1 PAUSE / RESUME 不占用序号

这两个命令是**状态断言**而非事件：只有最新的一条有意义。它们随 `PROBE | ACK` 报文发送，携带 CONTROL 记录作为 Payload，**不占用序号、不需要确认**。

早期把它们当成普通可靠数据排队，会造成两个真实问题：

| 问题 | 现象 |
| --- | --- |
| 队列无界增长 | 应用按定时器重复断言策略时，每次调用都追加一条可靠记录。1 kHz 交替 20 秒后队列积压 2 万条，与文件数据争夺发送窗口 |
| 阻塞传输完成 | 文件已送达后这些尾部记录仍在队列里，而对端早已交付完文件并退出 linger，它们永远得不到确认，发送端只能重传直到超时——内容明明已经正确送达 |

改为「不占序号 + 会话记住最后一次状态」后，重复断言变成空操作，丢失的一条由下一次断言修复。CANCEL 仍然走可靠路径，因为它是终态事件，不能丢。

实现上 `TransferSession` 用一把锁保护一个只放 CANCEL 的 outbox，`request_pause` / `request_resume` 直接从调用者线程写 socket——因此这两个方法可以从 UI 或看门狗线程安全调用。

`STATUS` 记录本版本接受但忽略。

## 10. 错误处理

| 错误 | 处理 |
| --- | --- |
| 报文过短或长度不一致 | 丢弃并计数 |
| magic/version/header 错误 | 丢弃并计数 |
| CRC32 错误 | 丢弃并计数，等待发送方超时重传 |
| 来源地址不匹配 | 丢弃并计数 |
| 未知连接 | 丢弃，必要时发送 RST |
| 序号超出接收窗口 | 发送当前 ACK，丢弃数据 |
| 重复数据 | 不重复交付，重新发送 ACK |
| 协议状态非法 | 发送 RST，记录状态和报文类型 |
| 单包重传超过上限 | 发送 3 次 RST，连接失败 |
| 空闲超时 | 发送 RST 或关闭连接 |

任何错误都要带有连接标识、报文类型、序号和错误计数，便于在实验日志中定位问题；日志不得打印完整文件内容。

### 10.1 RST 必须重复发送

RST 是失败方唯一会发出的信号，而它走的是和数据相同的、可能正在丢包的路径。只发一次时，丢一个 RST 就意味着对端要等满整个空闲超时（默认 30 s，实验配置里常见 60 s），然后把一次**本地的主动放弃**误报成网络故障。

实现发送 3 次。重复的 RST 无害：接收方处理 RST 的动作就是抛异常终止，第二次到达时传输已经结束。

实测（单包重传上限设为 2、丢弃所有 DATA 但放行 ACK 与 RST）：只发一次时对端 60.2 s 后才报 `transfer idle timeout`；发 3 次时 0.9 s 内报 `peer reset the connection: ... maximum retransmissions exceeded`，错误原因完整传递。
