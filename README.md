# 基于 UDP 的可靠双向传输（Reliable UDP）

本项目是《计算机网络》课程作业「选题 3：基于 UDP 的可靠传输」的完整实现。A、B 两个端点通过**真实的 UDP socket** 通信，在 UDP 之上自行设计并实现了一个简化传输层，包含连接管理、序号与确认、超时重传、滑动窗口、选择性重传、流量控制和拥塞控制。

项目不使用 TCP、QUIC 或任何第三方可靠传输库，也不通过函数调用或共享内存模拟网络传输；所有可靠性逻辑都运行在真实 UDP 数据报之上。

- 当前版本：`0.7.0`
- 语言与依赖：Python 3.10+，只使用标准库
- 测试：单元测试与基于真实回环 UDP socket 的集成测试
- 文档：[技术文档索引](docs/README.md)、[变更日志](CHANGELOG.md)

## 1. 功能一览

| 能力 | 实现位置 | 说明 |
| --- | --- | --- |
| 自定义报文格式 | `src/rudp/packet.py` | 44 字节固定头部 + Payload，网络字节序，CRC32 覆盖全报文 |
| 三次握手与选项协商 | `src/rudp/connection.py`、`src/rudp/options.py` | SYN / SYN-ACK / ACK，TLV 协商 ARQ 模式、窗口、MSS、SACK 宽度 |
| 停等协议 | `src/rudp/arq/stop_and_wait.py` | V1 基线，单报文在途、超时重传 |
| Go-Back-N | `src/rudp/arq/go_back_n.py` | 累计 ACK、基准定时器、整窗回退 |
| Selective Repeat | `src/rudp/arq/selective_repeat.py` | 乱序缓存、32 位 SACK 位图、单包重传 |
| 延迟 ACK | `src/rudp/file_transfer.py` | `ack_delay_ms`：最多延两个报文或 N 毫秒；乱序、零窗口、延迟为 0 时立即确认 |
| 流量控制 | `src/rudp/flow_control.py`、接收窗口通告 | `receive_window` 字节通告 + 零窗口探测 + 慢消费者模拟 |
| 拥塞控制 | `src/rudp/congestion_control.py` | 慢启动、拥塞避免、Tahoe / Reno、快速重传与快速恢复 |
| RTT / RTO | `src/rudp/rto.py` | RFC 6298 平滑估计、Karn 算法、指数退避、上下界钳制 |
| 双工传输引擎 | `src/rudp/file_transfer.py` | 单事件循环同时驱动收发两个方向，ACK 可捎带 |
| 故障注入 | `src/rudp/fault_injector.py` | 丢包、ACK 丢包、重复、乱序、损坏、固定时延，固定随机种子可复现 |
| 指标与实验 | `src/rudp/metrics.py`、`scripts/` | 吞吐量、重传、RTO、`cwnd`、`rwnd`，CSV/JSON 汇总 |
| 断点续传、加密、多连接复用 | 未实现 | 属于 V6 之后的扩展，报告中明确列为未来工作 |

## 2. 快速开始

仓库根目录执行，A、B 两端使用同一个入口，用 `--role` 区分。

### 2.1 直接运行两端（PowerShell）

```powershell
$env:PYTHONPATH = "src"

# B 端：监听 9002，把收到的文件写到 received.bin
python -m rudp_endpoint --role B --bind 0.0.0.0:9002 --output received.bin `
    --mode sr --cc reno --config configs/no_loss.json --log results/raw/b.json

# A 端：连接 B，发送 testdata/sample.bin
python -m rudp_endpoint --role A --bind 0.0.0.0:9001 --peer 127.0.0.1:9002 --input testdata/sample.bin `
    --mode sr --cc reno --config configs/no_loss.json --log results/raw/a.json
```

把 `--config` 换成 `configs/loss-5pct.json`、`configs/reorder-10pct.json`、`configs/high-delay.json` 或 `configs/slow-consumer.json` 即可复现丢包、乱序、时延和慢接收方场景。

### 2.2 双向同时传输

两端都同时给出 `--input` 和 `--output` 时，收发两个方向在**同一个连接、同一个 socket** 上并行进行：

```powershell
python -m rudp_endpoint --role B --bind 0.0.0.0:9002 `
    --input b_to_a.bin --output a_to_b.bin --mode sr --cc reno

python -m rudp_endpoint --role A --bind 0.0.0.0:9001 --peer 127.0.0.1:9002 `
    --input a_to_b.bin --output b_to_a.bin --mode sr --cc reno
```

### 2.3 命令行参数

| 参数 | 必需 | 说明 |
| --- | --- | --- |
| `--role A\|B` | 是 | A 主动连接，B 监听 |
| `--bind IP:PORT` | 是 | 本地 UDP 地址 |
| `--peer IP:PORT` | A 必需 | B 的 UDP 地址 |
| `--input FILE` | 否 | 握手后发送的文件 |
| `--output FILE` | 否 | 接收文件路径；SHA-256 校验通过后才替换目标文件 |
| `--mode stop\|gbn\|sr` | 否 | ARQ 模式，默认 `stop` |
| `--cc none\|tahoe\|reno` | 否 | 拥塞控制，默认取配置文件中的算法 |
| `--config FILE` | 否 | JSON 配置 |
| `--log FILE` | 否 | 运行摘要（JSON，含所有指标） |
| `--trace FILE` | 否 | 窗口序列 CSV（`elapsed_ms,cwnd_bytes,rwnd_bytes,flight_bytes`） |
| `--read-delay-ms N` | 否 | 把收到的记录延迟 N 毫秒再消费，用于模拟慢接收方（覆盖 `transport.consumer_delay_ms`） |
| `--ack-delay-ms N` | 否 | 延迟 ACK：按序 DATA 的独立 ACK 最多推迟 N 毫秒，每两个 DATA 至少确认一次；取值 `[0, 500]` 且小于 `min_rto_ms`，停等模式忽略（覆盖 `timer.ack_delay_ms`） |
| `--close-timeout` | 否 | FIN 单次等待时间，默认 0.2 s |
| `--quiet` | 否 | 不打印摘要，只写 `--log` |

两端 `--mode` 必须一致：ARQ 模式在握手阶段协商，不一致会返回 RST 并让握手失败，不会静默降级。

## 3. 测试

```powershell
$env:PYTHONPATH = "src"
python -m unittest discover -s tests/unit -v
python -m unittest discover -s tests/integration -v
```

集成测试全部启动真实 UDP socket 和真实的 A/B 子进程：握手、停等、GBN、SR、丢包/ACK 丢失恢复、乱序恢复、空文件、顺序双向、同时双向、收尾 ACK 丢失重传、慢消费者下的窗口收缩与窗口更新、零窗口探测、FIN 丢失重传、延迟 ACK（合并确认、定时器到期、停等例外、混合配置双向），以及命令行入口的端到端用例。

## 4. 实验

```powershell
$env:PYTHONPATH = "src"

# 单个场景，重复 3 次
python scripts/run_scenario.py --scenario T2-loss-5pct --config configs/loss-5pct.json `
    --mode sr --cc reno --size 262144 --repeats 3 --out results/raw

# 场景矩阵（configs/matrix.json 定义了 16 个场景 × 3 次）
python scripts/run_matrix.py --matrix configs/matrix.json --out results/raw

# 汇总为 CSV 并打印吞吐量统计
python scripts/summarize_results.py --input results/raw --output results/tables/summary.csv

# 按场景统计（报告表格用：均值/中位数/标准差）
python scripts/summarize_results.py --input results/raw --aggregate results/tables/aggregate.csv

# 组装提交材料（组号-组长姓名.zip，缺报告/PPT 时会列出并返回非零）
python scripts/package_submission.py --group 12 --leader 林洪宽 --check

# 把每份窗口序列渲染成 SVG 曲线（无第三方依赖）
python scripts/plot_windows.py --input results/raw --output results/figures

# 叠加对比图（把 T3-cc-tahoe 与 T3-cc-reno 的 cwnd 曲线合并到一张图）
python scripts/plot_windows.py --input results/raw --output results/figures --compare --compare-prefix 2
```

每次运行都会保存输入文件哈希、随机种子、配置路径、A/B 两端 JSON 摘要、窗口序列 CSV 和原始 stderr，满足「每项结果有原始数据和可复现命令」的验收要求。`--trace FILE` 可以单独指定某个端点的窗口序列输出位置。

## 5. 目录结构

```text
src/
├─ rudp_endpoint.py          命令行入口（A/B 同一程序）
└─ rudp/
   ├─ constants.py           协议常量与 flags
   ├─ packet.py              报头编解码与 CRC32 校验
   ├─ sequence.py            模 2^32 序号运算
   ├─ options.py             握手 TLV 选项编解码与协商
   ├─ connection.py          握手、关闭、收发封装
   ├─ arq/                   停等、GBN、SR 状态机
   ├─ flow_control.py        接收窗口记账
   ├─ congestion_control.py  Tahoe / Reno
   ├─ rto.py                 RTT 平滑与 RTO 退避
   ├─ fault_injector.py      确定性故障注入
   ├─ metrics.py             传输指标与 JSON 摘要
   ├─ file_transfer.py       双工传输引擎（文件切片/重组/校验）
   └─ application/records.py 应用层记录格式
configs/                     场景配置（无丢包、1%、5%、乱序、高时延、慢消费者、延迟 ACK、矩阵）
scripts/                     文档审计、微基准、场景运行、汇总与窗口曲线绘图
tests/unit, tests/integration
docs/                        设计、协议、算法、测试、贡献说明
```

## 6. 进一步阅读

- 协议字段与语义：[docs/protocol.md](docs/protocol.md)
- 算法与伪代码：[docs/algorithms.md](docs/algorithms.md)
- 状态机：[docs/state-machine.md](docs/state-machine.md)
- 测试与实验设计：[docs/testing.md](docs/testing.md)
- 课程要求逐条核对：[docs/course-requirements.md](docs/course-requirements.md)
- 成员贡献：[docs/contribution.md](docs/contribution.md)
