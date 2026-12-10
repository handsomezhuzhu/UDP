"""Selective Repeat sender and receiver state machines."""

from __future__ import annotations

from dataclasses import dataclass
import time

from ..constants import FLAG_ACK, FLAG_DATA, MAX_PAYLOAD, SACK_BITS
from ..packet import Packet
from ..sequence import add, before, distance, in_window


@dataclass(slots=True)
class SelectiveSegment:
    packet: Packet
    first_sent_at: float
    last_sent_at: float
    acknowledged: bool = False
    retransmission_count: int = 0


class SelectiveRepeatSender:
    """Maintain independently acknowledged DATA segments."""

    def __init__(
        self,
        connection_id: int,
        initial_sequence: int = 0,
        window_packets: int = 4,
        max_payload: int = MAX_PAYLOAD,
    ) -> None:
        if window_packets < 1 or window_packets > SACK_BITS:
            raise ValueError("window_packets must be in the SACK range")
        self.connection_id = connection_id
        self.send_base = initial_sequence
        self.send_next = initial_sequence
        self.window_packets = window_packets
        self.max_payload = max_payload
        self.pending: list[bytes] = []
        self.outstanding: dict[int, SelectiveSegment] = {}
        self.retransmissions = 0
        self.last_acked_bytes = 0
        self.last_acked_segments: list[SelectiveSegment] = []
        self._in_flight_bytes = 0

    @property
    def in_flight_bytes(self) -> int:
        """Return bytes that are neither cumulatively nor selectively ACKed.

        Kept as a running counter: the send loop asks for this on every
        iteration, and recomputing a sum over the whole outstanding window
        there dominated the profile on a clean link (the window is up to 32
        segments and the loop runs thousands of times per transfer).
        """

        return self._in_flight_bytes

    @property
    def pending_bytes(self) -> int:
        """Return how many bytes are queued but not yet assigned a sequence."""

        return sum(len(payload) for payload in self.pending)

    def queue(self, data: bytes) -> None:
        if not data:
            return
        self.pending.extend(
            data[offset : offset + self.max_payload]
            for offset in range(0, len(data), self.max_payload)
        )

    def poll_new_packets(
        self,
        now: float | None = None,
        *,
        ack_number: int = 0,
        receive_window: int = 0,
        sack_bitmap: int = 0,
        max_bytes: int | None = None,
    ) -> list[Packet]:
        if max_bytes is not None and max_bytes < 0:
            raise ValueError("max_bytes cannot be negative")
        now = time.monotonic() if now is None else now
        packets: list[Packet] = []
        while self.pending and len(self.outstanding) < self.window_packets:
            payload = self.pending[0]
            if max_bytes is not None and self.in_flight_bytes + len(payload) > max_bytes:
                break
            self.pending.pop(0)
            packet = Packet(
                flags=FLAG_DATA | FLAG_ACK,
                connection_id=self.connection_id,
                sequence_number=self.send_next,
                ack_number=ack_number,
                sack_bitmap=sack_bitmap,
                receive_window=receive_window,
                payload=payload,
            )
            self.outstanding[self.send_next] = SelectiveSegment(packet, now, now)
            self._in_flight_bytes += len(payload)
            packets.append(packet)
            self.send_next = add(self.send_next)
        return packets

    def on_ack(self, ack_number: int, sack_bitmap: int = 0, now: float | None = None) -> list[int]:
        """Mark cumulative and selective acknowledgements and slide the base."""

        self.last_acked_bytes = 0
        self.last_acked_segments = []
        if before(ack_number, self.send_base):
            return []
        if before(self.send_next, ack_number):
            raise ValueError("ACK acknowledges data that was not sent")

        acknowledged: list[int] = []
        sequence = self.send_base
        while before(sequence, ack_number):
            segment = self.outstanding.get(sequence)
            if segment is not None and not segment.acknowledged:
                segment.acknowledged = True
                self._in_flight_bytes -= len(segment.packet.payload)
                self.last_acked_segments.append(segment)
                self.last_acked_bytes += len(segment.packet.payload)
                acknowledged.append(sequence)
            sequence = add(sequence)

        for bit in range(SACK_BITS):
            if sack_bitmap & (1 << bit):
                sequence = add(ack_number, bit + 1)
                segment = self.outstanding.get(sequence)
                if segment is not None and not segment.acknowledged:
                    segment.acknowledged = True
                    self._in_flight_bytes -= len(segment.packet.payload)
                    self.last_acked_segments.append(segment)
                    self.last_acked_bytes += len(segment.packet.payload)
                    acknowledged.append(sequence)

        while self.send_base in self.outstanding and self.outstanding[self.send_base].acknowledged:
            del self.outstanding[self.send_base]
            self.send_base = add(self.send_base)
        return acknowledged

    def fast_retransmit(self, now: float | None = None) -> list[Packet]:
        """Retransmit the earliest unacknowledged segment."""

        segment = self.outstanding.get(self.send_base)
        if segment is None or segment.acknowledged:
            return []
        now = time.monotonic() if now is None else now
        segment.last_sent_at = now
        segment.retransmission_count += 1
        self.retransmissions += 1
        return [segment.packet]

    def timeout_packets(self, now: float | None = None, rto: float = 1.0) -> list[Packet]:
        now = time.monotonic() if now is None else now
        packets: list[Packet] = []
        for sequence, segment in list(self.outstanding.items()):
            if segment.acknowledged or now - segment.last_sent_at < rto:
                continue
            segment.last_sent_at = now
            segment.retransmission_count += 1
            packets.append(segment.packet)
            self.retransmissions += 1
        return packets

    def next_deadline(self, rto: float) -> float | None:
        """Return the earliest retransmission deadline among unacknowledged data."""

        deadlines = [
            segment.last_sent_at + rto
            for segment in self.outstanding.values()
            if not segment.acknowledged
        ]
        return min(deadlines) if deadlines else None


class SelectiveRepeatReceiver:
    """Cache in-window out-of-order DATA and deliver it in order."""

    def __init__(self, initial_sequence: int = 0, window_packets: int = 4) -> None:
        if window_packets < 1 or window_packets > SACK_BITS:
            raise ValueError("window_packets must be in the SACK range")
        self.receive_next = initial_sequence
        self.window_packets = window_packets
        self.buffer: dict[int, bytes] = {}
        self.buffered_bytes = 0
        self.duplicates = 0

    def receive(self, packet: Packet) -> list[bytes]:
        if not packet.flags & FLAG_DATA:
            return []
        if before(packet.sequence_number, self.receive_next):
            self.duplicates += 1
            return []
        if not in_window(packet.sequence_number, self.receive_next, self.window_packets):
            return []
        if packet.sequence_number in self.buffer:
            self.duplicates += 1
            return []
        self.buffer[packet.sequence_number] = packet.payload
        self.buffered_bytes += len(packet.payload)

        delivered: list[bytes] = []
        while self.receive_next in self.buffer:
            payload = self.buffer.pop(self.receive_next)
            self.buffered_bytes -= len(payload)
            delivered.append(payload)
            self.receive_next = add(self.receive_next)
        return delivered

    def sack_bitmap(self) -> int:
        """Build the SACK bitmap from the buffered sequences.

        Iterating the buffer instead of all 32 bit positions costs O(buffered)
        rather than O(32) per ACK. On a clean link the buffer is empty, so the
        common case became a single length check; with a loss it is bounded by
        the receive window, which is at most 32 anyway.
        """

        bitmap = 0
        for sequence in self.buffer:
            distance_from_next = distance(self.receive_next, sequence)
            if 1 <= distance_from_next <= SACK_BITS:
                bitmap |= 1 << (distance_from_next - 1)
        return bitmap
