import hashlib
from pathlib import Path
import socket
import tempfile
import threading
import unittest

from rudp.application.records import RecordKind, encode as encode_record, make_file_meta
from rudp.config import Config, CongestionConfig, FaultInjectionConfig, TimerConfig, TransportConfig
from rudp.connection import Connection
from rudp.constants import FLAG_DATA
from rudp.file_transfer import TransferSession, send_file, receive_file
from rudp.packet import Packet
from rudp.options import NegotiatedOptions


def config_with(ack_delay_ms: int) -> Config:
    return Config(
        transport=TransportConfig(
            max_payload=512,
            receive_buffer_bytes=16384,
            window_packets=8,
            max_retransmissions=40,
            idle_timeout_ms=15000,
        ),
        timer=TimerConfig(
            initial_rto_ms=200,
            min_rto_ms=100,
            max_rto_ms=1000,
            ack_delay_ms=ack_delay_ms,
            time_wait_ms=50,
            linger_ms=100,
        ),
        congestion=CongestionConfig(
            initial_cwnd_packets=4,
            initial_ssthresh_packets=16,
            algorithm="none",
        ),
        fault_injection=FaultInjectionConfig(enabled=False),
    )


def options_for(config: Config) -> NegotiatedOptions:
    return NegotiatedOptions(
        max_payload=config.transport.max_payload,
        receive_buffer_bytes=config.transport.receive_buffer_bytes,
        arq_mode=2,
        cc_mode=0,
        sack_bits=32,
        window_packets=config.transport.window_packets,
    )


class DelayedAckUnitTests(unittest.TestCase):
    """Drive the receive path directly and inspect the ACK decision."""

    def _session(self, ack_delay_ms: int):
        peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        peer.bind(("127.0.0.1", 0))
        own = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        own.bind(("127.0.0.1", 0))
        config = config_with(ack_delay_ms)
        connection = Connection(
            own,
            peer=peer.getsockname(),
            connection_id=41,
            send_next=1,
            receive_next=10,
        )
        session = TransferSession(connection, config, "sr", "none")
        directory = tempfile.TemporaryDirectory()
        self.addCleanup(directory.cleanup)
        self.addCleanup(peer.close)
        self.addCleanup(own.close)
        session.receive_file(Path(directory.name) / "out.bin")
        return session


    def _data(self, sequence: int, payload: bytes) -> Packet:
        return Packet(
            flags=FLAG_DATA,
            connection_id=41,
            sequence_number=sequence,
            ack_number=1,
            payload=payload,
        )


    def test_zero_delay_acknowledges_every_segment(self) -> None:
        session = self._session(ack_delay_ms=0)
        digest = hashlib.sha256(b"x").digest()
        meta = encode_record(make_file_meta(1, "f.bin", 1, digest))

        session._on_packet(self._data(10, meta), 0.0)

        self.assertTrue(session.ack_pending)
        self.assertIsNone(session.ack_deadline)


    def test_delay_holds_the_first_ack_but_not_the_second(self) -> None:
        session = self._session(ack_delay_ms=500)
        digest = hashlib.sha256(b"x").digest()
        meta = encode_record(make_file_meta(1, "f.bin", 1, digest))
        chunk = encode_record(
            __import__("rudp.application.records", fromlist=["ApplicationRecord"]).ApplicationRecord(
                RecordKind.FILE_CHUNK, 1, 0, 1, b"x"
            )
        )

        session._on_packet(self._data(10, meta), 0.0)

        # First in-order segment: held, with a deadline, not sent yet.
        self.assertFalse(session.ack_pending)
        self.assertAlmostEqual(session.ack_deadline or 0.0, 0.5)

        session._on_packet(self._data(11, chunk), 0.01)

        # Second segment releases the ACK immediately.
        self.assertTrue(session.ack_pending)


    def test_out_of_order_data_is_acknowledged_at_once(self) -> None:
        session = self._session(ack_delay_ms=500)
        digest = hashlib.sha256(b"x").digest()
        meta = encode_record(make_file_meta(1, "f.bin", 1, digest))

        # Sequence 12 while 10 is expected: a gap the sender must hear about.
        session._on_packet(self._data(12, meta), 0.0)

        self.assertTrue(session.ack_pending)
        self.assertIsNone(session.ack_deadline)


    def test_deadline_bounds_the_wait(self) -> None:
        session = self._session(ack_delay_ms=200)
        digest = hashlib.sha256(b"x").digest()
        meta = encode_record(make_file_meta(1, "f.bin", 1, digest))

        session._on_packet(self._data(10, meta), 100.0)
        wait = session._next_wait(100.0)

        # The loop must wake up by the ACK deadline, not later.
        self.assertLessEqual(wait, 0.2 + 1e-9)


class DelayedAckTransferTests(unittest.TestCase):
    def test_transfer_succeeds_with_delayed_acks(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.bin"
            target = root / "target.bin"
            source.write_bytes(bytes(range(256)) * 80)  # 20_480 bytes
            config = config_with(ack_delay_ms=20)
            options = options_for(config)
            receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            receiver_socket.bind(("127.0.0.1", 0))
            sender_socket.bind(("127.0.0.1", 0))
            receiver = Connection(receiver_socket)
            sender = Connection(sender_socket)
            errors: list[BaseException] = []
            metrics: dict[str, dict] = {}

            def receive_side() -> None:
                try:
                    receiver.accept(options=options, retries=60, timeout=0.08)
                    metrics["b"] = receive_file(receiver, target, config, "sr", "none").summary()
                except BaseException as error:  # noqa: BLE001
                    errors.append(error)

            thread = threading.Thread(target=receive_side)
            thread.start()
            try:
                sender.connect(
                    receiver_socket.getsockname(), options=options, retries=60, timeout=0.08
                )
                metrics["a"] = send_file(sender, source, config, "sr", "none").summary()
                thread.join(timeout=30)
                self.assertFalse(thread.is_alive())
                self.assertEqual(errors, [])
                self.assertEqual(
                    hashlib.sha256(source.read_bytes()).digest(),
                    hashlib.sha256(target.read_bytes()).digest(),
                )
            finally:
                sender_socket.close()
                receiver_socket.close()
                if thread.is_alive():
                    receiver_socket.close()
                    thread.join(timeout=1)

            receiver_summary = metrics["b"]
            # Delaying must not cause spurious retransmissions ...
            self.assertEqual(metrics["a"]["timeouts"], 0)
            # ... and must actually reduce the ACK count.
            self.assertLess(
                receiver_summary["ack_packets_sent"],
                receiver_summary["data_packets_received"],
            )

    def test_ack_delay_is_validated_against_the_minimum_rto(self) -> None:
        from rudp.config import _validate

        config = config_with(ack_delay_ms=0)
        broken = Config(
            transport=config.transport,
            timer=TimerConfig(
                initial_rto_ms=200,
                min_rto_ms=100,
                max_rto_ms=1000,
                ack_delay_ms=100,
            ),
            congestion=config.congestion,
            fault_injection=config.fault_injection,
        )
        with self.assertRaises(ValueError):
            _validate(broken)


if __name__ == "__main__":
    unittest.main()
