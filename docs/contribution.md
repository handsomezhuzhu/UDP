# 成员贡献说明

本文按课程要求单独列出每位成员承担的工作。每个条目都对应仓库中可核验的文件、函数或测试，可用 `git log`、`git shortlog` 和列出的命令复查。

## 1. 分工总览

| 成员 | 角色 | 主要职责 | 核心交付物 |
| --- | --- | --- | --- |
| 林洪宽 | 组长 / 核心开发 | 需求分析、协议设计、全部传输层模块、双工传输引擎、测试体系、实验平台、工程化、文档 | `src/rudp/`、`src/rudp_endpoint.py`、`tests/`、`scripts/`、`configs/`、`docs/` |
| 成员 B（待补充） | 实验环境 | 虚拟机拓扑、`tc netem` 链路配置、抓包取证 | 拓扑图、`results/pcap/` |
| 成员 C（待补充） | 报告与答辩 | 技术报告排版、图表绘制、10 分钟讲稿 | `report/`、`presentation/` |

## 2. 林洪宽（组长 / 核心开发）

### 2.1 总体职责

从选题分析到最终交付的全流程技术工作：

1. **需求与方案**：把课程 PDF 的「选题 3」拆成可验收的协议能力清单，确定 V1（停等）/ V2（GBN、SR）/ V3（流量与拥塞控制）的演进顺序，写出 `docs/plan.md`、`docs/course-requirements.md`。
2. **协议设计**：定义 44 字节固定报头、序号语义（SYN/DATA/FIN 各占一个序号，纯 ACK 不占）、累计 ACK「下一个期望序号」语义、32 位 SACK 位图、握手 TLV 选项，形成 `docs/protocol.md`。
3. **核心编码**：独立完成 `src/rudp/` 下全部传输层模块与 `src/rudp_endpoint.py` 命令行入口，约 2.6k 行，纯标准库实现。
4. **测试体系**：129 个单元/集成测试，全部基于真实 UDP socket；另加随机化端到端模糊测试脚本。
5. **实验平台**：确定性故障注入、场景矩阵、自动化运行与统计脚本，保证实验结果可复现。
6. **工程化**：`pyproject.toml`、GitHub Actions CI（多版本编译、单测、集成测试、文档审计、配置校验、场景冒烟、打包安装）、文档链接审计、编解码微基准。
7. **文档与答辩**：13 份 Markdown 文档（约 2.5k 行），负责答辩中协议设计与丢包恢复过程的讲解。

### 2.2 协议与报文层

- 设计 44 字节固定头部：`magic / version / flags / header_len / connection_id / sequence_number / ack_number / sack_bitmap / receive_window / payload_length / reserved / timestamp / checksum`，全部大端序，禁止直接序列化带填充的结构体。
- 用 `struct.Struct("!HBBHIIIIIHIQI")` 实现编解码，导入时断言 `HEADER_STRUCT.size == HEADER_SIZE`，防止字段增删后头部长度与文档脱节。
- CRC32 覆盖「头部（checksum 置零）+ Payload」，接收端严格按「长度 → magic/version/header_len → payload_length → 上限 → CRC32」顺序校验，任何一步失败都不修改协议状态（`src/rudp/packet.py`）。
- 实现模 `2^32` 序号运算库 `add / distance / before / before_or_equal / in_window`，并提供 `0xffffffff → 0` 回绕测试，避免业务代码出现裸的 `seq1 < seq2`（`src/rudp/sequence.py`）。
- 区分并落实三档 payload 上限：推荐值 1200（配置默认，避免 IP 分片）、协议可编码上限 65463、实际生效上限（配置与协商的较小者）。编解码器只拒绝「线上格式表示不了」的报文，不把推荐值当硬限制。

### 2.3 连接管理与握手选项协商

- 实现三次握手与重传：SYN、SYN-ACK、最终 ACK 均带超时重试，重复 SYN 重发 SYN-ACK，重复 SYN-ACK 重发最终 ACK，重试耗尽进入 `RESET` 并记录原因（`src/rudp/connection.py`）。
- 设计并实现握手 TLV（`src/rudp/options.py`）：`options_version` + `type/length/value`，协商 `max_payload / receive_buffer / arq_mode / cc_mode / sack_bits / window_packets`。
- 明确协商规则：窗口、MSS、SACK 宽度取双方较小值；**ARQ 模式必须完全一致**，不一致时主动发 RST 并让握手失败，而不是静默降级——这是保证「GBN 实验数据真的是 GBN」的关键设计。
- 补充三条容易漏掉的握手存活规则：重复 SYN 重置被动方重试预算；收到 DATA 视为握手的隐式确认；`connect()` 返回后仍重发最终 ACK 以响应重复 SYN-ACK。缺任何一条，高丢包下两端会互相指责「重试耗尽」。
- 处理真实 UDP 边界：来源地址过滤、未知 `connection_id` 丢弃、socket 超时恢复、关闭阶段 FIN 与 RST 竞态、Windows 上 ICMP 端口不可达导致的 `ConnectionResetError`（按单包丢失处理，不终止连接）。
- 调用真实 `socket.socket(AF_INET, SOCK_DGRAM)`，故障注入挂在「编码完成之后、`sendto` 之前」，满足课程「不允许用程序模拟网络」的限制。

### 2.4 三种 ARQ 状态机

- **停等**（`src/rudp/arq/stop_and_wait.py`）：单报文在途、超时重传、重复 DATA 只重发 ACK 不重复交付。
- **Go-Back-N**（`src/rudp/arq/go_back_n.py`）：累计 ACK、`send_base/send_next` 双指针、只在基准报文上维护定时器、超时整窗回退；`GoBackNReceiver` 明确「乱序丢弃、只交付 `rcv_nxt`」并统计重复/乱序。
- **Selective Repeat**（`src/rudp/arq/selective_repeat.py`）：乱序缓存、32 位 SACK 位图、按包独立计时、只重传缺失或超时包；接收端增加 `buffered_bytes` 记账，为窗口通告提供真实占用。
- 三个状态机均为**无 socket 的纯状态机**，只接收 `Packet` 和 `now`，由传输引擎驱动，单元测试可直接构造报文驱动状态迁移。
- 为 GBN/SR 增加字节预算参数 `max_bytes`，使「报文数窗口」与「字节窗口 `min(rwnd, cwnd)`」两个约束同时生效；同时提供 `in_flight_bytes`、`pending_bytes`、`next_deadline()`、`fast_retransmit()`。
- **修正 GBN 快速重传语义**：GBN 接收方丢弃所有乱序报文，三个重复 ACK 同时证明「基准丢失」与「其后报文被丢弃」，因此必须重发整个窗口，而不是只补基准。1% 丢包下 606 KB/s（每次丢失等 RTO）→ 22.5 MB/s（超时 0）。

### 2.5 流量控制与拥塞控制

- 流量控制：`ReceiveWindow` 作为窗口记账的唯一来源，已交付未消费的 backlog 与 SR 乱序缓存都计入占用；发送方以 `min(peer_rwnd, cwnd) - bytes_in_flight` 作为预算。
- 窗口更新与探测的两条关键规则：阈值按缓存容量封顶（经典「增长两个 MSS」在小缓存下永远达不到）；探测条件从 `peer_rwnd == 0` 改为「窗口装不下下一条记录」。缺任一条会死锁——缓冲区刚好等于一条记录时，发送方被非零但过小的窗口阻塞，而探测定时器不会启动。
- 拥塞控制：慢启动、拥塞避免、Tahoe、Reno（`src/rudp/congestion_control.py`），Reno 含快速重传、快速恢复、`ssthresh = max(cwnd/2, 2*MSS)` 与超时减窗。
- 修正两个正确性问题：同一轮定时器内多个超时只允许减窗一次（否则 SR 在突发丢包后 `cwnd` 塌陷）；重复 ACK 计数只依据「累计 ACK 是否推进」（RFC 5681），不因 SACK 新进展而清零——否则计数器永远到不了 3，快速重传一次也不触发，Tahoe 与 Reno 的行为会完全相同。
- 窗口行为全部写入指标快照（`cwnd_min/max`、`rwnd_min/max`）与时间序列，可直接画曲线做 Tahoe/Reno 对比。

### 2.6 RTT / RTO

- 按 RFC 6298 实现平滑：首样本 `SRTT = R`、`RTTVAR = R/2`，之后 `RTTVAR = (1-β)RTTVAR + β|SRTT-R|`、`SRTT = (1-α)SRTT + αR`、`RTO = SRTT + 4·RTTVAR`，`α=1/8`、`β=1/4`（`src/rudp/rto.py`）。
- 实现 Karn 算法：只有「从未重传过」的报文被确认时才采集样本。
- 实现指数退避与上下界钳制（`RTO_MIN=200 ms`、`RTO_MAX=3 s`），成功确认后恢复为估计值；拒绝负数与 `NaN` 样本，避免定时器永不触发。
- 指标计时改用 `time.perf_counter()`：Windows 的 `time.monotonic()` 分辨率约 15.6 ms，256 KiB 回环传输只占一个刻度，`duration` 会量化成 0 或 16 ms，吞吐量算出来是噪声。协议定时器仍用 `monotonic`（粗刻度只会让 RTO 略保守）。

### 2.7 双工传输引擎

- 单一事件循环 `TransferSession`（`src/rudp/file_transfer.py`）同时驱动发送窗口、接收交付、ACK 生成、定时器与零窗口探测。
- 这一步直接实现课程要求的「双向同时传输」：同一连接、同一 socket 上两个方向并行，收方向的数据不会在发方向被丢弃；ACK 可捎带在 DATA 报头上。
- 停等在引擎内以「窗口为 1 的 GBN」实现，语义等价但可参与双工循环；独立的 `StopAndWaitSender/Receiver` 保留为 V1 基线与教学对照。
- **修复发送窗口从未填满**：每轮只排队一条记录，发送方永远只有一个报文在途，滑动窗口、`cwnd` 增长、延迟 ACK 分组全部失效。改为按 `min(peer_rwnd, window_packets × MSS)` 预填后，理想链路 8.4 MB/s → 21 MB/s，5% 丢包 SR 59 KB/s → 599 KB/s。
- 文件发送：`FILE_META`（文件名 + 大小 + SHA-256）→ 多个 `FILE_CHUNK`（带偏移）→ `FILE_END`（最终摘要），按 `max_payload - 21` 切片，重传复用同一序号与 Payload。
- 文件接收：先写 `.<name>.<transfer_id>.part`，逐块校验偏移、累加 SHA-256，`FILE_END` 比对通过后才 `os.replace`；失败删除临时文件，保证「坏包不污染最终文件」。
- 收尾可靠性：`linger` 阶段在文件交付后继续应答重传并等待 FIN，修复「最后一个 ACK 丢失 → 接收方提前退出 → 明明收到文件却报失败」。
- 失败传播：本地放弃时发送 3 次 RST（丢一个就够对端等满整个空闲超时，实测 60.2 s → 0.9 s），对端报告完整原因而非「transfer idle timeout」。
- 异常与安全：拒绝路径穿越的文件名、重复 `FILE_META`、偏移错乱、同连接多传输；识别 RST 带原因退出；空闲超时与单包重传上限保护；`OutboundStream` 在流结束/`run()` 退出/`abort()` 三处释放文件句柄（否则 Windows 上源文件无法删除）。
- socket 所有权：`close(close_socket=False)` 允许服务端复用一个监听 socket 连续服务多个连接。

### 2.8 应用层控制

- 定义 `ControlCommand`（PAUSE / RESUME / CANCEL），实现 `CANCEL`：接收端立即以明确错误终止并删除临时文件，而不是忽略（否则对端以为取消生效，实际传输跑完并保存用户已放弃的文件）。
- 实现 `PAUSE` / `RESUME` 的实际语义：发送方停止排队新记录，但重传定时器照常运行，暂停不会变成需要靠空闲超时发现的停滞。
- 纯发送端也必须解析 CONTROL 记录（否则对端发来的暂停/取消会以「收到文件数据但没有配置输出文件」这种误导性错误终止）。
- 控制记录按 `transfer_id` 归属过滤，避免旧传输的 CANCEL 中止当前传输。

### 2.9 确定性故障注入

- 故障注入位于编码之后、`sendto` 之前，支持 `drop_rate`、`ack_drop_rate`、`duplicate_rate`、`reorder_rate`、`corrupt_rate`、`delay_ms`，使用 `random.Random(seed)` 保证可复现。
- 乱序注入采用「扣留一个数据报，下一报文先发、随后释放扣留报文」的同步实现，无需额外线程即可在线上制造真实反序到达。
- 修复扣留报文滞留问题：socket 空闲即主动释放，10% 乱序场景完成时间 10.5 s → 1.7 s，观测到的乱序包 10 → 47 个。
- 损坏注入只翻转末字节，确保报文仍可解码但 CRC32 必然失败，用于验证「校验失败不修改协议状态」。
- 注入器只影响发送路径，不修改发送缓存中的原始报文，保证重传内容与首次发送一致。

### 2.10 指标与实验平台

- `TransferMetrics`（`src/rudp/metrics.py`）：统计交付字节、DATA/ACK 报文数、重传、快速重传、超时、重复/乱序、校验错误、`cwnd/rwnd` 区间、RTT 统计、窗口时间序列，输出 UTF-8 JSON 与 CSV。
- 无有效测量时 `goodput` 输出 `null` 而非 0（接收端未解码 `FILE_META` 时交付字节为 0），避免 0 值污染中位数。
- `scripts/run_scenario.py`：自动挑空闲端口、启动 A/B 两个真实进程、生成确定性输入、比对 SHA-256、记录两端摘要与窗口序列、保存 stderr。
- `scripts/run_matrix.py`：按 `configs/matrix.json` 批量执行，覆盖 15 个场景 × 3 次重复。
- `scripts/summarize_results.py`：归并 CSV 并输出按「场景 × 角色 × 方向」的统计表（均值/中位数/标准差）；单次运行时 `stdev` 留空，避免把「样本不足」写成「完全稳定」。
- `scripts/plot_windows.py`：把窗口序列渲染成无第三方依赖的 SVG，可直接嵌入报告 PDF。
- `scripts/fuzz_transfer.py`：在配置空间随机采样（模式、payload、缓存、窗口、拥塞算法、两种延迟、五种故障率），断言「文件逐字节一致 / 无异常逃逸 / 接收端达到 CLOSED」。**第一次跑 40 次迭代就发现 3 次死锁**，全部是手写用例未覆盖的形状。

### 2.11 测试体系

- 129 个测试全部通过（89 单元 + 40 集成），全部使用真实 `127.0.0.1` UDP socket 与真实 A/B 子进程。
- 覆盖：编解码、序号回绕、配置校验与 BOM、流控记账、拥塞控制、RTO、选项协商、GBN/SR 状态机、故障注入、指标、文件装配、握手、停等、数据报往返、GBN/SR 文件传输、丢包/ACK 丢失/乱序/损坏恢复、空文件、顺序双向、同时双向、CLI 端到端、慢消费者窗口收缩、零窗口探测、FIN 丢失重传、同时关闭、TIME-WAIT 补发、暂停恢复、窗口阻塞恢复、失败传播。
- 故障场景通过覆写 `FaultInjector.transmit` 的测试子类实现确定性丢包，不依赖随机概率。
- 每个发现的真实缺陷都配一个回归用例，避免同类问题再次出现。

### 2.12 已修复的关键问题（评审记录）

| 问题 | 影响 | 处理 |
| --- | --- | --- |
| `--mode gbn/sr` 未接入 socket | 只能演示停等 | 统一 `TransferSession` 事件循环，三种模式共用收发路径 |
| 发送窗口从未填满 | 吞吐量锁死在「一报文一 RTT」 | 按窗口预填队列，理想链路 2.5 倍提升 |
| 末包 ACK 丢失导致假失败 | 已收到文件却报超时 | `linger` 阶段继续应答并等待 FIN |
| 重复 ACK 计数被 SACK 进展清零 | 快速重传从不触发，Tahoe/Reno 无法区分 | 按 RFC 5681 只看累计 ACK 是否推进 |
| GBN 快速重传只补基准 | 每次丢失都等 RTO | 重发整个窗口，1% 丢包 606 KB/s → 22.5 MB/s |
| 非零但过小的窗口死锁 | 双方健康却等到空闲超时 | 探测条件改为「窗口装不下下一条记录」，阈值按容量封顶 |
| 高丢包下握手必然失败 | 10% 损坏 178 s 后失败 | 三条存活规则 + 按配置推导握手预算，8.3 s 成功 |
| ICMP 端口不可达杀进程 | Windows 上单包丢失即崩溃 | 按丢包处理 |
| 监听 socket 只能服务一个连接 | 第二次 `accept()` 失败 | `close(close_socket=False)` |
| `CONTROL` 被静默忽略 | 取消不生效，仍保存用户放弃的文件 | 实现 PAUSE / RESUME / CANCEL |
| RST 只发一次 | RST 丢失后对端等满超时（60.2 s） | 发 3 次，0.9 s 送达 |
| 编解码器拒绝自己构造的报文 | `max_payload > 1200` 必然失败 | 默认上限改为协议上限 |
| `recvfrom` 缓冲硬编码 2048 | 大于 2 KiB 的报文被截断 | 按协议上限分配 |
| 文件句柄泄漏 | 失败后 Windows 无法删除源文件 | 三处释放 + `__del__` 兜底 |
| 配置文件带 BOM 解析失败 | 记事本保存即报错 | 改 `utf-8-sig` |
| 文档误删第 7、8 章 | RTT 与流量控制章节丢失 | 按代码重写恢复 |

### 2.13 工作量统计

| 类别 | 数量 |
| --- | --- |
| 传输层核心模块 | 18 个 Python 模块（`src/rudp/` + `rudp_endpoint.py`） |
| 核心代码 | 约 2.6k 行（不含测试） |
| 测试代码 | 约 1.6k 行，129 个用例 |
| 文档 | 13 份 Markdown，约 2.5k 行 |
| 场景配置 | 7 份配置 + 1 份 15 场景矩阵 |
| 实验与工具脚本 | 8 个（文档审计、微基准、场景运行、矩阵运行、结果汇总、窗口绘图与对比、模糊测试、提交打包） |
| CI 检查 | 编译、单测、集成测试、文档审计、配置校验、场景冒烟、打包安装、基准冒烟 |

## 3. 其他成员贡献（填写模板）

请按下表补齐，建议每人写 3—6 条可核验的交付物，不要只写「参与讨论」。

| 成员 | 贡献条目 | 证据（文件/截图/日志） |
| --- | --- | --- |
| 成员 B | 搭建 A/B 两台虚拟机与路由器拓扑 | `docs/figures/topology.png` |
| 成员 B | 使用 `tc netem` 配置丢包/时延/乱序链路并记录命令 | `docs/netem.md`、`results/raw/` |
| 成员 B | 完成 Wireshark 抓包，证明通信经过真实 UDP | `results/pcap/*.pcapng` |
| 成员 C | 技术报告排版与图表绘制 | `report/技术报告.pdf` |
| 成员 C | 10 分钟 PPT 与讲稿 | `presentation/slides.pptx` |
| 成员 C | 提交材料打包（组号-组长姓名.zip） | `submission/` |

## 4. 贡献占比建议

| 成员 | 建议占比 | 依据 |
| --- | --- | --- |
| 林洪宽 | 主要贡献（建议 65%—75%） | 协议设计、全部核心代码、双工引擎、测试体系、实验平台、工程化、文档与答辩 |
| 成员 B | 按实际填写 | 实验环境、链路配置、抓包取证 |
| 成员 C | 按实际填写 | 报告、PPT、材料整理 |

占比需全组确认后填写，最终以提交材料中的版本为准。

## 5. 核验方式

```powershell
# 查看提交记录与作者统计
git log --oneline --decorate
git shortlog -sne

# 统计各模块代码量
Get-ChildItem src -Recurse -Filter *.py | ForEach-Object {
    [pscustomobject]@{ File = $_.FullName; Lines = (Get-Content $_.FullName).Count }
}

# 运行全部测试
$env:PYTHONPATH = "src"
python -m unittest discover -s tests -v

# 复现一次 5% 丢包的 SR 传输
python scripts/run_scenario.py --scenario T2-arq-sr --config configs/loss-5pct.json `
    --mode sr --cc reno --size 262144 --repeats 3 --out results/raw

# 随机化端到端检查
python scripts/fuzz_transfer.py --iterations 40 --seed 7

# 生成报告用的统计表与窗口曲线
python scripts/summarize_results.py --input results/raw --output results/tables/summary.csv `
    --aggregate results/tables/aggregate.csv
python scripts/plot_windows.py --input results/raw --output results/figures
```
