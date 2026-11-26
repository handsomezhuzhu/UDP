# 测试规范与实验设计

本项目最终使用 Python 实现。测试需要区分协议单元测试和真实 UDP 端到端测试。前者可以使用 mock 或内存构造报文，后者必须启动 A、B 两个独立端点并通过真实 UDP socket 通信，课程作业验收以端到端结果为准。

## 1. 测试目标

测试需要同时证明两件事：

1. 可靠性机制在丢包、重复、乱序、损坏和 ACK 丢失时仍然能恢复正确文件。
2. 滑动窗口、流量控制和拥塞控制确实改变了传输行为，并且指标可以解释这种变化。

测试不能只在无丢包环境下比较最终文件大小；必须验证内容、顺序、重复数据、重传和窗口变化。

## 2. 测试分层

### 2.1 单元测试

单元测试不依赖真实网络，直接驱动状态机和缓存。

| 编号 | 模块 | 测试内容 |
| --- | --- | --- |
| U-WIRE-01 | 编解码 | 合法头部和 Payload 编码后能完全解码 |
| U-WIRE-02 | 编解码 | 改动任意字节后 CRC32 校验失败 |
| U-WIRE-03 | 编解码 | 过短、长度不一致、未知版本均返回错误 |
| U-SEQ-01 | 序号 | 普通序号先后比较正确 |
| U-SEQ-02 | 序号 | `0xffffffff` 回绕到 `0` 后窗口判断正确 |
| U-ACK-01 | ACK | 累计 ACK 推进多个发送缓存条目 |
| U-ACK-02 | ACK | 旧 ACK、重复 ACK 不重复释放缓存 |
| U-ACK-03 | SACK | 位图按 `ack + 1 + i` 解析 |
| U-RX-01 | 接收缓存 | SR 乱序缓存后按序交付 |
| U-RX-02 | 接收缓存 | 重复数据不重复交付 |
| U-RX-03 | 接收缓存 | 窗口外数据不进入缓存 |
| U-TIMER-01 | 定时器 | 超时只重传尚未确认报文 |
| U-TIMER-02 | RTO | RTT 样本和指数退避更新正确 |
| U-CC-01 | 拥塞控制 | 慢启动和拥塞避免增长正确 |
| U-CC-02 | 拥塞控制 | Tahoe 超时和快速重传减窗正确 |
| U-CC-03 | 拥塞控制 | Reno 快速恢复状态转移正确 |
| U-FLOW-01 | 流量控制 | 接收缓存满时通告零窗口 |
| U-FLOW-02 | 流量控制 | 窗口恢复后发送方继续发送 |

### 2.2 双端集成测试

集成测试启动真实 A、B 端点，使用本机回环、局域网或虚拟机网络。测试日志中必须记录 A、B 的绑定地址和对端地址，证明测试经过 UDP socket。

| 编号 | 场景 | 预期结果 |
| --- | --- | --- |
| I-CONN-01 | 无丢包三次握手 | 双端进入 `ESTABLISHED` |
| I-CONN-02 | SYN 丢失 | A 重发 SYN，最终建立连接 |
| I-CONN-03 | SYN-ACK 丢失 | B 重发 SYN-ACK，最终建立连接 |
| I-CONN-04 | 最终 ACK 丢失 | B 重发 SYN-ACK，A 重发最终 ACK |
| I-DATA-01 | 小文件无丢包 | SHA-256 一致 |
| I-DATA-02 | 大文件无丢包 | 内容、长度、哈希一致 |
| I-DATA-03 | 双向同时传输 | 两个方向均完成且哈希一致 |
| I-DATA-04 | DATA 丢失 | 触发超时或快速重传，最终一致 |
| I-DATA-05 | ACK 丢失 | 发送方重传，接收方不重复交付 |
| I-DATA-06 | DATA 重复 | 应用层只收到一次 |
| I-DATA-07 | DATA 乱序 | GBN 丢弃并恢复；SR 缓存后恢复 |
| I-DATA-08 | DATA 损坏 | 坏数据不交付，后续重传恢复 |
| I-CLOSE-01 | FIN 丢失 | 关闭流程重传并结束 |
| I-CLOSE-02 | 同时关闭 | 双端进入 TIME-WAIT 后退出 |
| I-FLOW-01 | 接收方慢读 | 发送方受 `rwnd` 限制，不无限增加缓存 |
| I-FLOW-02 | 接收方零窗口 | 发送方暂停数据并通过 PROBE 恢复 |

## 3. 故障注入

### 3.1 注入位置

故障注入器位于可靠传输层编码之后、UDP `sendto` 之前。这样可以分别测试：

- 数据报丢失
- ACK 丢失
- 报文重复
- 延迟和乱序
- Payload 或头部损坏

注入器不能直接删除发送缓存中的报文，也不能修改接收方的协议状态。

### 3.2 可复现配置

每次实验必须记录：

```text
random_seed
mode
cc_algorithm
max_payload
window_packets
receive_buffer_bytes
initial_rto_ms
drop_rate
ack_drop_rate
duplicate_rate
reorder_rate
corrupt_rate
delay_ms
input_file_sha256
```

随机故障使用固定种子。固定序号丢包用于验证确定性场景，例如只丢失序号 10；随机丢包用于观察统计性能。

## 4. 网络条件矩阵

每个条件至少运行三次，并保存每次原始日志。

| 场景 | 丢包 | 单向延迟 | 抖动 | 乱序 | 带宽 | 主要观察 |
| --- | ---: | ---: | ---: | ---: | ---: | --- |
| T0 理想链路 | 0% | 1 ms | 0 ms | 0% | 不限 | 正确性和最高吞吐量 |
| T1 轻度丢包 | 1% | 20 ms | 0 ms | 0% | 10 Mbps | 基础重传行为 |
| T2 中度丢包 | 5% | 50 ms | 10 ms | 0% | 5 Mbps | GBN/SR 差异 |
| T3 高延迟 | 1% | 100 ms | 30 ms | 0% | 2 Mbps | RTO 和窗口利用率 |
| T4 乱序 | 2% | 50 ms | 20 ms | 10% | 5 Mbps | SR 乱序缓存 |
| T5 突发丢包 | 2% | 50 ms | 0 ms | 0% | 5 Mbps | 连续报文丢失 |
| T6 窄带宽 | 0% | 50 ms | 0 ms | 0% | 512 Kbps | `cwnd` 和 `rwnd` |
| T7 慢接收方 | 0% | 20 ms | 0 ms | 0% | 10 Mbps | 零窗口和窗口更新 |

Linux 虚拟机可以使用 `tc netem` 设置链路属性；如果实验环境不能修改路由器，就使用项目内的故障注入器完成确定性丢包、延迟和损坏测试，并在报告中区分两种实验来源。

Python 本地测试命令、端到端运行命令和微基准约定见 [Python 实现约定](./python.md)。

## 5. 性能指标

### 5.1 正确性

- 接收文件 SHA-256 等于发送文件 SHA-256。
- 接收文件长度等于原文件长度。
- 应用层交付序号连续。
- 应用层不重复交付。
- CRC32 失败的数据包不进入接收缓存。
- 连接失败时有明确的错误码和关闭原因。

### 5.2 传输性能

```text
completion_time = transfer_end - transfer_start
goodput = delivered_application_bytes / completion_time
retransmission_rate = retransmitted_bytes / total_sent_bytes
packet_loss_recovery = retransmissions / injected_lost_packets
```

还要记录：

- 总报文数和总字节数
- DATA、ACK、SYN、FIN 数量
- 重传次数和重传字节数
- 平均 RTT、最小 RTT、最大 RTT
- RTO 随时间变化
- `cwnd`、`rwnd` 和 `bytes_in_flight` 随时间变化
- 接收缓存峰值
- CPU 时间和内存峰值（条件允许时）

### 5.3 日志字段

每个事件至少输出以下 CSV 字段：

```text
time_ms,role,direction,event,seq,ack,sack,rwnd,cwnd,
flight,payload_bytes,retransmissions,rtt_ms,rto_ms,reason
```

每次运行还需要一个 summary 文件：

```text
run_id,mode,cc,seed,file_bytes,duration_ms,goodput_bps,
sent_packets,ack_packets,retransmitted_packets,avg_rtt_ms,
sha256_match,success,close_reason
```

## 6. 对比实验

报告至少包含下列图表或表格：

1. 停等、GBN、SR 在 T0、T1、T2 下的完成时间和有效吞吐量。
2. GBN 与 SR 在相同丢包序列下的重传字节数。
3. Tahoe 与 Reno 的 `cwnd`—时间曲线。
4. 不同 `window_packets` 对吞吐量和缓存占用的影响。
5. 不同 `receive_buffer_bytes` 对 `rwnd` 和发送速率的影响。
6. 不同延迟下自适应 RTO 的变化。
7. 双向同时发送时两个方向的 goodput 和重传率。

对比实验必须固定文件、Payload 大小、随机种子和网络条件，只改变待比较的协议参数。

## 7. 验收门槛

### 必须通过

- 无丢包小文件和大文件传输成功。
- 1% 随机丢包下文件传输成功。
- 人工丢失 DATA 和 ACK 后能够恢复。
- 重复和乱序数据不会导致应用层重复或错序交付。
- CRC32 错误不会污染最终文件。
- 双向同时传输能够完成。
- 接收窗口能够限制发送方。
- 代码和文档中的 ACK 语义一致。
- A、B 源码能够按运行点分别打包并启动。
- 实验结果包含原始日志、配置、随机种子和可复现命令。
- 报告能够展示网络条件变化对时延、丢包、拥塞和整体性能的影响。

### 推荐通过

- 5% 丢包和高延迟场景下 SR 仍能完成传输。
- SR 的重传量低于 GBN。
- Tahoe 和 Reno 的窗口曲线具有可解释差异。
- 序号回绕测试通过。
- 零窗口探测能够恢复。

### 失败时的定位顺序

1. 检查两端 `magic/version/header_len/payload_length`。
2. 检查 CRC32 是否在发送和接收端采用同样的字节范围。
3. 检查 `ack_number` 是否按“下一个期望序号”解释。
4. 检查重复包是否重新 ACK 但没有重复交付。
5. 检查 `bytes_in_flight` 是否在累计 ACK 和 SACK 时只减少一次。
6. 检查 RTO 是否使用单调时钟和 Karn 算法。
7. 最后再检查拥塞控制，不要用调大 RTO 掩盖序号或 ACK 错误。

## 8. 实验结果保存

建议目录如下：

```text
results/
├─ raw/          每次运行的原始日志和 summary
├─ tables/       清洗后的 CSV
├─ figures/      曲线和对比图
└─ README.md     实验环境、命令和结果说明
```

原始日志要保留配置和输入文件哈希。图表可以重新生成，不能只提交图片而没有可追溯的原始数据。
