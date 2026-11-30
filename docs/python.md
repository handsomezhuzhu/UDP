# Python 实现约定

## 1. 语言和版本

项目最终使用 Python 3.10 或更高版本。第一版只使用 Python 标准库，避免第三方可靠传输库掩盖协议实现。

推荐标准库：

| 标准库 | 用途 |
| --- | --- |
| `socket` | 真实 UDP socket |
| `selectors` | UDP 和定时器事件循环 |
| `struct` | 网络字节序报文编码 |
| `zlib` | CRC32 |
| `hashlib` | SHA-256 文件校验 |
| `time` | 单调时钟和 RTT/RTO |
| `argparse` | 命令行参数 |
| `json` | 配置文件和结果摘要 |
| `csv` | 结构化实验日志 |
| `threading` | 可选的应用层文件读取线程 |
| `queue` | 应用线程和协议事件循环之间的队列 |
| `unittest` | 单元和集成测试 |
| `unittest.mock` | socket 和故障场景测试替身 |
| `subprocess` | 实验脚本启动 A/B 端点 |

`asyncio` 也可以实现 UDP，但第一版推荐 `selectors + socket`。这种写法更容易在报告中画出“接收、定时器、应用队列、发送”的事件循环，也更接近课程中对 I/O 多路复用的学习内容。

## 2. 推荐目录

```text
src/
├─ rudp/
│  ├─ __init__.py
│  ├─ constants.py
│  ├─ sequence.py
│  ├─ checksum.py
│  ├─ packet.py
│  ├─ options.py
│  ├─ rto.py
│  ├─ connection.py
│  ├─ flow_control.py
│  ├─ congestion_control.py
│  ├─ arq/
│  │  ├─ stop_and_wait.py
│  │  ├─ go_back_n.py
│  │  └─ selective_repeat.py
│  ├─ application/
│  │  └─ records.py
│  ├─ fault_injector.py
│  ├─ metrics.py
│  └─ file_transfer.py
└─ rudp_endpoint.py
tests/
├─ unit/
└─ integration/
scripts/
├─ audit_docs.py
├─ benchmark_wire.py
├─ run_scenario.py
├─ run_matrix.py
└─ summarize_results.py
```

`file_transfer.py` 是双工事件循环，`metrics.py` 存放传输指标，`options.py` 存放握手 TLV，`rto.py` 存放 RTT/RTO 估计。这些模块在 V0.1 的目录草案中尚未出现，属于 V0.2 的落地结构。

## 3. Python 报文编码

协议头使用 `struct.Struct` 的显式大端格式，必须在测试中断言 `HEADER_SIZE == 44`。不要使用 `pickle`、`json` 或 Python 对象直接作为线上报文。应用层控制消息可以使用 UTF-8，但可靠传输层头部必须是固定二进制格式。

推荐的编码流程：

```python
def encode_packet(packet: Packet) -> bytes:
    validate_packet(packet)
    header = pack_header(packet, checksum=0)
    checksum = zlib.crc32(header + packet.payload) & 0xffffffff
    return pack_header(packet, checksum=checksum) + packet.payload
```

解码时必须先检查长度和 `payload_length`，再校验 CRC32。校验失败不能修改连接状态、ACK 或缓存。

## 4. 事件循环

建议由一个线程独占连接状态，避免发送缓存、接收缓存和拥塞窗口被多个线程同时修改。

```python
while connection.running:
    timeout = connection.next_timeout(now=clock.monotonic())
    events = selector.select(timeout)

    for key, _ in events:
        if key.fileobj is udp_socket:
            datagram, peer = udp_socket.recvfrom(MAX_DATAGRAM)
            connection.on_datagram(datagram, peer)

    connection.on_application_events()
    connection.on_timers(clock.monotonic())
    connection.flush_ack()
    connection.flush_retransmissions()
    connection.flush_new_data()
```

应用层文件读取可以使用小块读取和 `queue.Queue`。文件线程只能产生应用记录，不能修改协议序号、ACK、窗口或拥塞状态。

## 5. Python 运行命令

B 端：

```powershell
$env:PYTHONPATH = "src"
python -m rudp_endpoint --role B --bind 0.0.0.0:9002 --output results/received.bin --mode sr --cc reno --config configs/no_loss.json --log results/raw/b.json
```

A 端：

```powershell
$env:PYTHONPATH = "src"
python -m rudp_endpoint --role A --bind 0.0.0.0:9001 --peer 192.168.56.12:9002 --input testdata/sample.bin --mode sr --cc reno --config configs/loss-1pct.json --log results/raw/a.json
```

双向同时传输时，两端都同时提供 `--input` 和 `--output`：

```powershell
python -m rudp_endpoint --role B --bind 0.0.0.0:9002 --input b_to_a.bin --output a_to_b.bin --mode sr --cc reno
python -m rudp_endpoint --role A --bind 0.0.0.0:9001 --peer 192.168.56.12:9002 --input a_to_b.bin --output b_to_a.bin --mode sr --cc reno
```

A、B 使用同一程序入口，通过 `--role` 区分运行点。提交时在运行说明中分别给出 A、B 命令。`--mode` 在两端必须一致，否则握手会回 RST 并失败。

## 6. Python 测试和 Benchmark

```powershell
$env:PYTHONPATH = "src"
python -m unittest discover -s tests/unit -v
python -m unittest discover -s tests/integration -v
python scripts/run_scenario.py --scenario T2-loss-5pct --config configs/loss-5pct.json --mode sr --cc reno --size 262144 --repeats 3 --out results/raw
python scripts/run_matrix.py --matrix configs/matrix.json --out results/raw
python scripts/summarize_results.py --input results/raw --output results/tables/summary.csv
python scripts/audit_docs.py
python scripts/benchmark_wire.py --rounds 100000
```

Python 没有 Go `testing.B` 这样的内置 Benchmark API。建议使用 `time.perf_counter_ns()` 测量报文编码、解码、CRC32、ACK 位图和接收缓存操作，并使用真实 UDP 端到端测试测量文件完成时间、有效吞吐量、重传次数、RTT、`cwnd` 和 `rwnd`。`scripts/benchmark_wire.py` 已经给出编解码微基准的写法，`scripts/run_scenario.py` 负责端到端测量。

## 7. Python 实现中的特别注意事项

- 使用 `time.monotonic_ns()`，不要用 `time.time()` 做超时判断。
- `struct.pack` 和 `struct.unpack` 使用网络字节序 `!`。
- `zlib.crc32` 的结果使用 `& 0xffffffff` 规范化。
- `recvfrom` 的缓冲区要大于最大 UDP 数据报，避免截断。
- socket 不能永久阻塞，否则重传定时器会失效。
- 文件先写临时文件，SHA-256 校验通过后再改名。
- 日志不要输出完整 Payload，避免日志 I/O 改变吞吐量。
- 故障注入使用 `random.Random(seed)`，保证实验可复现。
- 线程只负责应用文件读取或结果写入，协议状态统一在事件循环中修改。
- 不能用 `asyncio`、线程队列或函数调用代替 A、B 之间的真实 UDP 传输。
