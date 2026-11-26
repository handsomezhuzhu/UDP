"""JSON configuration loading and validation."""

from __future__ import annotations

from dataclasses import dataclass
import json
from pathlib import Path


@dataclass(frozen=True, slots=True)
class TransportConfig:
    max_payload: int = 1200
    receive_buffer_bytes: int = 65536
    window_packets: int = 32
    max_retransmissions: int = 12
    idle_timeout_ms: int = 30000


@dataclass(frozen=True, slots=True)
class TimerConfig:
    initial_rto_ms: int = 1000
    min_rto_ms: int = 200
    max_rto_ms: int = 3000
    ack_delay_ms: int = 0
    time_wait_ms: int = 6000


@dataclass(frozen=True, slots=True)
class CongestionConfig:
    initial_cwnd_packets: int = 2
    initial_ssthresh_packets: int = 16
    algorithm: str = "reno"


@dataclass(frozen=True, slots=True)
class FaultInjectionConfig:
    enabled: bool = False
    seed: int = 1
    drop_rate: float = 0.0
    ack_drop_rate: float = 0.0
    duplicate_rate: float = 0.0
    reorder_rate: float = 0.0
    corrupt_rate: float = 0.0
    delay_ms: int = 0


@dataclass(frozen=True, slots=True)
class Config:
    transport: TransportConfig = TransportConfig()
    timer: TimerConfig = TimerConfig()
    congestion: CongestionConfig = CongestionConfig()
    fault_injection: FaultInjectionConfig = FaultInjectionConfig()


def _section(data: dict, name: str) -> dict:
    value = data.get(name, {})
    if not isinstance(value, dict):
        raise ValueError(f"configuration section {name!r} must be an object")
    return value


def _validate(config: Config) -> Config:
    if config.transport.max_payload < 1:
        raise ValueError("max_payload must be positive")
    if config.transport.receive_buffer_bytes < config.transport.max_payload:
        raise ValueError("receive buffer must hold at least one payload")
    if config.transport.window_packets < 1 or config.transport.window_packets > 32:
        raise ValueError("window_packets must be between 1 and 32")
    if not (
        config.timer.min_rto_ms
        <= config.timer.initial_rto_ms
        <= config.timer.max_rto_ms
    ):
        raise ValueError("RTO values must be min <= initial <= max")
    valid_algorithms = {"none", "tahoe", "reno"}
    if config.congestion.algorithm not in valid_algorithms:
        raise ValueError("congestion algorithm must be none, tahoe or reno")
    rates = (
        config.fault_injection.drop_rate,
        config.fault_injection.ack_drop_rate,
        config.fault_injection.duplicate_rate,
        config.fault_injection.reorder_rate,
        config.fault_injection.corrupt_rate,
    )
    if any(rate < 0 or rate > 1 for rate in rates):
        raise ValueError("fault-injection rates must be between 0 and 1")
    return config


def load(path: Path | None) -> Config:
    if path is None:
        return Config()
    data = json.loads(path.read_text(encoding="utf-8"))
    if not isinstance(data, dict):
        raise ValueError("configuration root must be an object")
    transport = _section(data, "transport")
    timer = _section(data, "timer")
    congestion = _section(data, "congestion")
    fault = _section(data, "fault_injection")
    return _validate(
        Config(
            transport=TransportConfig(**transport),
            timer=TimerConfig(**timer),
            congestion=CongestionConfig(**congestion),
            fault_injection=FaultInjectionConfig(**fault),
        )
    )
