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

    def queue(self, data: bytes) -> None:
        if not data:
            return
        self.pending.extend(
            data[offset : offset + self.max_payload]
            for offset in range(0, len(data), self.max_payload)
        )

    def poll_new_packets(self, now: float | None = None) -> list[Packet]:
        now = time.monotonic() if now is None else now
        packets: list[Packet] = []
        while self.pending and len(self.outstanding) < self.window_packets:
            payload = self.pending.pop(0)
            packet = Packet(
                flags=FLAG_DATA | FLAG_ACK,
                connection_id=self.connection_id,
                sequence_number=self.send_next,
                ack_number=0,
                payload=payload,
            )
            self.outstanding[self.send_next] = SelectiveSegment(packet, now, now)
            packets.append(packet)
            self.send_next = add(self.send_next)
        return packets

    def on_ack(self, ack_number: int, sack_bitmap: int = 0, now: float | None = None) -> list[int]:
        """Mark cumulative and selective acknowledgements and slide the base."""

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
                acknowledged.append(sequence)
            sequence = add(sequence)

        for bit in range(SACK_BITS):
            if sack_bitmap & (1 << bit):
                sequence = add(ack_number, bit + 1)
                segment = self.outstanding.get(sequence)
                if segment is not None and not segment.acknowledged:
                    segment.acknowledged = True
                    acknowledged.append(sequence)

        while self.send_base in self.outstanding and self.outstanding[self.send_base].acknowledged:
            del self.outstanding[self.send_base]
            self.send_base = add(self.send_base)
        return acknowledged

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


class SelectiveRepeatReceiver:
    """Cache in-window out-of-order DATA and deliver it in order."""

    def __init__(self, initial_sequence: int = 0, window_packets: int = 4) -> None:
        if window_packets < 1 or window_packets > SACK_BITS:
            raise ValueError("window_packets must be in the SACK range")
        self.receive_next = initial_sequence
        self.window_packets = window_packets
        self.buffer: dict[int, bytes] = {}

    def receive(self, packet: Packet) -> list[bytes]:
        if before(packet.sequence_number, self.receive_next):
            return []
        if not in_window(packet.sequence_number, self.receive_next, self.window_packets):
            return []
        self.buffer.setdefault(packet.sequence_number, packet.payload)

        delivered: list[bytes] = []
        while self.receive_next in self.buffer:
            delivered.append(self.buffer.pop(self.receive_next))
            self.receive_next = add(self.receive_next)
        return delivered

    def sack_bitmap(self) -> int:
        bitmap = 0
        for bit in range(SACK_BITS):
            sequence = add(self.receive_next, bit + 1)
            if sequence in self.buffer:
                bitmap |= 1 << bit
        return bitmap
