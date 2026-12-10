# 实现指南与开发约定

最终实现语言固定为 Python 3.10+，具体标准库和运行方式见 [Python 实现约定](./python.md)。本项目的通信必须使用真实 UDP socket，不能用程序内部的函数调用、共享内存或队列模拟 A、B 之间的网络传输。

## 1. 实现顺序

按照下面顺序编码，每完成一层就保留一个可运行版本。

### M0：工程骨架

- 建立 `src/`、`tests/`、`configs/`、`scripts/`。
- 实现配置读取、角色参数和结构化日志。
- 定义协议常量、flags、错误码和统计字段。
- 能启动 A、B 两端并打印绑定地址、对端地址和连接模式。

### M1：UDP 和 Wire

- 创建 UDP socket，完成 bind、sendto、recvfrom。
- 按 [协议规范](./protocol.md) 编码 44 字节头部。
- 实现 CRC32、长度检查、flags 校验和错误返回。
- 先实现一个不可靠 DATA 回显模式，用于验证真实 UDP 路径。

验收：A、B 可以互发固定字节；人为损坏报文后，接收端能检测并丢弃。

### M2：停等和文件闭环

- 实现 SYN、SYN-ACK、最终 ACK。
- 实现一个可靠序号空间。
- 实现停等 DATA、累计 ACK、RTO 和重复包过滤。
- 实现文件 META、CHUNK、END 和 SHA-256 校验。
- 实现 FIN 和 TIME-WAIT。

验收：在固定序号丢包和 ACK 丢包条件下，文件能够最终校验一致。

### M3：GBN

- 将单个在途报文扩展为发送窗口。
- 接收方改为只交付 `rcv_nxt`，乱序包丢弃。
- 实现累计 ACK、基准定时器和批量重传。
- 加入重复 ACK 统计，但先不依赖快速重传完成正确性。

验收：在 1% 和 5% 随机丢包下完成文件传输，并能对比停等吞吐量。

### M4：流量控制和拥塞控制

- 把 `receive_window` 作为字节窗口传播。
- 让发送预算使用 `min(peer_rwnd, cwnd) - bytes_in_flight`。
- 实现慢启动、拥塞避免和超时减窗。
- 实现 Tahoe；状态稳定后增加 Reno 快速恢复。
- 加入零窗口探测。

验收：缩小 B 的接收缓存或降低应用读取速度后，A 不会无限增长发送缓存；日志能展示 `rwnd`、`cwnd` 和在途字节变化。

### M5：Selective Repeat

- 增加乱序接收缓存。
- 实现 32 位 SACK 位图。
- 为未确认报文维护独立计时信息。
- 只重传缺失或超时的数据包。
- 增加序号回绕测试。

验收：在乱序和突发丢包场景下，SR 文件校验正确，重传量小于 GBN。

### M6：自动化实验

- 实现固定随机种子的故障注入。
- 统一输出 CSV 日志和最终汇总。
- 批量运行测试矩阵。
- 生成吞吐量、完成时间、重传率、RTT、`cwnd` 和 `rwnd` 图表。

## 2. 建议命令行接口

以下命令行是 Python 实现目标，参数含义固定：

```text
python -m rudp_endpoint \
  --role A|B \
  --bind <ip:port> \
  --peer <ip:port> \
  --mode stop|gbn|sr \
  --cc none|tahoe|reno \
  --input <file> \
  --output <file> \
  --config <path> \
  --log <path>
```

参数约定：

| 参数 | 必需 | 说明 |
| --- | --- | --- |
| `--role` | 是 | A 主动连接，B 监听 |
| `--bind` | 是 | 本地 UDP 地址和端口 |
| `--peer` | A 必需 | B 的 UDP 地址和端口；B 可从 SYN 学习，但测试建议显式配置 |
| `--mode` | 是 | ARQ 模式 |
| `--cc` | 否 | 拥塞控制，默认 `reno`；停等可使用 `none` |
| `--input` | 否 | 要发送的文件 |
| `--output` | 否 | 接收文件路径 |
| `--config` | 否 | MTU、窗口、超时和故障注入配置 |
| `--log` | 否 | 结构化日志路径 |

当前三个 ARQ 模式都已接入真实 UDP 发送路径：`--mode stop`、`--mode gbn`、`--mode sr` 都由 `src/rudp/file_transfer.py` 的 `TransferSession` 事件循环驱动。停等在引擎内以「窗口为 1 的 GBN」实现，语义与 `arq/stop_and_wait.py` 的独立实现一致；后者保留为 V1 基线实现和单元测试对象。

同时给出 `--input` 与 `--output` 时，同一条连接会并行收发两个方向，用于双向同时传输实验。

端点还应提供无文件的控制台模式，用固定字节消息验证双向传输（后续版本）。

## 3. 配置文件

配置文件使用 JSON，避免引入不必要的第三方依赖。默认配置必须能在无额外参数时运行。

```json
{
  "transport": {
    "max_payload": 1200,
    "receive_buffer_bytes": 65536,
    "window_packets": 32,
    "max_retransmissions": 12,
    "idle_timeout_ms": 30000,
    "consumer_delay_ms": 0
  },
  "timer": {
    "initial_rto_ms": 1000,
    "min_rto_ms": 200,
    "max_rto_ms": 3000,
    "ack_delay_ms": 0,
    "time_wait_ms": 250,
    "linger_ms": 1500
  },
  "congestion": {
    "initial_cwnd_packets": 2,
    "initial_ssthresh_packets": 16,
    "algorithm": "reno"
  },
  "fault_injection": {
    "enabled": false,
    "seed": 1,
    "drop_rate": 0.0,
    "ack_drop_rate": 0.0,
    "duplicate_rate": 0.0,
    "reorder_rate": 0.0,
    "corrupt_rate": 0.0,
    "delay_ms": 0
  }
}
```

配置校验要求：

- `max_payload > 0` 且加上 44 字节头部不超过 65507 字节（UDP 最大 Payload）。
- `window_packets >= 1`；SR 模式不能超过 SACK 可表示的范围。
- `receive_buffer_bytes >= max_payload`。
- `0 < min_rto_ms <= initial_rto_ms <= max_rto_ms`。
- `max_retransmissions` 在 `[1, 1000]`，`idle_timeout_ms > 0`。
- `linger_ms` 在 `[0, 60000]`，默认 1500 ms。
- `ack_delay_ms >= 0` 且必须小于 `min_rto_ms`；默认 0 表示立即 ACK。
- `time_wait_ms` 在 `[0, 60000]`，默认 250 ms（FIN 交换后的 linger，不是 TCP 的 2×MSL）。
- `consumer_delay_ms` 在 `[0, 60000]`，默认 0（不人为延迟消费）。
- `ack_delay_ms` 在 `[0, 500]` 且必须小于 `min_rto_ms`，默认 0（立即 ACK）。大于 0 时接收方对按序 DATA 启用延迟 ACK（见 [算法说明](./algorithms.md) 6.1 节）；停等模式忽略该值。命令行 `--ack-delay-ms N` 可覆盖，取值规则相同。
- 发送端和接收端协商出的参数必须取双方兼容范围。
- 故障率必须在 `[0, 1]`，`delay_ms >= 0`。
- 配置文件可以带 UTF-8 BOM（读取使用 `utf-8-sig`）。

## 4. 代码实现约定

### 4.1 时间

所有超时和 RTT 使用单调时钟，不能使用会被系统校时影响的墙上时间。日志可以额外记录人类可读时间，但协议定时器只能依赖单调时间。

### 4.2 整数和序号

- 序号、ACK、连接标识使用明确宽度的无符号整数。
- 线上的整数统一使用大端序。
- 序号加法显式按 `2^32` 回绕。
- 不允许在业务逻辑中直接写 `seq1 < seq2`。

### 4.3 缓存

- 发送缓存保存编码后的完整报文和原始 Payload 长度。
- 接收缓存按序号索引，不用列表位置代替序号。
- 文件接收先写临时文件，校验通过后再替换目标文件。
- 达到缓存上限时通告零窗口，不能继续接收并丢弃已确认状态。

### 4.4 异常

单个坏报文不能导致端点进程退出。网络 socket 的不可恢复错误、文件 I/O 错误和协议状态错误要区分记录。连接失败后释放本连接资源，但不能影响同进程中其他连接（若未来支持多连接）。

## 5. 版本兼容

当前只实现 `version=1`。修改线上头部字段、序号语义或 ACK 语义时必须：

1. 增加协议版本或在握手选项中增加版本号。
2. 同时更新 `protocol.md`、编解码测试和抓包样例。
3. 不能让旧版本端点把新字段当作 Payload 静默处理。

内部模块接口可以重构，但线上的字段偏移和语义不应在没有记录的情况下改变。

## 6. 分支和提交

推荐按功能建立分支：

```text
feature/wire-codec
feature/handshake
feature/stop-and-wait
feature/go-back-n
feature/flow-control
feature/congestion-control
feature/selective-repeat
feature/test-harness
docs/report
```

提交应保持单一主题，例如：

```text
feat: add version 1 packet codec
feat: implement stop-and-wait retransmission
feat: add cumulative ACK handling
feat: implement receive window advertisement
feat: add Reno congestion state
test: cover sequence number wraparound
docs: describe SR receive buffer
fix: ignore corrupted ACK without state change
```

涉及协议语义的提交必须同时修改文档和测试；只改注释但改变行为的提交不应单独合并。

## 7. 每个里程碑的完成定义

一个里程碑只有同时满足以下条件才算完成：

- 功能代码已提交。
- 至少有一个正常路径测试和一个异常路径测试。
- 测试可以重复运行，随机故障使用固定种子。
- 日志能够说明成功、重传或失败原因。
- 文档中的接口和实际行为一致。
- `git diff --check` 通过，工作区没有未解释的临时文件。
