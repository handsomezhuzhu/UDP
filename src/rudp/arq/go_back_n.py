"""Go-Back-N sender state machine."""

from __future__ import annotations

from dataclasses import dataclass
import time

from ..constants import FLAG_ACK, FLAG_DATA, MAX_PAYLOAD
from ..packet import Packet
from ..sequence import add, before


@dataclass(slots=True)
class OutstandingSegment:
    packet: Packet
    first_sent_at: float
    last_sent_at: float
    retransmission_count: int = 0


class GoBackNSender:
    """Maintain a GBN sending window independently of a socket."""

    def __init__(
        self,
        connection_id: int,
        initial_sequence: int = 0,
        window_packets: int = 4,
        max_payload: int = MAX_PAYLOAD,
    ) -> None:
        if window_packets < 1:
            raise ValueError("window_packets must be positive")
        if max_payload < 1:
            raise ValueError("max_payload must be positive")
        self.connection_id = connection_id
        self.send_base = initial_sequence
        self.send_next = initial_sequence
        self.window_packets = window_packets
        self.max_payload = max_payload
        self.pending: list[bytes] = []
        self.outstanding: dict[int, OutstandingSegment] = {}
        self.duplicate_ack_count = 0
        self.retransmissions = 0

    @property
    def in_flight(self) -> int:
        return len(self.outstanding)

    def queue(self, data: bytes) -> None:
        """Queue application data, splitting it into DATA-sized chunks."""

        if not data:
            return
        self.pending.extend(
            data[offset : offset + self.max_payload]
            for offset in range(0, len(data), self.max_payload)
        )

    def poll_new_packets(self, now: float | None = None) -> list[Packet]:
        """Create packets while the sending window has available space."""

        now = time.monotonic() if now is None else now
        packets: list[Packet] = []
        while self.pending and self.in_flight < self.window_packets:
            payload = self.pending.pop(0)
            packet = Packet(
                flags=FLAG_DATA | FLAG_ACK,
                connection_id=self.connection_id,
                sequence_number=self.send_next,
                ack_number=0,
                payload=payload,
            )
            self.outstanding[self.send_next] = OutstandingSegment(packet, now, now)
            packets.append(packet)
            self.send_next = add(self.send_next)
        return packets

    def on_ack(self, ack_number: int, now: float | None = None) -> list[OutstandingSegment]:
        """Apply a cumulative ACK and return newly acknowledged segments."""

        if before(ack_number, self.send_base):
            return []
        if before(self.send_next, ack_number):
            raise ValueError("ACK acknowledges data that was not sent")
        if ack_number == self.send_base:
            self.duplicate_ack_count += 1
            return []

        now = time.monotonic() if now is None else now
        acknowledged: list[OutstandingSegment] = []
        sequence = self.send_base
        while before(sequence, ack_number):
            segment = self.outstanding.pop(sequence)
            acknowledged.append(segment)
            sequence = add(sequence)

        self.send_base = ack_number
        self.duplicate_ack_count = 0
        return acknowledged

    def timeout_packets(self, now: float | None = None, rto: float = 1.0) -> list[Packet]:
        """Return all unacknowledged packets when the base timer expires."""

        now = time.monotonic() if now is None else now
        if not self.outstanding:
            return []
        base_segment = self.outstanding[self.send_base]
        if now - base_segment.last_sent_at < rto:
            return []

        packets: list[Packet] = []
        sequence = self.send_base
        while sequence != self.send_next:
            segment = self.outstanding[sequence]
            segment.last_sent_at = now
            segment.retransmission_count += 1
            packets.append(segment.packet)
            sequence = add(sequence)
        self.retransmissions += len(packets)
        return packets
