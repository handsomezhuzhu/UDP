"""JSON configuration loading and validation."""

from __future__ import annotations

from dataclasses import dataclass, replace
import json
import warnings
from pathlib import Path

from .application.records import RECORD_HEADER_SIZE
from .constants import HEADER_SIZE, MAX_PAYLOAD


@dataclass(frozen=True, slots=True)
class TransportConfig:
    max_payload: int = 1200
    receive_buffer_bytes: int = 65536
    window_packets: int = 32
    max_retransmissions: int = 12
    idle_timeout_ms: int = 30000
    consumer_delay_ms: int = 0


@dataclass(frozen=True, slots=True)
class TimerConfig:
    initial_rto_ms: int = 1000
    min_rto_ms: int = 200
    max_rto_ms: int = 3000
    ack_delay_ms: int = 0
    # Post-FIN linger. This is not TCP's 2*MSL: the only thing TIME-WAIT has
    # to absorb here is a retransmitted FIN, so a fraction of a second is
    # enough and a multi-second wait would distort every measured run.
    time_wait_ms: int = 250
    linger_ms: int = 1500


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
    # Uniform jitter added on top of delay_ms, in milliseconds. Modelling
    # it here keeps the 'does jitter change the result' experiment inside
    # the repository instead of depending on a tc netem setup.
    jitter_ms: int = 0


@dataclass(frozen=True, slots=True)
class Config:
    transport: TransportConfig = TransportConfig()
    timer: TimerConfig = TimerConfig()
    congestion: CongestionConfig = CongestionConfig()
    fault_injection: FaultInjectionConfig = FaultInjectionConfig()


MAX_ACK_DELAY_MS = 500


def with_ack_delay(config: Config, ack_delay_ms: int | None) -> Config:
    """Return ``config`` with ``timer.ack_delay_ms`` overridden and validated.

    The configuration is validated even without an override, so a ``Config``
    built directly in Python cannot bypass the ack delay limits.
    """

    if ack_delay_ms is None:
        return _validate(config)
    return _validate(
        replace(config, timer=replace(config.timer, ack_delay_ms=ack_delay_ms))
    )


def _section(data: dict, name: str) -> dict:
    value = data.get(name, {})
    if not isinstance(value, dict):
        raise ValueError(f"configuration section {name!r} must be an object")
    return value


def _validate(config: Config) -> Config:
    # Every DATA payload must hold one whole application record header plus at
    # least one byte of body, otherwise nothing at all can be transmitted and
    # the failure would only surface after a successful handshake.
    minimum = RECORD_HEADER_SIZE + 1
    if config.transport.max_payload < minimum:
        raise ValueError(
            f"max_payload must be at least {minimum} "
            f"(application record header {RECORD_HEADER_SIZE} + 1 data byte)"
        )
    if config.transport.max_payload + HEADER_SIZE > 65507:
        raise ValueError("max_payload plus the fixed header exceeds the maximum UDP payload")
    if config.transport.receive_buffer_bytes < config.transport.max_payload:
        raise ValueError("receive buffer must hold at least one payload")
    # A payload above the path MTU is fragmented by IP, and losing any single
    # fragment loses the whole datagram - so a large MSS silently multiplies
    # the effective loss rate. It is legal on a controlled link, so warn rather
    # than reject.
    if config.transport.max_payload > MAX_PAYLOAD:
        warnings.warn(
            f"max_payload {config.transport.max_payload} exceeds the recommended "
            f"{MAX_PAYLOAD} bytes; datagrams will be fragmented and any lost "
            "fragment discards the entire packet",
            RuntimeWarning,
            stacklevel=2,
        )
    if config.transport.window_packets < 1 or config.transport.window_packets > 32:
        raise ValueError("window_packets must be between 1 and 32")
    if not 1 <= config.transport.max_retransmissions <= 1000:
        raise ValueError("max_retransmissions must be between 1 and 1000")
    if config.transport.idle_timeout_ms <= 0:
        raise ValueError("idle_timeout_ms must be positive")
    if not 0 <= config.transport.consumer_delay_ms <= 60000:
        raise ValueError("consumer_delay_ms must be between 0 and 60000")
    if not (
        0 < config.timer.min_rto_ms
        <= config.timer.initial_rto_ms
        <= config.timer.max_rto_ms
    ):
        raise ValueError("RTO values must satisfy 0 < min <= initial <= max")
    if not 0 <= config.timer.ack_delay_ms <= MAX_ACK_DELAY_MS:
        raise ValueError(f"ack_delay_ms must be between 0 and {MAX_ACK_DELAY_MS}")
    if config.timer.ack_delay_ms >= config.timer.min_rto_ms:
        # A receiver that may hold an ACK as long as the sender's shortest
        # RTO would cause spurious retransmissions by design.
        raise ValueError("ack_delay_ms must be smaller than min_rto_ms")
    if config.timer.time_wait_ms < 0:
        raise ValueError("time_wait_ms cannot be negative")
    if config.timer.time_wait_ms > 60000:
        raise ValueError("time_wait_ms must not exceed 60000")
    if not 0 <= config.timer.linger_ms <= 60000:
        raise ValueError("linger_ms must be between 0 and 60000")
    if config.congestion.initial_cwnd_packets < 1:
        raise ValueError("initial_cwnd_packets must be positive")
    if config.congestion.initial_ssthresh_packets < 2:
        raise ValueError("initial_ssthresh_packets must be at least 2")
    valid_algorithms = {"none", "tahoe", "reno"}
    if config.congestion.algorithm not in valid_algorithms:
        raise ValueError("congestion algorithm must be none, tahoe or reno")
    if config.fault_injection.delay_ms < 0:
        raise ValueError("fault-injection delay_ms cannot be negative")
    if not 0 <= config.fault_injection.jitter_ms <= 60000:
        raise ValueError("fault-injection jitter_ms must be between 0 and 60000")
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
    # ``utf-8-sig`` accepts both plain UTF-8 and the BOM that Windows editors
    # frequently add, without requiring callers to rewrite their config files.
    data = json.loads(path.read_text(encoding="utf-8-sig"))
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
