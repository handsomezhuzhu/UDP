"""Stop-and-wait reliable DATA transfer over an established connection."""

from __future__ import annotations

from dataclasses import dataclass, field
import socket
import time

from ..connection import Connection, ProtocolStateError
from ..constants import FLAG_ACK, FLAG_DATA
from ..constants import RECV_BUFFER_SIZE
from ..packet import Packet, PacketError, decode, encode
from ..sequence import add


@dataclass(slots=True)
class StopAndWaitReceiver:
    """Receive DATA in order and acknowledge every valid packet."""

    connection: Connection
    delivered: list[bytes] = field(default_factory=list)

    def receive_once(self, timeout: float | None = None) -> bytes | None:
        """Receive one datagram and return newly delivered data, if any."""

        if self.connection.peer is None:
            raise ProtocolStateError("connection has no peer")
        previous_timeout = self.connection.sock.gettimeout()
        self.connection.sock.settimeout(timeout)
        try:
            datagram, address = self.connection.sock.recvfrom(RECV_BUFFER_SIZE)
        except socket.timeout:
            return None
        finally:
            self.connection.sock.settimeout(previous_timeout)

        if address != self.connection.peer:
            return None
        try:
            packet = decode(datagram)
        except PacketError:
            return None
        if packet.connection_id != self.connection.connection_id:
            return None
        if not packet.flags & FLAG_DATA:
            return None

        if packet.sequence_number == self.connection.receive_next:
            self.delivered.append(packet.payload)
            self.connection.receive_next = add(self.connection.receive_next)

        self.connection._send(
            Packet(
                flags=FLAG_ACK,
                connection_id=self.connection.connection_id,
                sequence_number=self.connection.send_next,
                ack_number=self.connection.receive_next,
            )
        )
        if packet.sequence_number == add(self.connection.receive_next, -1):
            return packet.payload
        return None


@dataclass(slots=True)
class StopAndWaitSender:
    """Send one DATA packet at a time and wait for its ACK."""

    connection: Connection
    rto: float = 0.2
    max_retries: int = 5
    retransmissions: int = 0

    def send(self, payload: bytes) -> None:
        """Reliably send one DATA payload."""

        if self.connection.peer is None:
            raise ProtocolStateError("connection has no peer")
        sequence_number = self.connection.send_next
        packet = Packet(
            flags=FLAG_DATA | FLAG_ACK,
            connection_id=self.connection.connection_id,
            sequence_number=sequence_number,
            ack_number=self.connection.receive_next,
            receive_window=0,
            payload=payload,
        )

        for attempt in range(self.max_retries):
            self.connection._send(packet)
            deadline = time.monotonic() + self.rto
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                self.connection.sock.settimeout(remaining)
                try:
                    datagram, address = self.connection.sock.recvfrom(RECV_BUFFER_SIZE)
                except socket.timeout:
                    break
                if address != self.connection.peer:
                    continue
                try:
                    response = decode(datagram)
                except PacketError:
                    continue
                if response.connection_id != self.connection.connection_id:
                    continue
                if response.flags & FLAG_ACK and response.ack_number == add(sequence_number):
                    self.connection.send_next = add(sequence_number)
                    self.connection.sock.settimeout(None)
                    return
            if attempt + 1 < self.max_retries:
                self.retransmissions += 1

        self.connection.sock.settimeout(None)
        raise TimeoutError("stop-and-wait DATA retries exhausted")
