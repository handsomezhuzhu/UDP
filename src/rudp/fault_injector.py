"""Deterministic packet faults applied immediately before UDP sendto."""

from __future__ import annotations

import random
import socket
import time

from .config import FaultInjectionConfig


class FaultInjector:
    def __init__(self, config: FaultInjectionConfig) -> None:
        self.config = config
        self.random = random.Random(config.seed)
        self.dropped_packets = 0
        self.corrupted_packets = 0
        self.duplicated_packets = 0

    def transmit(
        self,
        sock: socket.socket,
        datagram: bytes,
        peer: tuple[str, int],
        *,
        is_ack: bool,
    ) -> int:
        """Apply configured faults and return the number of sends performed."""

        if not self.config.enabled:
            sock.sendto(datagram, peer)
            return 1

        drop_rate = self.config.ack_drop_rate if is_ack else self.config.drop_rate
        if self.random.random() < drop_rate:
            self.dropped_packets += 1
            return 0

        if self.config.delay_ms > 0:
            time.sleep(self.config.delay_ms / 1000)

        outgoing = datagram
        if self.random.random() < self.config.corrupt_rate and outgoing:
            corrupted = bytearray(outgoing)
            corrupted[-1] ^= 0x01
            outgoing = bytes(corrupted)
            self.corrupted_packets += 1

        sends = 1
        sock.sendto(outgoing, peer)
        if self.random.random() < self.config.duplicate_rate:
            sock.sendto(outgoing, peer)
            self.duplicated_packets += 1
            sends += 1
        return sends
