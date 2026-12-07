# Tasks

## 1. 配置与命令行

- [x] 1.1 在 `src/rudp/config.py` 的 `_validate` 中把 `ack_delay_ms` 校验改为 `0 <= ack_delay_ms <= 500` 且 `ack_delay_ms < min_rto_ms`；在 `tests/unit/test_config.py` 增加越上限、等于 `min_rto_ms`、负数三个用例并通过 `python -m unittest tests.unit.test_config`
- [x] 1.2 在 `src/rudp_endpoint.py` 增加 `--ack-delay-ms N`，覆盖 `timer.ack_delay_ms` 后复用 `_validate` 校验；在 `tests/integration/test_cli.py` 增加非法值（`-1`）以参数错误退出的用例并通过
- [x] 1.3 更新 `README.md` 2.3 参数表与 `docs/implementation.md` 配置说明中的 `ack_delay_ms` 含义、取值范围和停等模式例外，`python scripts/audit_docs.py` 通过

## 2. 指标

- [x] 2.1 在 `src/rudp/metrics.py` 的 `TransferMetrics` 增加 `delayed_acks` 与 `ack_delay_ms` 字段并写入 `summary()`；`tests/unit/test_metrics.py` 断言摘要包含两个字段且默认值为 0
- [x] 2.2 在 `scripts/summarize_results.py` 的输出列加入 `ack_delay_ms`、`delayed_acks`；`tests/unit/test_summarize_results.py` 断言 CSV 表头含这两列

## 3. 传输引擎中的延迟 ACK

- [x] 3.1 在 `TransferSession.__init__` 计算 `effective_ack_delay`（停等模式为 0），并新增可选参数 `ack_delay_ms` 覆盖配置值，透传到 `transfer()`；默认 0 时运行全部现有测试 `python -m unittest discover -s tests/unit` 与 `-s tests/integration` 仍全部通过
- [x] 3.2 用 `ack_urgent` / `ack_deferred_count` / `ack_deadline` 取代 `ack_pending`（design D1）：FIN、PROBE、窗口更新置紧急；`run()` 按「已捎带 → 清除；紧急或计数≥2或到期 → 发送」判定，并在合并或到期发送时累加 `delayed_acks`；现有测试全部通过
- [x] 3.3 在 `_on_data` 按 design D2 用 `receive_next` 前进量和 SR `buffered_bytes` 区分可延迟与紧急确认
- [x] 3.4 在 `_next_wait()` 中加入 `ack_deadline` 截止时间，保证单个 DATA 在约 `ack_delay_ms` 后被确认，而不是等到 0.2 s 的默认轮询
- [x] 3.5 新增 `tests/integration/test_delayed_ack.py`（真实 UDP socket，复用 `test_windowed_transfer.py` 的配置风格，`min_rto_ms=40`、`ack_delay_ms=10`），覆盖：SR/GBN 无丢包时接收方 `ack_packets_sent` 少于 `ack_delay_ms=0` 的对照且 `delayed_acks > 0`；单报文文件在延迟到期后完成；乱序注入时文件完整；停等模式 `delayed_acks == 0`；FIN 立即确认（关闭在 linger 期限内完成）
- [x] 3.6 在 `tests/integration/test_delayed_ack.py` 增加：1% 丢包 SR + Reno 文件 SHA-256 一致；A 端 `ack_delay_ms=0`、B 端 `ack_delay_ms=10` 的同时双向传输两个方向都完整
- [x] 3.7 改写 `docs/algorithms.md` 6.1 节为实际实现（紧急事件清单、两报文合并、定时器、停等例外、捎带优先），`docs/testing.md` 验收表增加延迟 ACK 条目并指向 `test_delayed_ack.py`，`docs/README.md` 功能表把延迟 ACK 标为已实现；`python scripts/audit_docs.py` 通过

## 4. 实验配置

- [x] 4.1 新增 `configs/delayed-ack.json`（以 `configs/loss-1pct.json` 为基础，`ack_delay_ms: 10`），在 `configs/matrix.json` 增加 `T9-delayed-ack-sr` 场景（SR + Reno、262144 字节）；用 `python scripts/run_scenario.py --scenario T9-delayed-ack-sr --config configs/delayed-ack.json --mode sr --cc reno --size 262144 --repeats 3 --out results/raw` 运行成功
- [x] 4.2 对 `T1-loss-1pct-sr` 与 `T9-delayed-ack-sr` 运行 `summarize_results.py --aggregate`，确认 `ack_packets_sent` 下降、记录 goodput 均值/中位数对比；在 `docs/testing.md` 实验场景表中加入 T9 一行

## 5. 发布与集成检查

- [x] 5.1 在 `CHANGELOG.md` 新增 `v0.5.0` 条目（新增延迟 ACK、`--ack-delay-ms`、`delayed_acks`、T9 场景；修复 `ack_delay_ms` 被静默忽略），把 `pyproject.toml` 与 `src/rudp/__init__.py` 版本改为 `0.5.0`，同时修正 `README.md` 中过期的「当前版本 0.2.0」与测试数量
- [x] 5.2 以 CI 的方式本地全量验证：`python -m compileall -q src tests scripts`、`python scripts/audit_docs.py`、`python -W error -m unittest discover -s tests/unit`、`python -W error -m unittest discover -s tests/integration` 全部通过

## Workflow follow-up

- 评审通过并合并后，执行 `openspec archive add-delayed-ack`，把 `ack-policy` 规格归档到 `openspec/specs/`。
