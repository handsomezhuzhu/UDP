import hashlib
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest

from rudp.application.records import (
    ApplicationRecord,
    ControlCommand,
    RecordError,
    RecordKind,
    decode as decode_record,
    encode as encode_record,
    make_control,
    parse_control,
)
from rudp.config import (
    Config,
    CongestionConfig,
    FaultInjectionConfig,
    TimerConfig,
    TransportConfig,
)
from rudp.connection import Connection
from rudp.file_transfer import (
    InboundStream,
    TransferError,
    TransferSession,
    receive_file,
    send_file,
    transfer,
)
from rudp.options import NegotiatedOptions


def config() -> Config:
    return Config(
        transport=TransportConfig(
            max_payload=512,
            receive_buffer_bytes=16384,
            window_packets=8,
            max_retransmissions=40,
            idle_timeout_ms=20000,
        ),
        timer=TimerConfig(
            initial_rto_ms=150,
            min_rto_ms=80,
            max_rto_ms=1500,
            ack_delay_ms=0,
            time_wait_ms=100,
            linger_ms=150,
        ),
        congestion=CongestionConfig(
            initial_cwnd_packets=6,
            initial_ssthresh_packets=24,
            algorithm="reno",
        ),
        fault_injection=FaultInjectionConfig(),
    )


def options() -> NegotiatedOptions:
    return NegotiatedOptions(
        max_payload=512,
        receive_buffer_bytes=16384,
        arq_mode=2,
        cc_mode=2,
        sack_bits=32,
        window_packets=8,
    )


class ControlRecordTests(unittest.TestCase):
    def test_control_round_trip(self) -> None:
        for command in ControlCommand:
            record = make_control(7, command)
            decoded = decode_record(encode_record(record))
            self.assertEqual(decoded.kind, RecordKind.CONTROL)
            self.assertEqual(decoded.transfer_id, 7)
            self.assertEqual(parse_control(decoded), command)

    def test_malformed_control_is_rejected(self) -> None:
        empty = ApplicationRecord(RecordKind.CONTROL, 1, 0, 0, b"")
        with self.assertRaises(RecordError):
            parse_control(empty)

        unknown = ApplicationRecord(RecordKind.CONTROL, 1, 0, 0, b"\x7f")
        with self.assertRaises(RecordError):
            parse_control(unknown)

        not_control = ApplicationRecord(RecordKind.FILE_END, 1, 0, 0, b"\x01")
        with self.assertRaises(RecordError):
            parse_control(not_control)


class InboundControlTests(unittest.TestCase):
    def _stream(self) -> tuple[InboundStream, tempfile.TemporaryDirectory]:
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        return InboundStream(Path(directory.name) / "out.bin"), directory

    def test_cancel_aborts_the_receive(self) -> None:
        stream, _ = self._stream()

        with self.assertRaises(TransferError) as caught:
            stream.feed(encode_record(make_control(1, ControlCommand.CANCEL)))

        self.assertIn("cancel", str(caught.exception).lower())

    def test_pause_does_not_look_like_a_cancellation(self) -> None:
        """Only CANCEL may set the cancelled marker."""

        stream, _ = self._stream()

        stream.feed(encode_record(make_control(1, ControlCommand.PAUSE)))

        self.assertIsNone(stream.cancelled)
        self.assertEqual(stream.last_control, "PAUSE")
        self.assertFalse(stream.done)

    def test_control_for_another_transfer_is_ignored(self) -> None:
        """A stale CANCEL from a previous transfer must not abort this one."""

        stream, _ = self._stream()
        digest = hashlib.sha256(b"").digest()
        stream.feed(
            encode_record(
                ApplicationRecord(
                    RecordKind.FILE_META,
                    42,
                    0,
                    0,
                    __import__(
                        "rudp.application.records", fromlist=["make_file_meta"]
                    ).make_file_meta(42, "out.bin", 0, digest).body,
                )
            )
        )

        # Transfer 41 is not this one.
        stream.feed(encode_record(make_control(41, ControlCommand.CANCEL)))

        self.assertIsNone(stream.cancelled)
        self.assertFalse(stream.done)

    def test_cancel_before_metadata_still_aborts(self) -> None:
        """The sender may give up before FILE_META is even queued."""

        stream, _ = self._stream()

        with self.assertRaises(TransferError):
            stream.feed(encode_record(make_control(9, ControlCommand.CANCEL)))

    def test_status_records_are_ignored_after_metadata(self) -> None:
        """STATUS is accepted (and ignored) once a transfer is under way."""

        stream, _ = self._stream()
        digest = hashlib.sha256(b"").digest()
        stream.feed(
            encode_record(
                ApplicationRecord(
                    RecordKind.FILE_META,
                    1,
                    0,
                    0,
                    __import__(
                        "rudp.application.records", fromlist=["make_file_meta"]
                    ).make_file_meta(1, "out.bin", 0, digest).body,
                )
            )
        )

        stream.feed(
            encode_record(
                ApplicationRecord(RecordKind.STATUS, 1, 0, 0, b"progress=50%")
            )
        )

        self.assertFalse(stream.done)
        self.assertIsNone(stream.cancelled)

    def test_status_before_metadata_is_rejected(self) -> None:
        """A transfer cannot start with anything but FILE_META."""

        stream, _ = self._stream()

        with self.assertRaises(TransferError):
            stream.feed(
                encode_record(
                    ApplicationRecord(RecordKind.STATUS, 1, 0, 0, b"progress=50%")
                )
            )


class CancelTransferTests(unittest.TestCase):
    def test_cancel_stops_the_transfer_and_removes_the_partial_file(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.bin"
            target = root / "target.bin"
            source.write_bytes(bytes(range(256)) * 1024)  # 256 KiB
            config_ = config()
            opts = options()
            receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            receiver_socket.bind(("127.0.0.1", 0))
            sender_socket.bind(("127.0.0.1", 0))
            receiver = Connection(receiver_socket)
            sender = Connection(sender_socket)
            errors: dict[str, BaseException] = {}
            started = time.monotonic()

            def receive_side() -> None:
                try:
                    receiver.accept(options=opts, retries=60, timeout=0.05)
                    receive_file(receiver, target, config_, "sr", "reno")
                except BaseException as error:  # noqa: BLE001
                    errors["b"] = error

            thread = threading.Thread(target=receive_side)
            thread.start()
            try:
                sender.connect(
                    receiver_socket.getsockname(), options=opts, retries=60, timeout=0.05
                )
                session = TransferSession(sender, config_, "sr", "reno")
                session.send_file(source)
                session.cancel("test cancellation")
                # Run just long enough for the CANCEL record to be delivered.
                with self.assertRaises(BaseException):
                    session.run(timeout=20)
                thread.join(timeout=20)
                elapsed = time.monotonic() - started
                self.assertFalse(thread.is_alive())
                self.assertIn("b", errors)
                self.assertIn("cancel", str(errors["b"]).lower())
                # The idle timeout is 20 s, so a prompt failure is the point.
                self.assertLess(elapsed, 10.0)
                self.assertFalse(target.exists())
            finally:
                sender_socket.close()
                receiver_socket.close()
                if thread.is_alive():
                    receiver_socket.close()
                    thread.join(timeout=1)


if __name__ == "__main__":
    unittest.main()
