"""Connection establishment and shutdown over the reliable UDP wire format."""

from __future__ import annotations

from dataclasses import dataclass
from enum import Enum
import secrets
import socket
import time

from .constants import FLAG_ACK, FLAG_DATA, FLAG_FIN, FLAG_RST, FLAG_SYN
from .constants import RECV_BUFFER_SIZE
from .fault_injector import FaultInjector
from .options import (
    NegotiatedOptions,
    OptionError,
    decode as decode_options,
    encode as encode_options,
    negotiate,
)
from .packet import Packet, PacketError, decode, encode
from .sequence import add


# SYN packets have no selective acknowledgments; bit 0 advertises support for
# fragmented metadata, compact FILE_END and confirmed pause/resume requests.
CAP_EXTENDED_RECORDS = 1


class ConnectionState(str, Enum):
    CLOSED = "CLOSED"
    LISTEN = "LISTEN"
    SYN_SENT = "SYN-SENT"
    SYN_RECEIVED = "SYN-RECEIVED"
    ESTABLISHED = "ESTABLISHED"
    FIN_WAIT_1 = "FIN-WAIT-1"
    FIN_WAIT_2 = "FIN-WAIT-2"
    CLOSE_WAIT = "CLOSE-WAIT"
    CLOSING = "CLOSING"
    LAST_ACK = "LAST-ACK"
    TIME_WAIT = "TIME-WAIT"
    RESET = "RESET"


class HandshakeError(TimeoutError):
    """Raised when a connection cannot be established in time."""


class ProtocolStateError(RuntimeError):
    """Raised when a packet is not valid for the current connection state."""


@dataclass(slots=True)
class Connection:
    sock: socket.socket
    peer: tuple[str, int] | None = None
    fault_injector: FaultInjector | None = None
    connection_id: int = 0
    state: ConnectionState = ConnectionState.CLOSED
    send_next: int = 0
    receive_next: int = 0
    options: NegotiatedOptions | None = None
    extended_records: bool = False
    pending_data: Packet | None = None

    def _send(self, packet: Packet) -> None:
        if self.peer is None:
            raise ProtocolStateError("peer address is not set")
        datagram = encode(packet)
        if self.fault_injector is None:
            self.sock.sendto(datagram, self.peer)
            return
        self.fault_injector.transmit(
            self.sock,
            datagram,
            self.peer,
            is_ack=bool(packet.flags & FLAG_ACK and not packet.flags & FLAG_SYN and not packet.flags & FLAG_DATA),
        )

    def _receive(self, deadline: float) -> Packet:
        while True:
            remaining = deadline - time.monotonic()
            if remaining <= 0:
                raise HandshakeError("connection handshake timed out")
            self.sock.settimeout(remaining)
            try:
                datagram, address = self.sock.recvfrom(RECV_BUFFER_SIZE)
            except socket.timeout:
                if self.fault_injector is not None and self.peer is not None:
                    self.fault_injector.flush(self.sock, self.peer)
                raise
            except ConnectionResetError:
                # On Windows an ICMP port-unreachable (the peer closed its
                # socket, or a firewall rejected the datagram) surfaces as
                # WSAECONNRESET on the *next* recvfrom of a UDP socket. It is
                # a single-packet event, not a broken socket: keep waiting so
                # the handshake can still complete on a later retry.
                continue
            if self.peer is not None and address != self.peer:
                continue
            try:
                packet = decode(datagram)
            except PacketError:
                continue
            if self.connection_id and packet.connection_id != self.connection_id:
                continue
            return packet

    def _abort(self, reason: str) -> None:
        """Best-effort RST and local closed state for unrecoverable errors."""

        try:
            if self.peer is not None and self.connection_id:
                self._send(
                    Packet(
                        flags=FLAG_RST,
                        connection_id=self.connection_id,
                        sequence_number=self.send_next,
                        ack_number=self.receive_next,
                        payload=reason.encode("utf-8")[:200],
                    )
                )
        except OSError:
            pass
        self.state = ConnectionState.RESET

    def connect(
        self,
        peer: tuple[str, int],
        options: NegotiatedOptions | None = None,
        retries: int = 5,
        timeout: float = 0.2,
    ) -> None:
        """Actively establish a connection with a listening peer."""

        if self.state is not ConnectionState.CLOSED:
            raise ProtocolStateError("active connection requires CLOSED state")
        self.peer = peer
        self.connection_id = secrets.randbits(32) or 1
        self.options = options or NegotiatedOptions()
        option_payload = encode_options(self.options)
        self.send_next = secrets.randbits(32)
        initial_sequence = self.send_next
        self.state = ConnectionState.SYN_SENT

        for _ in range(retries):
            self._send(
                Packet(
                    flags=FLAG_SYN,
                    connection_id=self.connection_id,
                    sequence_number=initial_sequence,
                    ack_number=0,
                    sack_bitmap=CAP_EXTENDED_RECORDS,
                    receive_window=self.options.receive_buffer_bytes,
                    payload=option_payload,
                )
            )
            try:
                packet = self._receive(time.monotonic() + timeout)
            except (HandshakeError, socket.timeout):
                continue
            if packet.flags != (FLAG_SYN | FLAG_ACK):
                continue
            if packet.ack_number != add(initial_sequence):
                continue
            try:
                peer_options = decode_options(packet.payload)
                self.options = negotiate(self.options, peer_options)
            except OptionError as error:
                self._abort(str(error))
                raise HandshakeError(f"handshake option negotiation failed: {error}") from error

            self.extended_records = bool(packet.sack_bitmap & CAP_EXTENDED_RECORDS)
            self.receive_next = add(packet.sequence_number)
            self.send_next = add(initial_sequence)
            self._send(
                Packet(
                    flags=FLAG_ACK,
                    connection_id=self.connection_id,
                    sequence_number=self.send_next,
                    ack_number=self.receive_next,
                    receive_window=self.options.receive_buffer_bytes,
                )
            )
            self.state = ConnectionState.ESTABLISHED
            self.sock.settimeout(None)
            return

        self.state = ConnectionState.RESET
        raise HandshakeError("active connection retries exhausted")

    def accept(
        self,
        options: NegotiatedOptions | None = None,
        retries: int = 5,
        timeout: float = 0.2,
    ) -> None:
        """Passively accept one incoming connection."""

        if self.state not in (ConnectionState.CLOSED, ConnectionState.LISTEN):
            raise ProtocolStateError("passive connection requires LISTEN state")
        self.state = ConnectionState.LISTEN
        self.options = options or NegotiatedOptions()
        self.sock.settimeout(None)

        while True:
            datagram, address = self.sock.recvfrom(RECV_BUFFER_SIZE)
            try:
                packet = decode(datagram)
            except PacketError:
                continue
            if packet.flags != FLAG_SYN:
                continue

            self.peer = address
            try:
                peer_options = decode_options(packet.payload)
                negotiated = negotiate(self.options, peer_options)
            except OptionError:
                try:
                    self._send(
                        Packet(
                            flags=FLAG_RST,
                            connection_id=packet.connection_id,
                            sequence_number=packet.sequence_number,
                            ack_number=add(packet.sequence_number),
                        )
                    )
                except (OSError, ProtocolStateError):
                    pass
                continue

            self.connection_id = packet.connection_id
            self.options = negotiated
            self.extended_records = bool(packet.sack_bitmap & CAP_EXTENDED_RECORDS)
            option_payload = encode_options(self.options)
            self.receive_next = add(packet.sequence_number)
            self.send_next = secrets.randbits(32)
            initial_sequence = self.send_next
            self.state = ConnectionState.SYN_RECEIVED

            attempts = 0
            while attempts < retries:
                attempts += 1
                self._send(
                    Packet(
                        flags=FLAG_SYN | FLAG_ACK,
                        connection_id=self.connection_id,
                        sequence_number=initial_sequence,
                        ack_number=self.receive_next,
                        receive_window=self.options.receive_buffer_bytes,
                        payload=option_payload,
                        sack_bitmap=CAP_EXTENDED_RECORDS if self.extended_records else 0,
                    )
                )
                try:
                    response = self._receive(time.monotonic() + timeout)
                except (HandshakeError, socket.timeout):
                    continue
                if response.flags == FLAG_SYN:
                    # The peer never saw our SYN-ACK and retransmitted its
                    # SYN. That is evidence it is still alive and still
                    # trying, so restart the budget instead of counting this
                    # toward the failure limit; otherwise a lossy handshake
                    # makes both ends give up while the other is still
                    # retrying.
                    attempts = 0
                    continue
                if response.flags & FLAG_DATA and response.ack_number == add(initial_sequence):
                    # Data can only arrive after the peer considers the
                    # connection established, so our final ACK was delivered
                    # or the peer moved on regardless. Treat it as an
                    # implicit confirmation rather than making both ends
                    # wait for a retransmission of a packet that is already
                    # irrelevant.
                    self.pending_data = response
                    self.send_next = add(initial_sequence)
                    self.state = ConnectionState.ESTABLISHED
                    self.sock.settimeout(None)
                    return
                if response.flags != FLAG_ACK:
                    continue
                if response.ack_number != add(initial_sequence):
                    continue

                self.send_next = add(initial_sequence)
                self.state = ConnectionState.ESTABLISHED
                self.sock.settimeout(None)
                return

            self.state = ConnectionState.RESET
            raise HandshakeError("passive connection retries exhausted")

    def close(
        self,
        timeout: float = 0.2,
        retries: int = 5,
        time_wait: float = 0.0,
        close_socket: bool = True,
    ) -> None:
        """Close the connection with a FIN exchange.

        Handles the three cases the state machine documents:

        * normal close: the peer acknowledges our FIN and we are done;
        * the peer's FIN arrives while we are in ``FIN-WAIT-1`` (simultaneous
          close): acknowledge it, move to ``CLOSING`` and keep waiting for the
          ACK of our own FIN instead of treating it as a lost packet;
        * the peer already closed and keeps retransmitting: answer every FIN
          with an ACK so it can finish too.

        ``time_wait`` holds the socket open briefly after the exchange so a
        retransmitted FIN still gets an answer. It defaults to zero because a
        multi-second delay on every run would distort the transfer timings;
        pass ``config.timer.time_wait_ms / 1000`` when the extra robustness is
        wanted.
        """

        if self.state is not ConnectionState.ESTABLISHED:
            if close_socket:
                self.sock.close()
            self.state = ConnectionState.CLOSED
            return

        fin_sequence = self.send_next
        self.state = ConnectionState.FIN_WAIT_1
        acknowledged = False
        for _ in range(retries):
            self._send(
                Packet(
                    flags=FLAG_FIN | FLAG_ACK,
                    connection_id=self.connection_id,
                    sequence_number=fin_sequence,
                    ack_number=self.receive_next,
                )
            )
            deadline = time.monotonic() + timeout
            while True:
                try:
                    packet = self._receive(deadline)
                except (HandshakeError, socket.timeout):
                    break
                if packet.flags & FLAG_RST:
                    self.state = ConnectionState.RESET
                    break
                if packet.flags & FLAG_FIN:
                    if packet.sequence_number == self.receive_next:
                        self.receive_next = add(self.receive_next)
                    self.state = ConnectionState.CLOSING
                    self._send(
                        Packet(
                            flags=FLAG_ACK,
                            connection_id=self.connection_id,
                            sequence_number=fin_sequence,
                            ack_number=self.receive_next,
                        )
                    )
                if packet.flags & FLAG_ACK and packet.ack_number == add(fin_sequence):
                    acknowledged = True
                    self.state = ConnectionState.TIME_WAIT
                    break
            if acknowledged or self.state is ConnectionState.RESET:
                break

        if acknowledged and time_wait > 0:
            deadline = time.monotonic() + time_wait
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    break
                try:
                    packet = self._receive(time.monotonic() + min(remaining, 0.2))
                except (HandshakeError, socket.timeout, ConnectionResetError):
                    continue
                if packet.flags & FLAG_FIN:
                    self._send(
                        Packet(
                            flags=FLAG_ACK,
                            connection_id=self.connection_id,
                            sequence_number=fin_sequence,
                            ack_number=add(packet.sequence_number),
                        )
                    )

        if self.fault_injector is not None and self.peer is not None:
            self.fault_injector.flush(self.sock, self.peer)
        if close_socket:
            self.sock.close()
        self.pending_data = None
        self.state = ConnectionState.CLOSED
