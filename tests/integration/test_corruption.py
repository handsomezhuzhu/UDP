import hashlib
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest

from rudp.config import Config, CongestionConfig, FaultInjectionConfig, TimerConfig, TransportConfig
from rudp.connection import Connection, ConnectionState
from rudp.constants import FLAG_ACK, FLAG_DATA, FLAG_SYN, RECV_BUFFER_SIZE
from rudp.fault_injector import FaultInjector
from rudp.file_transfer import TransferSession, receive_file, send_file
from rudp.options import NegotiatedOptions
from rudp.packet import Packet


def config(corrupt_rate: float = 0.0, retries: int = 40) -> Config:
    return Config(
        transport=TransportConfig(
            max_payload=512,
            receive_buffer_bytes=16384,
            window_packets=12,
            max_retransmissions=retries,
            idle_timeout_ms=30000,
        ),
        timer=TimerConfig(
            initial_rto_ms=150,
            min_rto_ms=80,
            max_rto_ms=1500,
            ack_delay_ms=0,
            time_wait_ms=50,
            linger_ms=200,
        ),
        congestion=CongestionConfig(
            initial_cwnd_packets=6,
            initial_ssthresh_packets=24,
            algorithm="reno",
        ),
        fault_injection=FaultInjectionConfig(
            enabled=corrupt_rate > 0, seed=11, corrupt_rate=corrupt_rate
        ),
    )


def options() -> NegotiatedOptions:
    return NegotiatedOptions(
        max_payload=512,
        receive_buffer_bytes=16384,
        arq_mode=2,
        cc_mode=2,
        sack_bits=32,
        window_packets=12,
    )


class HandshakeResilienceTests(unittest.TestCase):
    def test_corrupted_handshake_still_connects(self) -> None:
        """A lossy SYN/SYN-ACK/final-ACK exchange must still establish.

        Every handshake packet is retransmitted, and the passive side used to
        give up after its SYN-ACK budget while the active side was still
        retrying - a 10% corruption rate made a healthy pair fail to connect.
        """

        for seed in (1, 3, 7):
            with self.subTest(seed=seed):
                receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                receiver_socket.bind(("127.0.0.1", 0))
                sender_socket.bind(("127.0.0.1", 0))
                receiver = Connection(receiver_socket)
                sender = Connection(sender_socket)
                config_ = config(corrupt_rate=0.25)
                injector_r = FaultInjector(
                    FaultInjectionConfig(enabled=True, seed=seed, corrupt_rate=0.25)
                )
                injector_s = FaultInjector(
                    FaultInjectionConfig(enabled=True, seed=seed + 100, corrupt_rate=0.25)
                )
                receiver.fault_injector = injector_r
                sender.fault_injector = injector_s
                errors: list[BaseException] = []
                directory = tempfile.TemporaryDirectory()
                self.addCleanup(directory.cleanup)
                root = Path(directory.name)
                source = root / "source.bin"
                target = root / "target.bin"
                source.write_bytes(b"handshake" * 64)

                def accept() -> None:
                    try:
                        receiver.accept(options=options(), retries=40, timeout=0.05)
                        receive_file(receiver, target, config_, "sr", "reno")
                    except BaseException as error:  # noqa: BLE001
                        errors.append(error)

                thread = threading.Thread(target=accept)
                thread.start()
                try:
                    sender.connect(
                        receiver_socket.getsockname(),
                        options=options(),
                        retries=40,
                        timeout=0.05,
                    )
                    send_file(sender, source, config_, "sr", "reno")
                    thread.join(timeout=20)
                    self.assertFalse(thread.is_alive())
                    self.assertEqual(errors, [])
                    self.assertEqual(sender.state, ConnectionState.ESTABLISHED)
                    self.assertEqual(receiver.state, ConnectionState.ESTABLISHED)
                    self.assertEqual(target.read_bytes(), source.read_bytes())
                finally:
                    sender_socket.close()
                    receiver_socket.close()
                    if thread.is_alive():
                        receiver_socket.close()
                        thread.join(timeout=1)

    def test_duplicate_syn_ack_gets_another_final_ack(self) -> None:
        """After connecting, a repeated SYN-ACK must still be acknowledged."""

        receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver_socket.bind(("127.0.0.1", 0))
        sender_socket.bind(("127.0.0.1", 0))
        receiver_socket.settimeout(1.0)
        try:
            sender = Connection(
                sender_socket,
                peer=receiver_socket.getsockname(),
                connection_id=55,
                send_next=100,
                receive_next=200,
            )
            session = TransferSession(sender, config(), "sr", "reno")
            duplicate = Packet(
                flags=FLAG_SYN | FLAG_ACK,
                connection_id=55,
                sequence_number=199,
                ack_number=101,
                receive_window=16384,
            )

            session._on_packet(duplicate, time.monotonic())

            datagram, _ = receiver_socket.recvfrom(RECV_BUFFER_SIZE)
            answer = __import__("rudp.packet", fromlist=["decode"]).decode(datagram)
            self.assertEqual(answer.flags, FLAG_ACK)
            self.assertEqual(answer.ack_number, 200)
            self.assertEqual(answer.connection_id, 55)
        finally:
            sender_socket.close()
            receiver_socket.close()


class CorruptionTransferTests(unittest.TestCase):
    def test_transfer_survives_corrupted_packets(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.bin"
            target = root / "target.bin"
            source.write_bytes(bytes(range(256)) * 128)  # 32 KiB
            config_ = config(corrupt_rate=0.15)
            opts = options()
            receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            receiver_socket.bind(("127.0.0.1", 0))
            sender_socket.bind(("127.0.0.1", 0))
            receiver = Connection(receiver_socket)
            sender = Connection(sender_socket)
            sender.fault_injector = FaultInjector(
                FaultInjectionConfig(enabled=True, seed=5, corrupt_rate=0.15)
            )
            errors: list[BaseException] = []
            metrics: dict[str, dict] = {}

            def receive_side() -> None:
                try:
                    receiver.accept(options=opts, retries=60, timeout=0.05)
                    metrics["b"] = receive_file(
                        receiver, target, config_, "sr", "reno"
                    ).summary()
                except BaseException as error:  # noqa: BLE001
                    errors.append(error)

            thread = threading.Thread(target=receive_side)
            thread.start()
            try:
                sender.connect(
                    receiver_socket.getsockname(), options=opts, retries=60, timeout=0.05
                )
                metrics["a"] = send_file(sender, source, config_, "sr", "reno").summary()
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

            # Corrupted datagrams must be counted and never delivered.
            self.assertGreater(metrics["b"]["checksum_errors"], 0)
            self.assertEqual(metrics["b"]["bytes_delivered"], source.stat().st_size)


if __name__ == "__main__":
    unittest.main()
