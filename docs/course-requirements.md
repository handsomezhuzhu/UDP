# 课程作业要求核对表

本文根据课程作业 PDF 中“选题 3：基于 UDP 的可靠传输”整理，用于最终开发、实验和提交前逐项核对。

## 1. 题目原始要求对应关系

| PDF 要求 | 项目落实方式 | 证据位置或交付物 |
| --- | --- | --- |
| A、B 通过 UDP 实现双向数据传输 | A、B 都使用真实 UDP socket，两个方向各自维护发送和接收状态 | `docs/protocol.md`、端到端双向测试、A/B 源码包 |
| 在 UDP 中实现类似 TCP 的可靠传输核心功能 | 自定义可靠传输层，不调用现成 TCP/QUIC 可靠传输库 | `docs/architecture.md`、`docs/algorithms.md`、源码 |
| 流量控制 | `receive_window`、接收缓存、零窗口探测 | `docs/protocol.md`、`docs/algorithms.md`、流量控制实验 |
| 拥塞控制 | 慢启动、拥塞避免、AIMD、Tahoe/Reno 对比 | `docs/algorithms.md`、`cwnd` 曲线 |
| 丢包检测和数据重发 | 序号、累计 ACK、SACK、RTO、超时重传、快速重传 | `docs/protocol.md`、`docs/algorithms.md`、丢包实验 |
| 自由决定重传触发机制 | V1 使用超时重传，V2 增加三个重复 ACK 和 SACK 缺口检测 | `docs/algorithms.md` |
| 自由决定重传方式 | V1 实现 GBN，V2 实现 Selective Repeat，做重传量对比 | `docs/testing.md` |
| 设计计算机之间的寻址、标识、数据封装、数据与信令传递 | UDP 地址、`connection_id`、固定头部、应用记录、握手和控制消息 | `docs/protocol.md` |
| 设计并实现可靠传输方法和双方信息交互 | 连接建立、双向 ACK、窗口通告、数据和控制消息交互 | `docs/state-machine.md`、`docs/protocol.md` |
| 设计实验验证自定义 TCP 可靠传输功能有效 | 无丢包、丢包、ACK 丢失、乱序、损坏、延迟、抖动、带宽和双向实验 | `docs/testing.md`、实验原始日志和图表 |
| 组件可以使用虚拟机 | A、B 和路由器可以放在虚拟机中 | 实验拓扑图、运行说明 |
| 不允许采用程序模拟方式 | 程序只实现协议和故障注入，通信必须经过真实 UDP socket；不能用函数调用模拟网络传输 | 运行命令、抓包或 socket 日志、源代码 |

## 2. 老师特别强调的限制

### 2.1 必须是 UDP 之上的自定义实现

程序必须调用真实的 UDP socket，例如 Python 的：

```python
socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
```

以下方式不能作为最终实现：

- 直接使用 TCP socket。
- 直接使用 QUIC、可靠 UDP 或现成 ARQ 库完成核心功能。
- 用函数调用、共享内存、文件复制或队列直接模拟 A 到 B 的网络传输。
- 只在一个进程内调用发送函数和接收函数而没有 UDP 网络路径。

故障注入可以由程序完成，但故障注入只能作用于已经编码好的 UDP 数据报发送路径，不能代替真实 socket 通信。

### 2.2 不能只写理论或只做演示

最终必须同时具备：

1. 可运行的 A、B 端程序。
2. 自行设计的报文和通信流程。
3. 可靠传输算法的实际代码。
4. 可以复现的实验命令。
5. 运行日志、实验数据和结果分析。

只有协议介绍而没有详细实现、实验过程或对比数据，不能满足作业要求。

### 2.3 网络性能必须测量和分析

实验至少要覆盖：

- 网络拥塞或带宽限制
- 时延
- 丢包
- 时延抖动
- 乱序条件
- 双向同时传输

每种关键条件至少运行三次，并记录配置、随机种子、文件哈希、完成时间、吞吐量、重传次数、RTT、`cwnd` 和 `rwnd`。报告需要解释这些网络条件对整体性能的影响。

如果条件允许，进一步尝试优化方法。可以选择 ACK 捎带、延迟 ACK 或 XOR FEC，但优化内容必须建立在可靠基线已经正确的前提上。

## 3. 提交材料核对

课程作业要求的提交文件包括：

| 材料 | 必须包含的内容 | 当前准备位置 |
| --- | --- | --- |
| 技术报告 PDF | 设计思路、设计原理、设计依据、通信方法、实施方法、代码流程图、运行结果分析、问题和解决方案 | `docs/` 设计文档、后续 `report/` |
| 源代码包 | 按运行点 A、B 区分打包的全部源代码 | `src/`、后续 `submission/A` 和 `submission/B` |
| PPT | 不超过 10 分钟的技术方案分享 | 后续 `presentation/` |
| 成员贡献 | 清楚标注每位成员承担的工作 | `docs/contribution.md` |
| 压缩包 | 文件名使用“组号-组长姓名.zip”，内部包含 PDF 技术报告、PPT、成员贡献和代码文件夹 | 后续 `submission/` |

PDF 中还要求清楚标注每位成员的贡献。不能只在 Git 提交记录中隐含体现，最终材料中需要单独提供贡献说明。

## 4. 最终验收闸门

### 协议和代码

- [x] A、B 都通过真实 UDP socket 通信。
- [x] A、B 可以双向传输文件或消息。
- [x] 报文包含寻址所需的 UDP 地址和协议层连接标识。
- [x] 报文包含序号、ACK、窗口、长度和校验和。
- [x] 具备超时重传。
- [x] 具备流量控制。
- [x] 具备拥塞控制。
- [x] 能处理丢包、重复、乱序和损坏。
- [x] 应用层最终收到的数据顺序正确且内容一致。

### 实验和分析

- [x] 有无丢包基线实验（`T0-ideal-*`，`configs/no_loss.json`）。
- [x] 有随机丢包实验（`T1-arq-*` 1%、`T2-arq-*` 5%）。
- [x] 有 ACK 丢失实验（`tests/integration/test_stop_and_wait.py` 丢弃首个 ACK；`configs/loss-*.json` 的 `ack_drop_rate`）。
- [x] 有乱序实验（`T4-reorder`，`configs/reorder-10pct.json`，10% 乱序）。
- [x] 有抖动实验（`T3-jitter`，`configs/jitter.json` 的 `delay_ms` + `jitter_ms`）。
- [ ] 有带宽限制实验（需 `tc netem` 限速；注入器不模拟带宽，不能声称已具备——抖动已由注入器支持，带宽仍不可以）。
- [x] 有双向同时传输实验（`T8-duplex`，`--duplex`）。
- [x] 有 GBN 与 SR 的对比（`T1-arq-*` / `T2-arq-*` 成对运行，同一拥塞算法）。
- [x] 有 Tahoe 与 Reno 的对比（`T3-cc-*`，高时延链路上差异可复现）。
- [x] 有拥塞窗口和接收窗口曲线（`--trace` 输出序列，`scripts/plot_windows.py --compare` 出图）。
- [x] 每项结果有原始数据和可复现命令（`scripts/run_scenario.py` / `run_matrix.py` / `summarize_results.py`）。

### 提交和答辩

- [ ] 技术报告包含代码流程图和运行结果分析。
- [x] A、B 源代码可以按运行点单独说明和运行（`scripts/package_submission.py` 生成 A/ 与 B/，解压后实测可传输）。
- [ ] PPT 控制在 10 分钟以内。
- [x] 成员贡献单独列出（`docs/contribution.md`）。
- [ ] 最终压缩包文件名符合老师要求。
- [ ] 最终压缩包命名为“组号-组长姓名.zip”。
- [ ] 演示时能说明为什么 UDP 之上需要序号、ACK、窗口和重传。
- [ ] 演示时能展示一次真实丢包后的恢复过程（可用 `configs/loss-5pct.json` 现场演示）。

### 4.1 勾选依据

`[x]` 表示仓库中已有实现与自动化证据，可以用一条命令复现；`[ ]` 表示需要人工完成（报告、PPT、答辩），或需要 `tc netem` 这类仓库外条件，不能仅凭代码存在就勾选。

| 项目 | 复现命令 |
| --- | --- |
| 协议与代码 | `python -m unittest discover -s tests -v`（140 个用例） |
| 全部场景实验 | `python scripts/run_matrix.py --matrix configs/matrix.json` |
| 统计表 | `python scripts/summarize_results.py --input results/raw --aggregate results/tables/aggregate.csv` |
| 窗口曲线 | `python scripts/plot_windows.py --input results/raw --compare --compare-prefix 2` |
| 随机化回归 | `python scripts/fuzz_transfer.py --iterations 40 --seed 7` |
| 提交打包 | `python scripts/package_submission.py --group 12 --leader 林洪宽 --check` |

`package_submission.py --check` 会明确列出仍缺的材料（报告 PDF、PPT），并在缺失时返回非零——提交前运行它即可知道还差什么。

### 4.1 勾选依据

`[x]` 表示仓库中已有实现与自动化测试证据：协议与代码部分对应 61 个单元/集成测试（`python -m unittest discover -s tests -v`），A/B 运行入口对应 `python -m rudp_endpoint --help`。`[ ]` 表示需要额外的人工实验、截图、报告或材料整理，不能仅凭代码存在就勾选。
