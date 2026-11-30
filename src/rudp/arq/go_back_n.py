"""Go-Back-N sender state machine.

The classes in this module are deliberately socket-free. They are driven by
the transport loop in :mod:`rudp.file_transfer`, which makes the state machine
easy to unit test and keeps all protocol state mutations in one thread.
"""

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
        self.last_acked_bytes = 0

    @property
    def in_flight(self) -> int:
        return len(self.outstanding)

    @property
    def in_flight_bytes(self) -> int:
        """Return application bytes that are still waiting for an ACK."""

        return sum(len(segment.packet.payload) for segment in self.outstanding.values())

    @property
    def pending_bytes(self) -> int:
        """Return how many bytes are queued but not yet assigned a sequence."""

        return sum(len(payload) for payload in self.pending)

    def queue(self, data: bytes) -> None:
        """Queue application data, splitting it into DATA-sized chunks."""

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
        """Create packets while the sending window has available space.

        ``max_bytes`` is the byte budget currently granted by the receiver
        window and the congestion controller. It is optional so the pure
        state-machine tests can keep using the packet-count window.
        """

        if max_bytes is not None and max_bytes < 0:
            raise ValueError("max_bytes cannot be negative")
        now = time.monotonic() if now is None else now
        packets: list[Packet] = []
        while self.pending and self.in_flight < self.window_packets:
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
            self.outstanding[self.send_next] = OutstandingSegment(packet, now, now)
            packets.append(packet)
            self.send_next = add(self.send_next)
        return packets

    def on_ack(self, ack_number: int, now: float | None = None) -> list[OutstandingSegment]:
        """Apply a cumulative ACK and return newly acknowledged segments."""

        self.last_acked_bytes = 0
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
            self.last_acked_bytes += len(segment.packet.payload)
            sequence = add(sequence)

        self.send_base = ack_number
        self.duplicate_ack_count = 0
        return acknowledged

    def fast_retransmit(self, now: float | None = None) -> list[Packet]:
        """Retransmit the whole window after three duplicate ACKs.

        A GBN receiver discards every out-of-order segment, so the duplicate
        ACKs prove that the base packet is missing *and* that the packets after
        it were thrown away. Retransmitting only the base would let the
        receiver advance by exactly one segment and then stall again, waiting
        for data it has already discarded - which is why GBN kept falling back
        to a timeout on every loss. Retransmitting from the base is the same
        action the timeout path takes, just triggered earlier.
        """

        if not self.outstanding:
            return []
        now = time.monotonic() if now is None else now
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

    def next_deadline(self, rto: float) -> float | None:
        """Return the base timer deadline, or ``None`` when idle."""

        segment = self.outstanding.get(self.send_base)
        if segment is None:
            return None
        return segment.last_sent_at + rto


class GoBackNReceiver:
    """Deliver only in-order DATA; out-of-order packets are discarded."""

    def __init__(self, initial_sequence: int = 0) -> None:
        self.receive_next = initial_sequence
        self.duplicates = 0
        self.out_of_order = 0

    def receive(self, packet: Packet) -> bytes | None:
        if not packet.flags & FLAG_DATA:
            return None
        if packet.sequence_number == self.receive_next:
            self.receive_next = add(self.receive_next)
            return packet.payload
        if before(packet.sequence_number, self.receive_next):
            self.duplicates += 1
        else:
            self.out_of_order += 1
        return None
