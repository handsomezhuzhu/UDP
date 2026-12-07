"""Transfer metrics shared by the sender, receiver and experiment scripts."""

from __future__ import annotations

from dataclasses import dataclass, field
import json
from pathlib import Path
import time

# One window sample every 10 ms gives a readable curve for the short,
# loopback-scale runs used in the lab, and caps a 40 s run at the limit below.
SAMPLE_INTERVAL_S = 0.01
MAX_SAMPLES = 4000


@dataclass(slots=True)
class WindowSample:
    """One observation of the windows during a transfer."""

    elapsed_ms: float
    cwnd: int
    rwnd: int
    flight: int


@dataclass(slots=True)
class TransferMetrics:
    role: str = "?"
    mode: str = "stop"
    cc: str = "none"
    started_at: float = field(default_factory=time.monotonic)
    finished_at: float | None = None
    bytes_total: int = 0
    bytes_delivered: int = 0
    bytes_sent: int = 0
    bytes_received: int = 0
    data_packets_sent: int = 0
    data_packets_received: int = 0
    ack_packets_sent: int = 0
    ack_packets_received: int = 0
    # Delayed ACK (receive direction): the delay in effect for this run and
    # how many standalone ACKs covered two DATA packets or waited for the
    # delay timer instead of being sent immediately.
    ack_delay_ms: int = 0
    delayed_acks: int = 0
    duplicate_data: int = 0
    out_of_order: int = 0
    checksum_errors: int = 0
    unknown_packets: int = 0
    retransmissions: int = 0
    fast_retransmits: int = 0
    timeouts: int = 0
    rwnd_min: int | None = None
    rwnd_max: int | None = None
    cwnd_min: int | None = None
    cwnd_max: int | None = None
    rtt_samples_ms: list[float] = field(default_factory=list)
    window_series: list[WindowSample] = field(default_factory=list)

    def observe_rwnd(self, value: int) -> None:
        self.rwnd_min = value if self.rwnd_min is None else min(self.rwnd_min, value)
        self.rwnd_max = value if self.rwnd_max is None else max(self.rwnd_max, value)

    def observe_cwnd(self, value: int) -> None:
        self.cwnd_min = value if self.cwnd_min is None else min(self.cwnd_min, value)
        self.cwnd_max = value if self.cwnd_max is None else max(self.cwnd_max, value)

    def observe_rtt(self, seconds: float) -> None:
        self.rtt_samples_ms.append(round(seconds * 1000.0, 3))

    def observe_window(self, cwnd: int, rwnd: int, flight: int) -> None:
        """Record a window sample, throttled so long runs stay small.

        The course report needs ``cwnd``/``rwnd`` curves, which min/max alone
        cannot provide. Samples are rate limited rather than event driven so
        a burst of ACKs cannot push the trace into the megabytes.
        """

        elapsed = time.monotonic() - self.started_at
        if self.window_series:
            last = self.window_series[-1].elapsed_ms
            if elapsed * 1000.0 - last < SAMPLE_INTERVAL_S * 1000.0:
                return
        if len(self.window_series) >= MAX_SAMPLES:
            return
        self.window_series.append(
            WindowSample(
                elapsed_ms=round(elapsed * 1000.0, 3),
                cwnd=max(0, cwnd),
                rwnd=max(0, rwnd),
                flight=max(0, flight),
            )
        )

    def write_trace(self, path: Path) -> None:
        """Write the window series as CSV for plotting scripts."""

        path.parent.mkdir(parents=True, exist_ok=True)
        lines = ["elapsed_ms,cwnd_bytes,rwnd_bytes,flight_bytes"]
        lines.extend(
            f"{sample.elapsed_ms:.3f},{sample.cwnd},{sample.rwnd},{sample.flight}"
            for sample in self.window_series
        )
        path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    @property
    def duration_s(self) -> float:
        end = self.finished_at if self.finished_at is not None else time.monotonic()
        return max(0.0, end - self.started_at)

    def finish(self) -> None:
        if self.finished_at is None:
            self.finished_at = time.monotonic()

    def summary(self) -> dict[str, object]:
        self.finish()
        duration = self.duration_s
        goodput = self.bytes_delivered / duration if duration > 0 else 0.0
        rtts = self.rtt_samples_ms
        return {
            "role": self.role,
            "mode": self.mode,
            "cc": self.cc,
            "duration_ms": round(duration * 1000.0, 3),
            "bytes_total": self.bytes_total,
            "bytes_delivered": self.bytes_delivered,
            "goodput_bytes_per_s": round(goodput, 3),
            "bytes_sent": self.bytes_sent,
            "bytes_received": self.bytes_received,
            "data_packets_sent": self.data_packets_sent,
            "data_packets_received": self.data_packets_received,
            "ack_packets_sent": self.ack_packets_sent,
            "ack_packets_received": self.ack_packets_received,
            "ack_delay_ms": self.ack_delay_ms,
            "delayed_acks": self.delayed_acks,
            "retransmissions": self.retransmissions,
            "fast_retransmits": self.fast_retransmits,
            "timeouts": self.timeouts,
            "duplicate_data": self.duplicate_data,
            "out_of_order": self.out_of_order,
            "checksum_errors": self.checksum_errors,
            "unknown_packets": self.unknown_packets,
            "rwnd_min": self.rwnd_min,
            "rwnd_max": self.rwnd_max,
            "cwnd_min": self.cwnd_min,
            "cwnd_max": self.cwnd_max,
            "rtt_avg_ms": round(sum(rtts) / len(rtts), 3) if rtts else None,
            "rtt_min_ms": min(rtts) if rtts else None,
            "rtt_max_ms": max(rtts) if rtts else None,
            "rtt_samples": len(rtts),
            "window_samples": len(self.window_series),
        }

    def write_json(self, path: Path) -> None:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(
            json.dumps(self.summary(), ensure_ascii=False, indent=2) + "\n",
            encoding="utf-8",
        )
