"""Course-level Tahoe and Reno congestion-control state."""

from __future__ import annotations

from enum import Enum


class CongestionAlgorithm(str, Enum):
    NONE = "none"
    TAHOE = "tahoe"
    RENO = "reno"


class CongestionState(str, Enum):
    SLOW_START = "slow-start"
    CONGESTION_AVOIDANCE = "congestion-avoidance"
    FAST_RECOVERY = "fast-recovery"


class CongestionController:
    """Maintain cwnd and ssthresh in bytes using AIMD-style rules."""

    def __init__(
        self,
        mss: int,
        algorithm: CongestionAlgorithm = CongestionAlgorithm.RENO,
        initial_cwnd_packets: int = 2,
        initial_ssthresh_packets: int = 16,
    ) -> None:
        if mss < 1:
            raise ValueError("MSS must be positive")
        self.mss = mss
        self.algorithm = algorithm
        self.cwnd = max(1, initial_cwnd_packets) * mss
        self.ssthresh = max(2, initial_ssthresh_packets) * mss
        self.state = CongestionState.SLOW_START
        self.duplicate_ack_count = 0

    def on_new_ack(self, acked_bytes: int) -> None:
        if acked_bytes <= 0 or self.algorithm is CongestionAlgorithm.NONE:
            return
        if self.state is CongestionState.FAST_RECOVERY:
            self.cwnd = self.ssthresh
            self.state = CongestionState.CONGESTION_AVOIDANCE
            self.duplicate_ack_count = 0
            return
        if self.state is CongestionState.SLOW_START:
            self.cwnd += acked_bytes
            if self.cwnd >= self.ssthresh:
                self.state = CongestionState.CONGESTION_AVOIDANCE
            return
        self.cwnd += max(1, self.mss * acked_bytes // max(self.cwnd, 1))

    def on_duplicate_ack(self) -> bool:
        """Record a duplicate ACK and report whether fast retransmit fires."""

        self.duplicate_ack_count += 1
        return self.duplicate_ack_count == 3

    def on_fast_retransmit(self) -> None:
        if self.algorithm is CongestionAlgorithm.NONE:
            return
        self.ssthresh = max(self.cwnd // 2, 2 * self.mss)
        if self.algorithm is CongestionAlgorithm.TAHOE:
            self.cwnd = self.mss
            self.state = CongestionState.SLOW_START
        else:
            self.cwnd = self.ssthresh + 3 * self.mss
            self.state = CongestionState.FAST_RECOVERY

    def on_timeout(self) -> None:
        if self.algorithm is CongestionAlgorithm.NONE:
            return
        self.ssthresh = max(self.cwnd // 2, 2 * self.mss)
        self.cwnd = self.mss
        self.state = CongestionState.SLOW_START
        self.duplicate_ack_count = 0

    def send_budget(self, peer_rwnd: int, bytes_in_flight: int) -> int:
        """Return the number of new bytes currently allowed to be sent."""

        if peer_rwnd < 0 or bytes_in_flight < 0:
            raise ValueError("window values cannot be negative")
        return max(0, min(peer_rwnd, self.cwnd) - bytes_in_flight)
