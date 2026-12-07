"""Socket-integrated reliable file transfer for stop-and-wait, GBN and SR.

The transfer engine in this module is a small event loop that owns both
directions of an established connection:

* outgoing application records are queued from a file on disk,
* incoming DATA is acknowledged, reassembled and verified,
* ACKs are piggybacked on outgoing DATA when possible,
* timers, zero-window probes and RST handling are all driven from one place.

Keeping both directions in one loop is what makes simultaneous bidirectional
transfer possible: a DATA packet from the peer is processed while our own
sender keeps its window full, instead of being discarded by a send-only loop.
"""

from __future__ import annotations

from collections import deque
import hashlib
import os
from pathlib import Path
import secrets
import socket
import time
from typing import Iterator

from .application.records import (
    ApplicationRecord,
    RECORD_HEADER_SIZE,
    RecordError,
    RecordKind,
    decode as decode_record,
    encode as encode_record,
    make_file_meta,
    parse_file_meta,
)
from .arq.go_back_n import GoBackNReceiver, GoBackNSender
from .arq.selective_repeat import SelectiveRepeatReceiver, SelectiveRepeatSender
from .congestion_control import CongestionAlgorithm, CongestionController
from .config import Config, with_ack_delay
from .connection import Connection
from .constants import FLAG_ACK, FLAG_DATA, FLAG_FIN, FLAG_PROBE, FLAG_RST
from .metrics import TransferMetrics
from .packet import Packet, PacketError, decode
from .rto import RttEstimator
from .sequence import add, before

SUPPORTED_MODES = ("stop", "gbn", "sr")


class TransferError(RuntimeError):
    """Raised when a file transfer cannot be completed safely."""


class FileAssembler:
    """Incrementally write one file transfer to a temporary file."""

    def __init__(self, output: Path, transfer_id: int, total_size: int, digest: bytes) -> None:
        if total_size < 0:
            raise TransferError("negative file size")
        if len(digest) != 32:
            raise TransferError("invalid SHA-256 digest length")
        self.transfer_id = transfer_id
        self.total_size = total_size
        self.expected_digest = digest
        self.output = _resolve_output_path(output)
        self.output.parent.mkdir(parents=True, exist_ok=True)
        self.temporary = self.output.with_name(
            f".{self.output.name}.{transfer_id:08x}.part"
        )
        self.stream = self.temporary.open("wb")
        self.hasher = hashlib.sha256()
        self.received_bytes = 0
        self.finished = False

    def write_chunk(self, offset: int, body: bytes) -> None:
        if offset != self.received_bytes:
            raise TransferError(
                f"file chunk offset mismatch: expected {self.received_bytes}, got {offset}"
            )
        if self.received_bytes + len(body) > self.total_size:
            raise TransferError("file chunk exceeds the declared file size")
        self.stream.write(body)
        self.hasher.update(body)
        self.received_bytes += len(body)

    def finish(self, announced_size: int, announced_digest: bytes) -> None:
        if announced_size != self.total_size:
            raise TransferError("FILE_END size does not match FILE_META")
        if announced_digest != self.expected_digest:
            raise TransferError("FILE_END digest does not match FILE_META")
        if self.received_bytes != self.total_size:
            raise TransferError("received file is shorter than the declared size")
        digest = self.hasher.digest()
        if digest != self.expected_digest:
            raise TransferError("received file SHA-256 mismatch")
        self.stream.close()
        os.replace(self.temporary, self.output)
        self.finished = True

    def abort(self) -> None:
        try:
            self.stream.close()
        finally:
            try:
                self.temporary.unlink()
            except FileNotFoundError:
                pass


class OutboundStream:
    """Turn a file on disk into a stream of application records."""

    def __init__(self, path: Path, chunk_size: int) -> None:
        self.path = path
        self.total_size = path.stat().st_size
        self.digest = _sha256_file(path)
        self.transfer_id = secrets.randbits(32) or 1
        self._records = _record_stream(
            path, self.transfer_id, self.total_size, self.digest, chunk_size
        )
        self.finished = False

    def next_record(self) -> bytes | None:
        if self.finished:
            return None
        try:
            return next(self._records)
        except StopIteration:
            self.finished = True
            return None


class InboundStream:
    """Reassemble one incoming file transfer with SHA-256 verification."""

    def __init__(self, output: Path) -> None:
        self.output = output
        self.assembler: FileAssembler | None = None
        self.transfer_id: int | None = None
        self.expected_size: int | None = None
        self.done = False

    def feed(self, payload: bytes) -> None:
        if self.done:
            # Retransmissions arriving after FILE_END are duplicates.
            return
        try:
            record = decode_record(payload)
        except RecordError as error:
            raise TransferError(f"malformed application record: {error}") from error

        if self.assembler is None:
            if record.kind is not RecordKind.FILE_META:
                raise TransferError("first application record must be FILE_META")
            name, digest = parse_file_meta(record)
            if not name or Path(name).name != name or name in (".", ".."):
                raise TransferError("unsafe file name in FILE_META")
            self.transfer_id = record.transfer_id
            self.expected_size = record.total_size
            self.assembler = FileAssembler(
                self.output, record.transfer_id, record.total_size, digest
            )
            return

        if record.transfer_id != self.transfer_id:
            raise TransferError("received more than one transfer on one connection")
        if record.kind is RecordKind.FILE_CHUNK:
            self.assembler.write_chunk(record.offset, record.body)
        elif record.kind is RecordKind.FILE_END:
            self.assembler.finish(record.total_size, record.body)
            self.done = True
        elif record.kind is RecordKind.FILE_META:
            raise TransferError("duplicate FILE_META after file data")
        # CONTROL and STATUS records are accepted and ignored by this version.

    def abort(self) -> None:
        if self.assembler is not None and not self.assembler.finished:
            self.assembler.abort()


class TransferSession:
    """Drive one connection until the configured directions are complete."""

    def __init__(
        self,
        connection: Connection,
        config: Config,
        mode: str = "stop",
        cc: str | None = None,
        send_metrics: TransferMetrics | None = None,
        receive_metrics: TransferMetrics | None = None,
        consumer_delay_ms: int | None = None,
        ack_delay_ms: int | None = None,
    ) -> None:
        if mode not in SUPPORTED_MODES:
            raise ValueError("mode must be stop, gbn or sr")
        if consumer_delay_ms is None:
            consumer_delay_ms = config.transport.consumer_delay_ms
        if not 0 <= consumer_delay_ms <= 60000:
            raise ValueError("consumer_delay_ms must be between 0 and 60000")
        config = with_ack_delay(config, ack_delay_ms)
        self.connection = connection
        self.config = config
        self.mode = mode
        self.cc_name = cc or config.congestion.algorithm
        self.payload_limit = _max_payload(connection, config)
        self.chunk_size = self.payload_limit - RECORD_HEADER_SIZE
        self.sender = self._make_sender()
        self.receiver = self._make_receiver()
        algorithm = CongestionAlgorithm(self.cc_name)
        self.controller: CongestionController | None = (
            None
            if algorithm is CongestionAlgorithm.NONE
            else CongestionController(
                mss=self.payload_limit,
                algorithm=algorithm,
                initial_cwnd_packets=config.congestion.initial_cwnd_packets,
                initial_ssthresh_packets=config.congestion.initial_ssthresh_packets,
            )
        )
        self.rtt = RttEstimator(
            initial_rto=config.timer.initial_rto_ms / 1000.0,
            min_rto=config.timer.min_rto_ms / 1000.0,
            max_rto=config.timer.max_rto_ms / 1000.0,
        )
        self.capacity = config.transport.receive_buffer_bytes
        self.peer_rwnd = (
            connection.options.receive_buffer_bytes
            if connection.options is not None
            else config.transport.receive_buffer_bytes
        )
        self.outbound: OutboundStream | None = None
        self.inbound: InboundStream | None = None
        self.send_metrics = send_metrics
        self.receive_metrics = receive_metrics
        # ACK timing. ``ack_urgent`` must be answered in this loop iteration
        # (out-of-order, duplicate or gap-filling DATA, FIN, PROBE, window
        # update). In-order DATA only bumps ``ack_deferred`` when delayed ACK
        # is enabled: the ACK goes out on the second such packet, when the
        # oldest one has waited ``effective_ack_delay``, or piggybacked on
        # our own DATA, whichever comes first. Stop-and-wait never delays:
        # with one packet in flight there is nothing to coalesce.
        self.effective_ack_delay = (
            0.0 if mode == "stop" else config.timer.ack_delay_ms / 1000.0
        )
        self.ack_urgent = False
        self.ack_deferred = 0
        self.ack_deadline: float | None = None
        self.peer_fin = False
        self.last_progress = time.monotonic()
        self.last_probe = 0.0
        self.duplicate_acks = 0
        self.last_ack_signature: tuple[int, int] | None = None
        self.fast_retransmitted_for: tuple[int, int] | None = None
        # A slow consumer is simulated by holding delivered records for a
        # while before handing them to the file assembler. The held bytes
        # count against the receive window, which is what makes the zero
        # window path and the window-update ACK observable in the lab.
        self.consumer_delay = consumer_delay_ms / 1000.0
        # Simulated slow consumer: (delivered_at, size) of records the
        # application has not "read" yet. The bytes count against rwnd until
        # their consumer deadline; the session finishes only once it is empty.
        self.backlog: deque[tuple[float, int]] = deque()
        self.backlog_bytes = 0
        self.last_advertised_window: int | None = None
        self.window_update_threshold = max(1, 2 * self.payload_limit)

    # -- configuration ---------------------------------------------------

    def _make_sender(self) -> GoBackNSender | SelectiveRepeatSender:
        if self.mode == "sr":
            return SelectiveRepeatSender(
                self.connection.connection_id,
                initial_sequence=self.connection.send_next,
                window_packets=min(self.config.transport.window_packets, 32),
                max_payload=self.payload_limit,
            )
        # Stop-and-wait is Go-Back-N with a window of one: the sender can only
        # have one DATA in flight and a timeout retransmits only that packet.
        window = 1 if self.mode == "stop" else self.config.transport.window_packets
        return GoBackNSender(
            self.connection.connection_id,
            initial_sequence=self.connection.send_next,
            window_packets=window,
            max_payload=self.payload_limit,
        )

    def _make_receiver(self) -> GoBackNReceiver | SelectiveRepeatReceiver:
        if self.mode == "sr":
            return SelectiveRepeatReceiver(
                initial_sequence=self.connection.receive_next,
                window_packets=min(self.config.transport.window_packets, 32),
            )
        return GoBackNReceiver(initial_sequence=self.connection.receive_next)

    def send_file(self, path: Path) -> TransferMetrics:
        """Configure an outgoing file transfer."""

        if self.outbound is not None:
            raise TransferError("outbound transfer is already configured")
        if not path.is_file():
            raise FileNotFoundError(path)
        self.outbound = OutboundStream(path, self.chunk_size)
        if self.send_metrics is None:
            self.send_metrics = TransferMetrics(
                role="?", mode=self.mode, cc=self.cc_name
            )
        self.send_metrics.mode = self.mode
        self.send_metrics.cc = self.cc_name
        self.send_metrics.bytes_total = self.outbound.total_size
        self.send_metrics.started_at = time.monotonic()
        return self.send_metrics

    def receive_file(self, output: Path) -> TransferMetrics:
        """Configure an incoming file transfer."""

        if self.inbound is not None:
            raise TransferError("inbound transfer is already configured")
        self.inbound = InboundStream(output)
        if self.receive_metrics is None:
            self.receive_metrics = TransferMetrics(
                role="?", mode=self.mode, cc=self.cc_name
            )
        self.receive_metrics.mode = self.mode
        self.receive_metrics.cc = self.cc_name
        self.receive_metrics.ack_delay_ms = round(self.effective_ack_delay * 1000)
        self.receive_metrics.started_at = time.monotonic()
        return self.receive_metrics

    # -- public loop -----------------------------------------------------

    def run(self, timeout: float | None = None) -> None:
        started = time.monotonic()
        self.last_progress = started
        idle_timeout = self.config.transport.idle_timeout_ms / 1000.0
        try:
            while True:
                now = time.monotonic()
                self._drain_backlog(now)
                if self._flush_new_data(now):
                    # Our DATA carried ack_number, so any pending ACK rode on it.
                    self._clear_ack_state()
                elif self._ack_due(now):
                    self._send_pending_ack(now)
                if self._finished():
                    if self.inbound is not None and not self.peer_fin:
                        self._linger()
                    self._finalize()
                    return
                if self.peer_fin and not self._receive_done():
                    raise TransferError("peer closed before sending the whole file")
                if timeout is not None and now - started > timeout:
                    raise TransferError("transfer timed out")
                if now - self.last_progress > idle_timeout:
                    raise TransferError("transfer idle timeout")

                packet = self._receive(self._next_wait(now))
                if packet is None:
                    self._flush_held_datagram()
                # Handle everything already queued on the socket before the
                # retransmission timers run. After a long send batch several
                # ACKs may be waiting; checking timers after only the first
                # one would retransmit packets that are already acknowledged.
                # ACKs that become due are sent per packet, so draining does
                # not coalesce ACKs beyond what ack_delay_ms allows. The
                # backlog is consumed first, exactly as at the top of the
                # loop, so each ACK advertises the window after consumption.
                # Draining stops once this session is finished: anything
                # still queued (e.g. the peer's next transfer on the same
                # connection) belongs to the next session.
                while packet is not None:
                    if self._on_packet(packet, time.monotonic()):
                        self.last_progress = time.monotonic()
                    self._drain_backlog(time.monotonic())
                    if self._ack_due(time.monotonic()):
                        self._send_pending_ack(time.monotonic())
                    if self._finished():
                        break
                    packet = self._receive(0.0)
                self._on_timers(time.monotonic())
        finally:
            self._flush_held_datagram()
            self.connection.sock.settimeout(None)

    def _flush_held_datagram(self) -> None:
        """Release a datagram the fault injector held back for reordering."""

        injector = self.connection.fault_injector
        if injector is None or self.connection.peer is None:
            return
        try:
            injector.flush(self.connection.sock, self.connection.peer)
        except OSError:
            pass

    # -- state queries ---------------------------------------------------

    def _linger(self) -> None:
        """Re-acknowledge retransmissions after the file has been delivered.

        The final ACK can be lost like any other packet.  Without a short
        lingering phase the receiver would stop answering right after
        ``FILE_END`` and the sender would exhaust its retransmissions even
        though the file was delivered correctly.  The phase ends as soon as
        the peer's FIN arrives, so normal transfers only pay one round trip.
        """

        deadline = time.monotonic() + max(0.0, self.config.timer.linger_ms / 1000.0)
        while not self.peer_fin and time.monotonic() < deadline:
            packet = self._receive(0.05)
            if packet is None:
                continue
            if packet.flags & FLAG_RST:
                return
            # Every packet here is a retransmission or the peer's FIN, so
            # it is acknowledged immediately regardless of ack_delay_ms.
            if packet.flags & FLAG_FIN:
                if packet.sequence_number == self.connection.receive_next:
                    self.connection.receive_next = add(self.connection.receive_next)
                self.peer_fin = True
                self._drain_backlog(time.monotonic(), force=True)
                self._send_ack()
                self._clear_ack_state()
            elif packet.flags & FLAG_DATA:
                self._send_ack()
                self._clear_ack_state()

    def _receive_done(self) -> bool:
        return self.inbound is None or (self.inbound.done and not self.backlog)

    def _send_done(self) -> bool:
        if self.outbound is None:
            return True
        return (
            self.outbound.finished
            and not self.sender.pending
            and not self.sender.outstanding
        )

    def _finished(self) -> bool:
        return self._send_done() and self._receive_done()

    def _buffered_bytes(self) -> int:
        buffered = self.backlog_bytes
        if isinstance(self.receiver, SelectiveRepeatReceiver):
            buffered += self.receiver.buffered_bytes
        return buffered

    def _advertised_window(self) -> int:
        return max(0, self.capacity - self._buffered_bytes())

    def _drain_backlog(self, now: float, force: bool = False) -> None:
        """Release backlog bytes once the simulated consumer "wakes up".

        ``force`` is used when the peer sent FIN: no more data can arrive, so
        waiting for the simulated consumer delay would only risk a spurious
        "peer closed before sending the whole file" error.
        """

        if not self.backlog:
            return
        while self.backlog and (
            force or now - self.backlog[0][0] >= self.consumer_delay
        ):
            _, size = self.backlog.popleft()
            self.backlog_bytes -= size
        self._maybe_send_window_update()

    def _maybe_send_window_update(self) -> None:
        """Tell the peer when a previously closed window reopens.

        Without this the sender only learns about the reopened window from
        its one-second probe, so a slow consumer would cap throughput at one
        window per probe interval.
        """

        window = self._advertised_window()
        previous = self.last_advertised_window
        if previous is None:
            self.last_advertised_window = window
            return
        if window <= previous:
            return
        # Also announce a window that grew from "too small for one more
        # packet" to "room for one": the sender cannot send and, the window
        # being non-zero, will not probe either, so it would stall.
        if (
            previous == 0
            or window - previous >= self.window_update_threshold
            or previous < self.payload_limit <= window
        ):
            self.ack_urgent = True
        self.last_advertised_window = window

    def _next_wait(self, now: float) -> float:
        deadlines: list[float] = []
        deadline = self.sender.next_deadline(self.rtt.rto)
        if deadline is not None:
            deadlines.append(deadline)
        if self._needs_probe():
            deadlines.append(self.last_probe + 1.0)
        if self.backlog:
            deadlines.append(self.backlog[0][0] + self.consumer_delay)
        if self.ack_deadline is not None:
            deadlines.append(self.ack_deadline)
        wait = 0.2 if not deadlines else max(0.0, min(min(deadlines) - now, 0.5))
        injector = self.connection.fault_injector
        if injector is not None and getattr(injector, "has_held_datagram", False):
            # A held datagram is released as soon as the socket goes idle, so
            # a reordered packet is delayed by milliseconds instead of by a
            # full RTO. Without this cap, every sending window whose last
            # packet is held would stall until the base timer expires.
            return min(wait, 0.02)
        return wait

    # -- sending ---------------------------------------------------------

    def _record_metrics(self) -> None:
        metrics = self.send_metrics
        if metrics is None:
            return
        # Without a congestion controller there is no cwnd to report; the send
        # budget is limited by peer_rwnd alone, so recording the local receive
        # capacity here would invent a window that never took part in sending.
        if self.controller is not None:
            metrics.observe_cwnd(self.controller.cwnd)
        metrics.observe_rwnd(self.peer_rwnd)

    def _record_window_sample(self) -> None:
        """Sample the windows after a send attempt, when flight is meaningful."""

        if self.send_metrics is None:
            return
        cwnd = self.controller.cwnd if self.controller is not None else 0
        self.send_metrics.observe_window(
            cwnd, self.peer_rwnd, self.sender.in_flight_bytes
        )

    def _record_receive_window_sample(self) -> None:
        """Sample the advertised receive window for the receive direction.

        A pure receiver has no cwnd, so ``cwnd`` is written as zero and the
        trace is only meaningful for its ``rwnd`` column. Without this the
        receiver side of every run produced an empty curve, which is exactly
        the line the flow-control experiment needs to show.
        """

        if self.receive_metrics is None:
            return
        self.receive_metrics.observe_window(0, self._advertised_window(), 0)

    def _transmit(self, packet: Packet) -> None:
        self.connection._send(packet)
        if self.send_metrics is not None:
            self.send_metrics.data_packets_sent += 1
            self.send_metrics.bytes_sent += len(packet.payload)

    def _sack_bitmap(self) -> int:
        if isinstance(self.receiver, SelectiveRepeatReceiver):
            return self.receiver.sack_bitmap()
        return 0

    def _send_ack(self) -> None:
        sack_bitmap = self._sack_bitmap()
        window = self._advertised_window()
        self.connection._send(
            Packet(
                flags=FLAG_ACK,
                connection_id=self.connection.connection_id,
                sequence_number=self.connection.send_next,
                ack_number=self.connection.receive_next,
                sack_bitmap=sack_bitmap,
                receive_window=window,
            )
        )
        self.last_advertised_window = window
        if self.receive_metrics is not None:
            self.receive_metrics.ack_packets_sent += 1

    def _clear_ack_state(self) -> None:
        self.ack_urgent = False
        self.ack_deferred = 0
        self.ack_deadline = None

    def _ack_due(self, now: float) -> bool:
        if self.ack_urgent:
            return True
        if not self.ack_deferred:
            return False
        # Once the file is complete nothing else will arrive to coalesce
        # with, and holding the last ACK would only cost the sender an RTO.
        return (
            self.ack_deferred >= 2
            or (self.ack_deadline is not None and now >= self.ack_deadline)
            or self._receive_done()
        )

    def _send_pending_ack(self, now: float) -> None:
        coalesced = self.ack_deferred >= 2
        timed_out = (
            not self.ack_urgent
            and self.ack_deadline is not None
            and now >= self.ack_deadline
        )
        if (coalesced or timed_out) and self.receive_metrics is not None:
            self.receive_metrics.delayed_acks += 1
        self._send_ack()
        self._clear_ack_state()

    def _flush_new_data(self, now: float) -> bool:
        # Keep up to one window of payloads queued so a single loop
        # iteration can fill the whole send window. Queueing only when
        # ``pending`` was empty limited each iteration to one new DATA,
        # which made the window ACK-clocked one packet at a time.
        while (
            len(self.sender.pending) < self.sender.window_packets
            and self.outbound is not None
            and not self.outbound.finished
        ):
            record = self.outbound.next_record()
            if record is None:
                break
            self.sender.queue(record)

        if not self.sender.pending and not self.sender.outstanding:
            self._record_metrics()
            return False

        self._record_metrics()
        window_bytes = (
            self.peer_rwnd
            if self.controller is None
            else min(self.peer_rwnd, self.controller.cwnd)
        )
        budget = max(0, window_bytes - self.sender.in_flight_bytes)
        packets = self.sender.poll_new_packets(
            now,
            ack_number=self.connection.receive_next,
            receive_window=self._advertised_window(),
            # The piggybacked ACK must carry the same SACK information as a
            # standalone ACK, because sending DATA clears the pending ACK.
            sack_bitmap=self._sack_bitmap(),
            max_bytes=budget,
        )
        for packet in packets:
            self._transmit(packet)
            # Time each packet from its own send, not from the start of the
            # batch: a slow send path (e.g. injected per-packet delay) would
            # otherwise make later packets in the batch time out early.
            sent_at = time.monotonic()
            segment = self.sender.outstanding.get(packet.sequence_number)
            if segment is not None:
                segment.first_sent_at = sent_at
                segment.last_sent_at = sent_at
        self.connection.send_next = self.sender.send_next
        self._record_window_sample()
        return bool(packets)

    # -- receiving -------------------------------------------------------

    def _receive(self, wait: float) -> Packet | None:
        previous = self.connection.sock.gettimeout()
        self.connection.sock.settimeout(max(0.0, wait))
        try:
            datagram, address = self.connection.sock.recvfrom(2048)
        except (socket.timeout, BlockingIOError):
            return None
        finally:
            self.connection.sock.settimeout(previous)

        if address != self.connection.peer:
            return None
        try:
            packet = decode(datagram)
        except PacketError:
            if self.receive_metrics is not None:
                self.receive_metrics.checksum_errors += 1
            return None
        if packet.connection_id != self.connection.connection_id:
            if self.receive_metrics is not None:
                self.receive_metrics.unknown_packets += 1
            return None
        return packet

    def _on_packet(self, packet: Packet, now: float) -> bool:
        if packet.flags & FLAG_RST:
            reason = packet.payload.decode("utf-8", errors="replace")
            raise TransferError(f"peer reset the connection: {reason}")

        progressed = False
        if packet.flags & FLAG_PROBE:
            self.ack_urgent = True
            progressed = True
        if packet.flags & FLAG_ACK:
            progressed |= self._on_ack(packet, now)
        if packet.flags & FLAG_FIN:
            if packet.sequence_number == self.connection.receive_next:
                self.connection.receive_next = add(self.connection.receive_next)
            self.peer_fin = True
            self._drain_backlog(now, force=True)
            self.ack_urgent = True
            progressed = True
        if packet.flags & FLAG_DATA:
            if self.inbound is None:
                raise TransferError("received file data but no output file is configured")
            progressed |= self._on_data(packet, now)
        return progressed

    def _on_ack(self, packet: Packet, now: float) -> bool:
        self.peer_rwnd = packet.receive_window
        if self.send_metrics is not None:
            self.send_metrics.ack_packets_received += 1

        if self.mode == "sr":
            assert isinstance(self.sender, SelectiveRepeatSender)
            segments_before = dict(self.sender.outstanding)
            try:
                acknowledged_sequences = self.sender.on_ack(
                    packet.ack_number, packet.sack_bitmap
                )
            except ValueError as error:
                raise TransferError(f"invalid selective ACK: {error}") from error
            acknowledged_segments = [
                segments_before[sequence]
                for sequence in acknowledged_sequences
                if sequence in segments_before
            ]
        else:
            assert isinstance(self.sender, GoBackNSender)
            try:
                acknowledged_segments = self.sender.on_ack(packet.ack_number)
            except ValueError as error:
                raise TransferError(f"invalid cumulative ACK: {error}") from error

        acked_bytes = self.sender.last_acked_bytes
        self.connection.send_next = self.sender.send_next
        if acked_bytes <= 0:
            if packet.flags & FLAG_DATA:
                # Every DATA in one of the peer's batches carries the same
                # piggybacked (ack, sack). Like TCP (RFC 5681), only pure
                # ACKs count as duplicates; otherwise a loss-free duplex
                # transfer triggers spurious fast retransmits.
                return False
            signature = (packet.ack_number, packet.sack_bitmap)
            if signature == self.last_ack_signature:
                self.duplicate_acks += 1
            else:
                self.duplicate_acks = 1
                self.last_ack_signature = signature
            if self.duplicate_acks == 3 and self.fast_retransmitted_for != signature:
                self.fast_retransmitted_for = signature
                if self.controller is not None:
                    self.controller.on_fast_retransmit()
                fast_packets = self.sender.fast_retransmit(now)
                for fast_packet in fast_packets:
                    self.connection._send(fast_packet)
                if self.send_metrics is not None:
                    self.send_metrics.fast_retransmits += len(fast_packets)
                return bool(fast_packets)
            return False

        for segment in acknowledged_segments:
            if segment.retransmission_count == 0:
                sample = max(0.0, now - segment.first_sent_at)
                self.rtt.sample(sample)
                if self.send_metrics is not None:
                    self.send_metrics.observe_rtt(sample)
        if self.controller is not None:
            self.controller.on_new_ack(acked_bytes)
        self.duplicate_acks = 0
        self.last_ack_signature = None
        self.fast_retransmitted_for = None
        self.connection.send_next = self.sender.send_next
        return True

    def _on_data(self, packet: Packet, now: float) -> bool:
        assert self.inbound is not None
        expected_before = self.connection.receive_next
        sr_buffered_before = (
            self.receiver.buffered_bytes
            if isinstance(self.receiver, SelectiveRepeatReceiver)
            else 0
        )
        delivered: list[bytes] = []
        if self.mode == "sr":
            assert isinstance(self.receiver, SelectiveRepeatReceiver)
            delivered = self.receiver.receive(packet)
        else:
            assert isinstance(self.receiver, GoBackNReceiver)
            payload = self.receiver.receive(packet)
            if payload is not None:
                delivered = [payload]
        self.connection.receive_next = self.receiver.receive_next
        self._schedule_data_ack(len(delivered), sr_buffered_before, now)

        metrics = self.receive_metrics
        if metrics is not None:
            metrics.data_packets_received += 1
            metrics.bytes_received += len(packet.payload)
            if not delivered:
                if packet.sequence_number != expected_before and before(
                    packet.sequence_number, expected_before
                ):
                    metrics.duplicate_data += 1
                elif packet.sequence_number == expected_before:
                    pass
                else:
                    metrics.out_of_order += 1

        # Records reach the file assembler as soon as they are delivered in
        # order, before any ACK can cover them: FILE_END is verified and the
        # file committed first, so a failing commit (digest mismatch,
        # os.replace error) can never look like a delivered file to the
        # sender. The slow consumer is modelled only by the backlog, which
        # keeps each record's bytes in rwnd until its own deadline.
        received_at = time.monotonic()
        for payload in delivered:
            self.inbound.feed(payload)
            self.backlog.append((received_at, len(payload)))
            self.backlog_bytes += len(payload)
        if metrics is not None:
            metrics.observe_rwnd(self._advertised_window())
        self._record_receive_window_sample()
        return bool(delivered)

    def _schedule_data_ack(
        self, advanced: int, sr_buffered_before: int, now: float
    ) -> None:
        """Decide whether the ACK for a DATA packet may wait.

        Only a packet that advanced ``rcv_nxt`` by exactly one with no
        out-of-order data buffered before or after may be delayed. Anything
        else (out-of-order, duplicate, filling a gap) is acknowledged now so
        the sender sees duplicate ACKs and SACK changes as early as it would
        without delayed ACK.
        """

        sr_buffered_after = (
            self.receiver.buffered_bytes
            if isinstance(self.receiver, SelectiveRepeatReceiver)
            else 0
        )
        in_order = advanced == 1 and sr_buffered_before == 0 and sr_buffered_after == 0
        if self.effective_ack_delay <= 0 or not in_order:
            self.ack_urgent = True
            return
        self.ack_deferred += 1
        if self.ack_deadline is None:
            self.ack_deadline = now + self.effective_ack_delay

    # -- timers ----------------------------------------------------------

    def _needs_probe(self) -> bool:
        """Whether the sender is blocked by the peer window and must probe.

        Besides a zero window, a window too small for the next packet with
        nothing in flight is also a dead end: no ACK is coming back, so if
        the window update that reopens it is lost, only a probe recovers.
        """

        if self.peer_rwnd == 0:
            return bool(self.sender.pending or self.sender.outstanding)
        return bool(
            self.sender.pending
            and not self.sender.outstanding
            and self.peer_rwnd < len(self.sender.pending[0])
        )

    def _on_timers(self, now: float) -> None:
        if self._needs_probe() and now - self.last_probe >= 1.0:
            self.connection._send(
                Packet(
                    flags=FLAG_PROBE | FLAG_ACK,
                    connection_id=self.connection.connection_id,
                    sequence_number=self.connection.send_next,
                    ack_number=self.connection.receive_next,
                    receive_window=self._advertised_window(),
                )
            )
            self.last_probe = now

        deadline = self.sender.next_deadline(self.rtt.rto)
        if deadline is None or now < deadline:
            return
        expired = self.sender.timeout_packets(now, self.rtt.rto)
        if not expired:
            return
        if self.send_metrics is not None:
            self.send_metrics.timeouts += 1
        if self.controller is not None:
            self.controller.on_timeout()
        self.rtt.backoff()
        for packet in expired:
            self.connection._send(packet)
        self.last_progress = now
        if any(
            segment.retransmission_count > self.config.transport.max_retransmissions
            for segment in self.sender.outstanding.values()
        ):
            raise TransferError("maximum retransmissions exceeded for one segment")

    # -- completion ------------------------------------------------------

    def _finalize(self) -> None:
        if self.send_metrics is not None and self.outbound is not None:
            self.send_metrics.retransmissions = self.sender.retransmissions
            self.send_metrics.bytes_delivered = self.outbound.total_size
            self.send_metrics.finish()
        if self.receive_metrics is not None and self.inbound is not None:
            self.receive_metrics.bytes_delivered = self.inbound.expected_size or 0
            self.receive_metrics.finish()

    def abort(self) -> None:
        if self.inbound is not None:
            self.inbound.abort()


def _resolve_output_path(output: Path) -> Path:
    if output.exists() and output.is_dir():
        raise TransferError("output must be a file path, not a directory")
    return output


def _sha256_file(path: Path) -> bytes:
    hasher = hashlib.sha256()
    with path.open("rb") as stream:
        for block in iter(lambda: stream.read(1024 * 1024), b""):
            hasher.update(block)
    return hasher.digest()


def _record_stream(
    path: Path,
    transfer_id: int,
    total_size: int,
    digest: bytes,
    chunk_size: int,
) -> Iterator[bytes]:
    yield encode_record(make_file_meta(transfer_id, path.name, total_size, digest))
    with path.open("rb") as stream:
        offset = 0
        while True:
            body = stream.read(chunk_size)
            if not body:
                break
            yield encode_record(
                ApplicationRecord(
                    RecordKind.FILE_CHUNK,
                    transfer_id,
                    offset,
                    total_size,
                    body,
                )
            )
            offset += len(body)
    yield encode_record(
        ApplicationRecord(
            RecordKind.FILE_END,
            transfer_id,
            total_size,
            total_size,
            digest,
        )
    )


def _max_payload(connection: Connection, config: Config) -> int:
    configured = config.transport.max_payload
    negotiated = connection.options.max_payload if connection.options else configured
    value = min(configured, negotiated)
    if value <= RECORD_HEADER_SIZE:
        raise TransferError("max_payload must be larger than the application record header")
    return value


def transfer(
    connection: Connection,
    config: Config | None = None,
    mode: str = "stop",
    cc: str | None = None,
    *,
    send_path: Path | None = None,
    receive_path: Path | None = None,
    send_metrics: TransferMetrics | None = None,
    receive_metrics: TransferMetrics | None = None,
    consumer_delay_ms: int | None = None,
    ack_delay_ms: int | None = None,
    timeout: float | None = None,
) -> tuple[TransferMetrics | None, TransferMetrics | None]:
    """Run an optional send and an optional receive direction concurrently.

    Both directions share one connection and one socket, which is how the
    project demonstrates simultaneous bidirectional transfer.
    """

    config = config or Config()
    session = TransferSession(
        connection,
        config,
        mode,
        cc,
        send_metrics=send_metrics,
        receive_metrics=receive_metrics,
        consumer_delay_ms=consumer_delay_ms,
        ack_delay_ms=ack_delay_ms,
    )
    if send_path is not None:
        session.send_file(send_path)
    if receive_path is not None:
        session.receive_file(receive_path)
    if send_path is None and receive_path is None:
        raise TransferError("transfer needs a send path, a receive path, or both")
    try:
        session.run(timeout=timeout)
    except Exception:
        session.abort()
        raise
    return session.send_metrics, session.receive_metrics


def send_file(
    connection: Connection,
    path: Path,
    config: Config | None = None,
    mode: str = "stop",
    cc: str | None = None,
    metrics: TransferMetrics | None = None,
) -> TransferMetrics:
    """Reliably send *path* and return the transfer metrics."""

    send_metrics, _ = transfer(
        connection,
        config,
        mode,
        cc,
        send_path=path,
        send_metrics=metrics or TransferMetrics(role="?", mode=mode),
    )
    assert send_metrics is not None
    return send_metrics


def receive_file(
    connection: Connection,
    output: Path,
    config: Config | None = None,
    mode: str = "stop",
    cc: str | None = None,
    metrics: TransferMetrics | None = None,
) -> TransferMetrics:
    """Receive one file, verify its SHA-256 and return the transfer metrics."""

    _, receive_metrics = transfer(
        connection,
        config,
        mode,
        cc,
        receive_path=output,
        receive_metrics=metrics or TransferMetrics(role="?", mode=mode),
    )
    assert receive_metrics is not None
    return receive_metrics
