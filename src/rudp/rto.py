"""RFC 6298-style RTT smoothing and retransmission timeout management."""

from __future__ import annotations

import math


class RttEstimator:
    """Maintain SRTT, RTTVAR and a bounded, exponentially backed-off RTO."""

    def __init__(
        self,
        initial_rto: float = 1.0,
        min_rto: float = 0.2,
        max_rto: float = 3.0,
        alpha: float = 1.0 / 8.0,
        beta: float = 1.0 / 4.0,
    ) -> None:
        if not 0 < min_rto <= initial_rto <= max_rto:
            raise ValueError("RTO bounds must satisfy min <= initial <= max")
        if not 0 < alpha < 1 or not 0 < beta < 1:
            raise ValueError("alpha and beta must be between zero and one")
        self.min_rto = min_rto
        self.max_rto = max_rto
        self.alpha = alpha
        self.beta = beta
        self.srtt: float | None = None
        self.rttvar: float | None = None
        self.rto = initial_rto
        self.samples = 0

    def sample(self, rtt: float) -> float:
        """Apply one unambiguous RTT sample and return the updated RTO."""

        if not math.isfinite(rtt) or rtt < 0:
            raise ValueError("RTT sample must be a finite non-negative value")
        if self.srtt is None or self.rttvar is None:
            self.srtt = rtt
            self.rttvar = rtt / 2.0
        else:
            self.rttvar = (1.0 - self.beta) * self.rttvar + self.beta * abs(self.srtt - rtt)
            self.srtt = (1.0 - self.alpha) * self.srtt + self.alpha * rtt
        self.samples += 1
        self.rto = min(self.max_rto, max(self.min_rto, self.srtt + 4.0 * self.rttvar))
        return self.rto

    def backoff(self) -> float:
        """Double the RTO after a timeout, up to the configured maximum."""

        self.rto = min(self.max_rto, max(self.min_rto, self.rto * 2.0))
        return self.rto

    def snapshot(self) -> dict[str, float | int | None]:
        return {
            "srtt_ms": None if self.srtt is None else round(self.srtt * 1000, 3),
            "rttvar_ms": None if self.rttvar is None else round(self.rttvar * 1000, 3),
            "rto_ms": round(self.rto * 1000, 3),
            "samples": self.samples,
        }
