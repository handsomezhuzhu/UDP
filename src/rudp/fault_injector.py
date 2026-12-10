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
        self.reordered_packets = 0
        self.held_packets = 0
        self.delayed_packets = 0
        self._held: bytes | None = None

    def _emit(self, sock: socket.socket, datagram: bytes, peer: tuple[str, int]) -> int:
        delay = self.config.delay_ms
        if self.config.jitter_ms > 0:
            delay += self.random.uniform(0.0, self.config.jitter_ms)
        if delay > 0:
            time.sleep(delay / 1000)
            self.delayed_packets += 1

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

    def transmit(
        self,
        sock: socket.socket,
        datagram: bytes,
        peer: tuple[str, int],
        *,
        is_ack: bool,
    ) -> int:
        """Apply configured faults and return the number of sends performed.

        Reordering is implemented by holding one datagram back and releasing
        it immediately after the next datagram.  This keeps the injector
        synchronous (no timer thread) while still producing a real reversed
        order on the wire.  A held packet is released by the next transmit or
        by :meth:`flush`.
        """

        if not self.config.enabled:
            sock.sendto(datagram, peer)
            return 1

        drop_rate = self.config.ack_drop_rate if is_ack else self.config.drop_rate
        if self.random.random() < drop_rate:
            self.dropped_packets += 1
            return 0

        sends = 0
        if self._held is not None:
            # Send the newer packet first, then the held packet: the receiver
            # observes them in reverse order.
            sends += self._emit(sock, datagram, peer)
            sends += self._emit(sock, self._held, peer)
            self._held = None
            self.reordered_packets += 1
            return sends

        if self.random.random() < self.config.reorder_rate:
            self._held = datagram
            self.held_packets += 1
            return 0

        return self._emit(sock, datagram, peer)

    def flush(self, sock: socket.socket, peer: tuple[str, int]) -> int:
        """Release a packet currently held for reordering, if any."""

        if self._held is None:
            return 0
        datagram = self._held
        self._held = None
        return self._emit(sock, datagram, peer)

    @property
    def has_held_datagram(self) -> bool:
        """Return whether a datagram is currently waiting to be released."""

        return self._held is not None
