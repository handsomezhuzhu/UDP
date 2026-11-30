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
import threading
import time
from typing import Iterator

from .application.records import (
    CONTROL_NAMES,
    ApplicationRecord,
    ControlCommand,
    RECORD_HEADER_SIZE,
    RecordError,
    RecordKind,
    decode as decode_record,
    encode as encode_record,
    make_control,
    make_file_end,
    make_file_meta,
    meta_blob,
    parse_control,
    parse_meta_blob,
    split_meta,
)
from .arq.go_back_n import GoBackNReceiver, GoBackNSender
from .arq.selective_repeat import SelectiveRepeatReceiver, SelectiveRepeatSender
from .congestion_control import CongestionAlgorithm, CongestionController
from .config import Config
from .connection import Connection
from .constants import FLAG_ACK, FLAG_DATA, FLAG_FIN, FLAG_PROBE, FLAG_RST, FLAG_SYN
from .constants import RECV_BUFFER_SIZE
from .flow_control import ReceiveWindow
from .metrics import TransferMetrics, _now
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

    def finish(
        self, announced_size: int, announced_digest: bytes | None = None
    ) -> None:
        """Verify the transfer and publish the file.

        ``announced_digest`` is only checked when the sender repeated it; the
        authoritative comparison is between the digest carried by FILE_META
        and the digest the receiver just computed over the bytes it wrote.
        """

        if announced_size != self.total_size:
            raise TransferError("FILE_END size does not match FILE_META")
        if announced_digest is not None and announced_digest != self.expected_digest:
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
        # The metadata record is the one record whose size depends on the file
        # name, and it must fit in a single DATA payload. Checking it here
        # turns "invalid file metadata record" on the peer into a clear local
        # error that names the actual constraint.
        if chunk_size < 1:
            raise TransferError("max_payload leaves no room for file data")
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
            self.close()
            return None

    def close(self) -> None:
        """Release the underlying file handle.

        The generator keeps the file open between yields, so a failed or
        abandoned transfer would hold the handle until garbage collection -
        on Windows that is enough to make the file undeletable for the rest of
        the process.
        """

        records = self._records
        if records is not None:
            records.close()
            self._records = None


class InboundStream:
    """Reassemble one incoming file transfer with SHA-256 verification."""

    def __init__(self, output: Path) -> None:
        self.output = output
        self.assembler: FileAssembler | None = None
        self.transfer_id: int | None = None
        self.expected_size: int | None = None
        self.done = False
        # Set when the peer sends CANCEL; the session turns it into a
        # TransferError so the caller sees a definite outcome instead of a
        # silent truncation.
        self.cancelled: str | None = None
        self.last_control: str | None = None
        self.paused = False
        # Reassembly buffer for a metadata blob split into META_PART records.
        self._meta_parts: dict[int, bytes] = {}
        self._meta_total: int | None = None

    def feed(self, payload: bytes) -> None:
        if self.done:
            # Retransmissions arriving after FILE_END are duplicates.
            return
        try:
            record = decode_record(payload)
        except RecordError as error:
            raise TransferError(f"malformed application record: {error}") from error

        if record.kind is RecordKind.CONTROL:
            self._handle_control(record)
            return

        if self.assembler is None:
            if record.kind is RecordKind.META_PART:
                blob = self._accept_meta_part(record)
                if blob is None:
                    return
                self._begin_transfer(record.transfer_id, blob)
                return
            if record.kind is not RecordKind.FILE_META:
                raise TransferError("first application record must be FILE_META")
            self._begin_transfer(record.transfer_id, meta_blob(record))
            return

        if record.transfer_id != self.transfer_id:
            raise TransferError("received more than one transfer on one connection")
        if record.kind is RecordKind.FILE_CHUNK:
            self.assembler.write_chunk(record.offset, record.body)
        elif record.kind is RecordKind.FILE_END:
            # New senders leave the body empty: the digest is verified against
            # what the receiver computed. A non-empty body is a legacy sender
            # repeating the digest, which is checked for consistency.
            self.assembler.finish(record.total_size, record.body or None)
            self.done = True
        elif record.kind is RecordKind.FILE_META:
            raise TransferError("duplicate FILE_META after file data")
        # STATUS records are accepted and ignored by this version.

    def _accept_meta_part(self, record: ApplicationRecord) -> bytes | None:
        """Collect one metadata fragment; return the blob once complete."""

        if self.transfer_id is None:
            self.transfer_id = record.transfer_id
        elif record.transfer_id != self.transfer_id:
            raise TransferError("received more than one transfer on one connection")
        if self._meta_total is None:
            self._meta_total = record.total_size
        elif record.total_size != self._meta_total:
            raise TransferError("metadata fragments disagree about their length")
        if self._meta_total <= 0 or self._meta_total > 0xFFFF:
            raise TransferError("implausible metadata length")
        end = record.offset + len(record.body)
        if end > self._meta_total:
            raise TransferError("metadata fragment runs past the declared length")
        self._meta_parts[record.offset] = record.body
        if sum(len(part) for part in self._meta_parts.values()) < self._meta_total:
            return None
        blob = bytearray(self._meta_total)
        covered = 0
        for offset, part in sorted(self._meta_parts.items()):
            if offset > covered:
                raise TransferError("metadata fragments leave a gap")
            blob[offset : offset + len(part)] = part
            covered = max(covered, offset + len(part))
        if covered != self._meta_total:
            raise TransferError("metadata fragments do not cover the blob")
        self._meta_parts.clear()
        return bytes(blob)

    def _begin_transfer(self, transfer_id: int, blob: bytes) -> None:
        """Create the assembler once the whole metadata blob is available.

        The file size lives inside the blob rather than in the record's
        ``total_size`` field, so a fragmented FILE_META (where that field is
        the blob length) and a single-record one are handled identically.
        """

        try:
            name, digest, total_size = parse_meta_blob(blob)
        except RecordError as error:
            raise TransferError(f"invalid file metadata: {error}") from error
        if total_size < 0:
            raise TransferError("invalid declared file size")
        if not name or Path(name).name != name or name in (".", ".."):
            raise TransferError("unsafe file name in FILE_META")
        self.transfer_id = transfer_id
        self.expected_size = total_size
        self.assembler = FileAssembler(self.output, transfer_id, total_size, digest)

    @property
    def started(self) -> bool:
        """True once the metadata has been parsed and a transfer id exists."""

        return self.transfer_id is not None

    def _handle_control(self, record: ApplicationRecord) -> None:
        try:
            command = parse_control(record)
        except RecordError as error:
            raise TransferError(f"malformed control record: {error}") from error
        # A CANCEL aimed at some other transfer must not abort this one: the
        # check cannot wait until "assembler is not None" because CANCEL may
        # legitimately arrive before FILE_META (the sender gave up that early).
        if self.transfer_id is not None and record.transfer_id != self.transfer_id:
            return
        self.last_control = CONTROL_NAMES[command]
        if command is ControlCommand.CANCEL:
            self.cancelled = CONTROL_NAMES[command]
            raise TransferError("peer cancelled the transfer")
        if command is ControlCommand.PAUSE:
            self.paused = True
        elif command is ControlCommand.RESUME:
            self.paused = False

    def abort(self) -> None:
        if self.assembler is not None and not self.assembler.finished:
            self.assembler.abort()

    def __del__(self) -> None:
        # A stream that is abandoned without abort() would leave its part file
        # open (and on disk) until interpreter shutdown.
        if not self.done:
            try:
                self.abort()
            except Exception:  # noqa: BLE001 - nothing useful to do while dying
                pass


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
    ) -> None:
        if mode not in SUPPORTED_MODES:
            raise ValueError("mode must be stop, gbn or sr")
        if consumer_delay_ms is None:
            consumer_delay_ms = config.transport.consumer_delay_ms
        if not 0 <= consumer_delay_ms <= 60000:
            raise ValueError("consumer_delay_ms must be between 0 and 60000")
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
        # Single source of truth for receive-buffer occupancy: delivered
        # but unconsumed records plus selectively-buffered out-of-order
        # segments. TransferSession used to duplicate this arithmetic,
        # which is how the two could disagree about the advertised window.
        self.receive_window = ReceiveWindow(config.transport.receive_buffer_bytes)
        self.capacity = self.receive_window.capacity_bytes
        self.peer_rwnd = (
            connection.options.receive_buffer_bytes
            if connection.options is not None
            else config.transport.receive_buffer_bytes
        )
        self.outbound: OutboundStream | None = None
        self.inbound: InboundStream | None = None
        self.send_metrics = send_metrics
        self.receive_metrics = receive_metrics
        self.ack_pending = False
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
        self.backlog: deque[tuple[float, bytes]] = deque()
        self.last_advertised_window: int | None = None
        # Two MSS is the classic sizing rule, but it must stay reachable: a
        # receive buffer smaller than two segments can never grow its window
        # by that much, so the update would never fire and the sender would
        # wait for the one-second probe - or, if the window also blocks the
        # last record, deadlock until the idle timeout. Cap the threshold at
        # half the buffer so any meaningful reopening is reported.
        self.window_update_threshold = max(
            1, min(2 * self.payload_limit, self.capacity // 2)
        )
        # Counts segments accepted while the advertised window was already
        # zero. A conforming sender never does this; recording it turns a
        # silent accounting drift into something the run summary can show.
        self.window_violations = 0
        self.cancelled_reason = ""
        # Control records queued by cancel(); PAUSE/RESUME are advisory and
        # go out on PROBE datagrams instead. The outbox still exists because
        # cancel() is public and is commonly called from another thread (a
        # UI, a watchdog); the ARQ queue is owned by the run loop, so
        # appending to it directly would race with ``pending.pop(0)``.
        self._control_outbox: deque[bytes] = deque()
        self._control_lock = threading.Lock()
        # Last PAUSE/RESUME state that was actually queued. A caller may poll
        # or re-assert a policy as often as it likes; without this the outbox
        # grows without bound and the trailing records keep the transfer open
        # after the file is already delivered.
        self._requested_pause: bool | None = None
        # Set once when the transfer starts, and only read afterwards. Control
        # requests may run on another thread, so they must not read
        # ``inbound.transfer_id`` (owned by the run loop) directly.
        self._control_transfer: int | None = None
        # Set when the receiver asks us to stop (CONTROL PAUSE) and
        # cleared by RESUME. Retransmissions keep running: a pause must
        # not turn into a stall that the peer has to time out on.
        self.peer_paused = False
        self.last_peer_control: str | None = None
        # Delayed ACK (algorithm 6.1): hold the ACK for ack_delay_ms at most,
        # and never for more than two in-order segments. Zero means every
        # accepted segment is acknowledged immediately, which is the V1 rule.
        self.ack_delay = config.timer.ack_delay_ms / 1000.0
        self.ack_deadline: float | None = None
        self.pending_ack_segments = 0
        self._ack_immediately = False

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
        with self._control_lock:
            self._control_transfer = self.outbound.transfer_id
        if self.send_metrics is None:
            self.send_metrics = TransferMetrics(
                role="?", mode=self.mode, cc=self.cc_name
            )
        self.send_metrics.mode = self.mode
        self.send_metrics.cc = self.cc_name
        self.send_metrics.bytes_total = self.outbound.total_size
        self.send_metrics.started_at = _now()
        return self.send_metrics

    def request_pause(self) -> None:
        """Ask the peer to stop sending new data (CONTROL PAUSE).

        Repeating the request is a no-op: the peer already knows. That matters
        because a caller is likely to re-assert a policy on a timer, and each
        duplicate would otherwise become another reliable record competing
        with the file data for the window.
        """

        self._set_peer_command(ControlCommand.PAUSE)

    def request_resume(self) -> None:
        """Allow the peer to continue (CONTROL RESUME)."""

        self._set_peer_command(ControlCommand.RESUME)

    def _set_peer_command(self, command: ControlCommand) -> None:
        """Send PAUSE/RESUME as an advisory, coalesced signal.

        These are *state assertions*, not events: only the latest one matters
        and a repeat carries no information. Queuing them as reliable records
        looked tidier but was actively harmful - an application that
        re-asserts its policy on a timer (or a UI that flips a checkbox) grew
        the send queue without bound, and the trailing records kept the
        transfer alive long after the file had been delivered, until it timed
        out.

        They are therefore carried in a PROBE datagram, which consumes no
        sequence number and needs no acknowledgement. The session remembers
        what it asked for, so a lost assertion is repaired by the next one.
        CANCEL stays on the reliable path because it is a terminal event that
        must not be lost.
        """

        pause = command is ControlCommand.PAUSE
        if self._requested_pause is pause:
            return
        transfer_id = self._control_transfer_id()
        self._requested_pause = pause
        packet = Packet(
            flags=FLAG_PROBE | FLAG_ACK,
            connection_id=self.connection.connection_id,
            sequence_number=self.connection.send_next,
            ack_number=self.connection.receive_next,
            receive_window=self._advertised_window(),
            payload=encode_record(make_control(transfer_id, command)),
        )
        try:
            self.connection._send(packet)
        except OSError:
            # Advisory: losing one only costs the peer a stale state, which
            # the next assertion corrects.
            pass

    def _control_transfer_id(self) -> int:
        """Return the transfer id recorded when the transfer started.

        Read under the lock because request_pause/resume/cancel may run on a
        different thread than the run loop that sets it.
        """

        with self._control_lock:
            transfer_id = self._control_transfer
        if transfer_id is None:
            raise TransferError("cannot control a transfer that has not started")
        return transfer_id

    def _drain_control_outbox(self) -> None:
        """Move queued CANCEL records into the ARQ queue (run-loop thread).

        ``cancel`` is a public entry point and is commonly called from another
        thread; the ARQ queue belongs to the run loop, so the record goes
        through this outbox rather than being appended directly.
        """

        if not self._control_outbox:
            return
        with self._control_lock:
            pending = list(self._control_outbox)
            self._control_outbox.clear()
        for payload in pending:
            self.sender.queue(payload)

    def _apply_advisory_control(self, payload: bytes) -> None:
        """Handle a PAUSE/RESUME assertion carried by a PROBE datagram."""

        try:
            record = decode_record(payload)
            if record.kind is not RecordKind.CONTROL:
                return
            command = parse_control(record)
        except RecordError:
            # Advisory datagrams may be malformed; a bad one must not kill a
            # healthy transfer.
            return
        if command is ControlCommand.CANCEL:
            raise TransferError("peer cancelled the transfer")
        self.peer_paused = command is ControlCommand.PAUSE
        self.last_peer_control = CONTROL_NAMES[command]

    def cancel(self, reason: str = "") -> None:
        """Send a CANCEL control record for the current outbound transfer.

        The receiver turns this into an immediate, explicit failure instead
        of waiting for the idle timeout, and deletes its partial file. The
        record travels as ordinary reliable data, so it cannot overtake the
        chunks that precede it.
        """

        if self.outbound is None:
            raise TransferError("no outbound transfer to cancel")
        payload = encode_record(
            make_control(self._control_transfer_id(), ControlCommand.CANCEL)
        )
        with self._control_lock:
            self._control_outbox.append(payload)
        self.cancelled_reason = reason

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
        self.receive_metrics.started_at = _now()
        return self.receive_metrics

    # -- public loop -----------------------------------------------------

    def run(self, timeout: float | None = None) -> None:
        started = time.monotonic()
        self.last_progress = started
        idle_timeout = self.config.transport.idle_timeout_ms / 1000.0
        try:
            while True:
                now = time.monotonic()
                self._drain_control_outbox()
                self._drain_backlog(now)
                if self._flush_new_data(now):
                    self.ack_pending = False
                # A held ACK becomes due when the delay expires; the deadline
                # is only ever an upper bound, never a reason to drop the ACK.
                if (
                    self.ack_deadline is not None
                    and now >= self.ack_deadline
                ):
                    self.ack_pending = True
                if self.ack_pending:
                    self._send_ack()
                    self.ack_pending = False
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
                if packet is not None and self._on_packet(packet, time.monotonic()):
                    self.last_progress = time.monotonic()
                self._on_timers(time.monotonic())
        except BaseException:
            # Clean up partial output here as well as in transfer(): a caller
            # that drives the session directly would otherwise leave the part
            # file open (and on disk) until the process exits.
            self.abort()
            raise
        finally:
            self._flush_held_datagram()
            # Release the input file even on the success path: the generator
            # holds it open between yields and would otherwise keep the source
            # file locked until the session is collected.
            if self.outbound is not None:
                self.outbound.close()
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

    def _resend_final_ack(self) -> None:
        """Re-acknowledge the peer's SYN so it can leave SYN-RECEIVED."""

        self.connection._send(
            Packet(
                flags=FLAG_ACK,
                connection_id=self.connection.connection_id,
                sequence_number=self.connection.send_next,
                ack_number=self.connection.receive_next,
                receive_window=self._advertised_window(),
            )
        )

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
        # Flush an ACK that the delay policy was still holding. Without this
        # the last DATA/FILE_END of a transfer would wait for a retransmission
        # even though it had already been delivered and verified.
        if self.pending_ack_segments or self.ack_pending or self.ack_deadline is not None:
            self._send_ack()
            self.ack_pending = False
        while not self.peer_fin and time.monotonic() < deadline:
            packet = self._receive(0.05)
            if packet is None:
                continue
            if packet.flags & FLAG_RST:
                return
            if packet.flags & FLAG_FIN:
                if packet.sequence_number == self.connection.receive_next:
                    self.connection.receive_next = add(self.connection.receive_next)
                self.peer_fin = True
                self._drain_backlog(time.monotonic(), force=True)
                self.ack_pending = True
            elif packet.flags & FLAG_DATA:
                self.ack_pending = True
            if self.ack_pending:
                self._send_ack()
                self.ack_pending = False

    def _receive_done(self) -> bool:
        return self.inbound is None or self.inbound.done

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
        return self.receive_window.buffered_bytes

    def _advertised_window(self) -> int:
        return self.receive_window.advertised_window

    def _reserve_receive(self, byte_count: int) -> None:
        """Account for accepted data and flag a sender that overshoots rwnd."""

        if not self.receive_window.reserve(byte_count):
            self.window_violations += 1
            self.receive_window.force_reserve(byte_count)

    def _release_receive(self, byte_count: int) -> None:
        self.receive_window.consume(byte_count)

    def _sr_buffered_bytes(self) -> int:
        if isinstance(self.receiver, SelectiveRepeatReceiver):
            return self.receiver.buffered_bytes
        return 0

    def _drain_backlog(self, now: float, force: bool = False) -> None:
        """Hand held records to the assembler once the consumer "wakes up".

        ``force`` is used when the peer sent FIN: no more data can arrive, so
        waiting for the simulated consumer delay would only risk a spurious
        "peer closed before sending the whole file" error.
        """

        if not self.backlog:
            return
        while self.backlog and (
            force or now - self.backlog[0][0] >= self.consumer_delay
        ):
            _, payload = self.backlog.popleft()
            self._release_receive(len(payload))
            if self.inbound is not None:
                self.inbound.feed(payload)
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
        # Also report the moment the window can hold one full segment again:
        # a sender blocked on a record that did not fit cannot otherwise tell
        # that the space came back (its probe only covers a zero window).
        crossed_segment = previous < self.payload_limit <= window
        if (
            previous == 0
            or crossed_segment
            or window - previous >= self.window_update_threshold
        ):
            self.ack_pending = True
        self.last_advertised_window = window

    def _next_wait(self, now: float) -> float:
        deadlines: list[float] = []
        deadline = self.sender.next_deadline(self.rtt.rto)
        if deadline is not None:
            deadlines.append(deadline)
        if self._send_blocked_by_window() and self._has_more_to_send():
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

    def _send_ack(self) -> None:
        sack_bitmap = (
            self.receiver.sack_bitmap()
            if isinstance(self.receiver, SelectiveRepeatReceiver)
            else 0
        )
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
        self.ack_deadline = None
        self.pending_ack_segments = 0
        self._ack_immediately = False
        if self.receive_metrics is not None:
            self.receive_metrics.ack_packets_sent += 1

    def _schedule_ack(self, now: float) -> None:
        """Decide whether this data segment is acknowledged now or shortly.

        Immediate ACK is required whenever delaying would change protocol
        behaviour: out-of-order or duplicate data (fast retransmit depends on
        seeing the repeated cumulative ACK), a closed receive window, and of
        course ``ack_delay_ms == 0``. Otherwise the ACK is held for at most
        ``ack_delay_ms`` or until two segments have arrived.
        """

        self.pending_ack_segments += 1
        if (
            self.ack_delay <= 0
            or self._ack_immediately
            or self.pending_ack_segments >= 2
            or self._advertised_window() == 0
        ):
            self.ack_pending = True
            self.ack_deadline = None
            return
        if self.ack_deadline is None:
            self.ack_deadline = now + self.ack_delay

    def _send_blocked_by_window(self) -> bool:
        """Return whether the peer window is what is holding the sender back.

        ``peer_rwnd == 0`` is the textbook case, but a window that is merely
        *smaller than the next queued record* blocks exactly the same way and
        used to have no recovery path at all: the probe timer never armed, the
        record could never be sent, and the transfer died on the idle timeout.
        """

        if self.peer_rwnd <= 0:
            return True
        if not self.sender.pending:
            return False
        return len(self.sender.pending[0]) > self.peer_rwnd

    def _has_more_to_send(self) -> bool:
        """Return whether the send direction still has work of any kind.

        Used by the zero-window probe so it stays armed even when the window
        closed after the last in-flight segment was acknowledged: in that
        state ``pending`` and ``outstanding`` are both empty, but the file has
        not finished, so the peer's window-update ACK is the only way forward
        and a lost update has to be recovered by a probe.
        """

        if self.sender.pending or self.sender.outstanding:
            return True
        return self.outbound is not None and not self.outbound.finished

    def _flush_new_data(self, now: float) -> bool:
        if self.peer_paused:
            # The receiver asked us to stop. Retransmission timers keep
            # running (see _on_timers), so unacknowledged data is still
            # protected; only new records are held back.
            self._record_metrics()
            return False
        window_bytes = (
            self.peer_rwnd
            if self.controller is None
            else min(self.peer_rwnd, self.controller.cwnd)
        )

        # Queue enough records to cover the whole send window. Queuing a single
        # record per loop left the sender permanently at one segment in flight,
        # so the sliding window, cwnd growth and delayed ACK grouping never got
        # a chance to do anything.
        if self.outbound is not None and not self.outbound.finished:
            target = min(
                window_bytes, self.config.transport.window_packets * self.payload_limit
            )
            while (
                not self.outbound.finished
                and self.sender.pending_bytes < target
            ):
                record = self.outbound.next_record()
                if record is None:
                    break
                self.sender.queue(record)

        if not self.sender.pending and not self.sender.outstanding:
            self._record_metrics()
            return False

        self._record_metrics()
        budget = max(0, window_bytes - self.sender.in_flight_bytes)
        packets = self.sender.poll_new_packets(
            now,
            ack_number=self.connection.receive_next,
            receive_window=self._advertised_window(),
            max_bytes=budget,
        )
        for packet in packets:
            self._transmit(packet)
        self.connection.send_next = self.sender.send_next
        self._record_window_sample()
        return bool(packets)

    # -- receiving -------------------------------------------------------

    def _receive(self, wait: float) -> Packet | None:
        previous = self.connection.sock.gettimeout()
        self.connection.sock.settimeout(max(0.0, wait))
        try:
            datagram, address = self.connection.sock.recvfrom(RECV_BUFFER_SIZE)
        except (socket.timeout, BlockingIOError):
            return None
        except ConnectionResetError:
            # See Connection._receive: a transient ICMP unreachable must not
            # end the transfer; the retransmission timer recovers the packet.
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
        if packet.flags & FLAG_SYN and packet.flags & FLAG_ACK:
            # The peer is still in SYN-RECEIVED because our final ACK was
            # lost. It will keep retransmitting SYN-ACK and then give up
            # while we are already sending data, so answer it again - the
            # same duplicate-ACK rule TCP uses.
            self._resend_final_ack()
            return True

        progressed = False
        if packet.flags & FLAG_PROBE:
            if packet.payload:
                self._apply_advisory_control(packet.payload)
            self.ack_pending = True
            progressed = True
        if packet.flags & FLAG_ACK:
            progressed |= self._on_ack(packet, now)
        if packet.flags & FLAG_FIN:
            if packet.sequence_number == self.connection.receive_next:
                self.connection.receive_next = add(self.connection.receive_next)
            self.peer_fin = True
            self._drain_backlog(now, force=True)
            self.ack_pending = True
            progressed = True
        if packet.flags & FLAG_DATA:
            if self.inbound is None:
                # A send-only session still has to honour CONTROL records: the
                # receiver uses them to pause, resume or cancel. Anything else
                # really is a protocol error.
                if not self._on_control_payload(packet.payload):
                    raise TransferError(
                        "received file data but no output file is configured"
                    )
                self._schedule_ack(now)
                return True
            progressed |= self._on_data(packet)
            self.peer_paused = self.inbound.paused
            # Snapshot the transfer id once, so control requests on another
            # thread never have to read the stream object. Guarded by the
            # cheap check to keep the per-packet path lock-free.
            if self._control_transfer is None and self.inbound.started:
                with self._control_lock:
                    if self._control_transfer is None:
                        self._control_transfer = self.inbound.transfer_id
            self._schedule_ack(now)
        return progressed

    def _on_control_payload(self, payload: bytes) -> bool:
        """Apply a CONTROL record that arrived on a send-only session."""

        try:
            record = decode_record(payload)
        except RecordError:
            return False
        if record.kind is not RecordKind.CONTROL:
            return False
        try:
            command = parse_control(record)
        except RecordError as error:
            raise TransferError(f"malformed control record: {error}") from error
        if command is ControlCommand.CANCEL:
            raise TransferError("peer cancelled the transfer")
        self.peer_paused = command is ControlCommand.PAUSE
        self.last_peer_control = CONTROL_NAMES[command]
        return True

    def _on_ack(self, packet: Packet, now: float) -> bool:
        self.peer_rwnd = packet.receive_window
        if self.send_metrics is not None:
            self.send_metrics.ack_packets_received += 1

        send_base_before = self.sender.send_base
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

        # Duplicate-ACK counting follows RFC 5681: an ACK that does not
        # advance the cumulative ACK is a duplicate even when its SACK bitmap
        # reports new out-of-order data. Treating SACK progress as "new data"
        # reset the counter before it could reach three, so fast retransmit
        # never fired in selective-repeat mode - which silently made Tahoe and
        # Reno identical and left recovery entirely to timeouts.
        #
        # RFC 5681 also requires outstanding data: with an empty window every
        # stale or duplicated ACK still carries ack_number == send_base, so
        # counting those would trigger bogus retransmits of data that is
        # already acknowledged.
        advanced = self.sender.send_base != send_base_before
        has_outstanding = bool(self.sender.outstanding)
        if (
            not advanced
            and has_outstanding
            and packet.ack_number == send_base_before
        ):
            self.duplicate_acks += 1
            if (
                self.duplicate_acks == 3
                and self.fast_retransmitted_for != packet.ack_number
            ):
                self.fast_retransmitted_for = packet.ack_number
                if self.controller is not None:
                    self.controller.on_fast_retransmit()
                fast_packets = self.sender.fast_retransmit(now)
                for fast_packet in fast_packets:
                    self.connection._send(fast_packet)
                if self.send_metrics is not None:
                    self.send_metrics.fast_retransmits += len(fast_packets)

        for segment in acknowledged_segments:
            if segment.retransmission_count == 0:
                sample = max(0.0, now - segment.first_sent_at)
                self.rtt.sample(sample)
                if self.send_metrics is not None:
                    self.send_metrics.observe_rtt(sample)
        if acked_bytes > 0 and self.controller is not None:
            self.controller.on_new_ack(acked_bytes)
        if advanced:
            self.duplicate_acks = 0
            self.last_ack_signature = None
            self.fast_retransmitted_for = None
        self.connection.send_next = self.sender.send_next
        return bool(acknowledged_segments)

    def _on_data(self, packet: Packet) -> bool:
        assert self.inbound is not None
        expected_before = self.connection.receive_next
        buffered_before = self._sr_buffered_bytes()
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

        # Out-of-order data occupies receive buffer even though the application
        # has not seen it yet, so it must shrink the advertised window too.
        buffered_after = self._sr_buffered_bytes()
        if buffered_after > buffered_before:
            self._reserve_receive(buffered_after - buffered_before)
        elif buffered_after < buffered_before:
            self._release_receive(buffered_before - buffered_after)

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

        # Duplicates and out-of-order data must be acknowledged at once: the
        # sender's fast-retransmit path counts repeated cumulative ACKs.
        self._ack_immediately = not delivered

        received_at = time.monotonic()
        for payload in delivered:
            self.backlog.append((received_at, payload))
            self._reserve_receive(len(payload))
        if metrics is not None:
            metrics.observe_rwnd(self._advertised_window())
        self._record_receive_window_sample()
        return bool(delivered)

    # -- timers ----------------------------------------------------------

    def _on_timers(self, now: float) -> None:
        if (
            self._send_blocked_by_window()
            and self._has_more_to_send()
            and now - self.last_probe >= 1.0
        ):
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
            # A window violation is the receiver noticing that the sender sent
            # past the advertised window, so it belongs to the receive side.
            self.receive_metrics.window_violations = self.window_violations
            self.receive_metrics.bytes_delivered = self.inbound.expected_size or 0
            self.receive_metrics.finish()

    def abort(self) -> None:
        if self.outbound is not None:
            self.outbound.close()
        if self.inbound is not None:
            self.inbound.abort()

    def notify_peer(self, error: BaseException) -> None:
        """Tell the peer the transfer failed, so it stops waiting.

        The RST is the only signal the peer gets, and it travels over the same
        lossy path as everything else: a single transmission can be dropped,
        after which the peer waits out its entire idle timeout (30 s by
        default) before reporting a network fault for what was a local
        decision. Sending it three times costs three datagrams and makes a
        total loss unlikely; a duplicate RST is harmless because the handler
        only raises.
        """

        if self.connection.peer is None:
            return
        reason = f"{type(error).__name__}: {error}".encode("utf-8")[:200]
        packet = Packet(
            flags=FLAG_RST,
            connection_id=self.connection.connection_id,
            sequence_number=self.connection.send_next,
            ack_number=self.connection.receive_next,
            payload=reason,
        )
        for _ in range(3):
            try:
                self.connection._send(packet)
            except OSError:
                return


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
    # A file name long enough to push FILE_META past one payload is fragmented
    # rather than rejected: the record header is not part of the body budget.
    for part in split_meta(transfer_id, path.name, total_size, digest, chunk_size):
        yield encode_record(part)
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
    yield encode_record(make_file_end(transfer_id, total_size))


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
    )
    if send_path is None and receive_path is None:
        raise TransferError("transfer needs a send path, a receive path, or both")
    try:
        if send_path is not None:
            session.send_file(send_path)
        if receive_path is not None:
            session.receive_file(receive_path)
        session.run(timeout=timeout)
    except Exception as error:
        session.abort()
        # Tell the peer why the transfer stopped. Without this the other end
        # keeps waiting for data that will never arrive and only fails after
        # its idle timeout, which looks like a network fault rather than a
        # local configuration error (e.g. a payload too small for FILE_META).
        session.notify_peer(error)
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
