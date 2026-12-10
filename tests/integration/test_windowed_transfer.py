import hashlib
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest

from rudp.config import (
    Config,
    CongestionConfig,
    FaultInjectionConfig,
    TimerConfig,
    TransportConfig,
)
from rudp.connection import Connection
from rudp.constants import ARQ_GO_BACK_N, ARQ_SELECTIVE_REPEAT, CC_RENO, FLAG_ACK, FLAG_DATA
from rudp.fault_injector import FaultInjector
from rudp.file_transfer import receive_file, send_file, transfer
from rudp.options import NegotiatedOptions
from rudp.packet import decode


def make_config() -> Config:
    return Config(
        transport=TransportConfig(
            max_payload=512,
            receive_buffer_bytes=16384,
            window_packets=8,
            max_retransmissions=40,
            idle_timeout_ms=10000,
        ),
        timer=TimerConfig(
            initial_rto_ms=80,
            min_rto_ms=40,
            max_rto_ms=1000,
            ack_delay_ms=0,
            time_wait_ms=50,
            linger_ms=100,
        ),
        congestion=CongestionConfig(
            initial_cwnd_packets=4,
            initial_ssthresh_packets=16,
            algorithm="reno",
        ),
        fault_injection=FaultInjectionConfig(enabled=False),
    )


def make_options(config: Config, mode: str, cc: str = "reno") -> NegotiatedOptions:
    return NegotiatedOptions(
        max_payload=config.transport.max_payload,
        receive_buffer_bytes=config.transport.receive_buffer_bytes,
        arq_mode=ARQ_GO_BACK_N if mode == "gbn" else ARQ_SELECTIVE_REPEAT,
        cc_mode={"none": 0, "tahoe": 1, "reno": 2}[cc],
        sack_bits=32 if mode == "sr" else 0,
        window_packets=config.transport.window_packets,
    )


class DropNthData(FaultInjector):
    def __init__(self, nth: int) -> None:
        super().__init__(FaultInjectionConfig(enabled=True, seed=1))
        self.remaining = nth

    def transmit(self, sock, datagram, peer, *, is_ack):
        packet = decode(datagram)
        if packet.flags & FLAG_DATA:
            self.remaining -= 1
            if self.remaining == 0:
                self.dropped_packets += 1
                return 0
        return super().transmit(sock, datagram, peer, is_ack=is_ack)


class DropFirstAcks(FaultInjector):
    def __init__(self, count: int) -> None:
        super().__init__(FaultInjectionConfig(enabled=True, seed=2))
        self.remaining = count

    def transmit(self, sock, datagram, peer, *, is_ack):
        if is_ack and self.remaining > 0:
            self.remaining -= 1
            self.dropped_packets += 1
            return 0
        return super().transmit(sock, datagram, peer, is_ack=is_ack)


class ReorderDataOnly(FaultInjector):
    def __init__(self) -> None:
        super().__init__(FaultInjectionConfig(enabled=True, seed=3, reorder_rate=1.0))

    def transmit(self, sock, datagram, peer, *, is_ack):
        packet = decode(datagram)
        if packet.flags & FLAG_DATA:
            return super().transmit(sock, datagram, peer, is_ack=is_ack)
        sock.sendto(datagram, peer)
        return 1


class WindowedTransferTests(unittest.TestCase):
    def _run(
        self,
        mode: str,
        size: int,
        *,
        cc: str = "reno",
        sender_injector: FaultInjector | None = None,
        receiver_injector: FaultInjector | None = None,
    ):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.bin"
            target = root / "target.bin"
            source.write_bytes((bytes(range(256)) * (size // 256 + 1))[:size])
            config = make_config()
            options = make_options(config, mode, cc)
            receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            receiver_socket.bind(("127.0.0.1", 0))
            sender_socket.bind(("127.0.0.1", 0))
            receiver = Connection(receiver_socket)
            sender = Connection(sender_socket)
            errors: list[BaseException] = []
            metrics: dict[str, object] = {}

            def receive_side() -> None:
                try:
                    receiver.accept(options=options, retries=60, timeout=0.08)
                    if receiver_injector is not None:
                        receiver.fault_injector = receiver_injector
                    metrics["receiver"] = receive_file(
                        receiver, target, config, mode, cc
                    ).summary()
                except BaseException as error:  # noqa: BLE001 - collected for assertion
                    errors.append(error)

            thread = threading.Thread(target=receive_side)
            thread.start()
            try:
                sender.connect(
                    receiver_socket.getsockname(), options=options, retries=60, timeout=0.08
                )
                if sender_injector is not None:
                    sender.fault_injector = sender_injector
                metrics["sender"] = send_file(sender, source, config, mode, cc).summary()
                thread.join(timeout=20)
                self.assertFalse(thread.is_alive(), "receiver thread did not finish")
                self.assertEqual(errors, [])
                self.assertTrue(target.exists())
                self.assertEqual(hashlib.sha256(source.read_bytes()).digest(), hashlib.sha256(target.read_bytes()).digest())
                self.assertEqual(target.stat().st_size, size)
                return metrics
            finally:
                sender_socket.close()
                receiver_socket.close()
                if thread.is_alive():
                    receiver_socket.close()
                    thread.join(timeout=1)

    def test_gbn_transfers_file_without_loss(self) -> None:
        metrics = self._run("gbn", 32768, cc="none")
        self.assertEqual(metrics["sender"]["bytes_delivered"], 32768)

    def test_sr_transfers_file_without_loss(self) -> None:
        metrics = self._run("sr", 65536, cc="reno")
        self.assertEqual(metrics["sender"]["bytes_delivered"], 65536)

    def test_gbn_recovers_from_dropped_data_and_ack(self) -> None:
        config = make_config()
        metrics = self._run(
            "gbn",
            32768,
            cc="none",
            sender_injector=DropNthData(3),
            receiver_injector=DropFirstAcks(2),
        )
        self.assertGreater(metrics["sender"]["retransmissions"], 0)

    def test_sr_recovers_from_ack_loss(self) -> None:
        # With several DATA in flight a later cumulative ACK covers the
        # lost ones, so recovery need not involve a timeout; ``_run``
        # already checks the delivered file byte for byte.
        injector = DropFirstAcks(2)
        metrics = self._run(
            "sr",
            32768,
            cc="reno",
            receiver_injector=injector,
        )
        # With a full send window the cumulative ACK of the following segment
        # covers the lost ones, so recovery must not depend on a timeout. The
        # helper already asserts the delivered file and its SHA-256; here we
        # only pin that the transfer really completed.
        self.assertEqual(metrics["sender"]["bytes_delivered"], 32768)
        self.assertEqual(injector.dropped_packets, 2)
        self.assertEqual(metrics["receiver"]["bytes_delivered"], 32768)

    def test_sr_recovers_from_reordering(self) -> None:
        metrics = self._run(
            "sr",
            32768,
            cc="none",
            sender_injector=ReorderDataOnly(),
        )
        self.assertEqual(metrics["sender"]["bytes_delivered"], 32768)

    def test_empty_file(self) -> None:
        metrics = self._run("sr", 0, cc="none")
        self.assertEqual(metrics["sender"]["bytes_delivered"], 0)

    def test_bidirectional_transfer_on_one_connection(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            a_source = root / "a.bin"
            b_source = root / "b.bin"
            a_target = root / "a-target.bin"
            b_target = root / "b-target.bin"
            a_source.write_bytes(b"A" * 12000)
            b_source.write_bytes(b"B" * 9000)
            config = make_config()
            options = make_options(config, "sr")
            receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            receiver_socket.bind(("127.0.0.1", 0))
            sender_socket.bind(("127.0.0.1", 0))
            b = Connection(receiver_socket)
            a = Connection(sender_socket)
            errors: list[BaseException] = []

            def side_b() -> None:
                try:
                    b.accept(options=options, retries=60, timeout=0.08)
                    receive_file(b, b_target, config, "sr", "reno")
                    send_file(b, b_source, config, "sr", "reno")
                except BaseException as error:  # noqa: BLE001
                    errors.append(error)

            thread = threading.Thread(target=side_b)
            thread.start()
            try:
                a.connect(receiver_socket.getsockname(), options=options, retries=60, timeout=0.08)
                send_file(a, a_source, config, "sr", "reno")
                receive_file(a, a_target, config, "sr", "reno")
                thread.join(timeout=20)
                self.assertFalse(thread.is_alive())
                self.assertEqual(errors, [])
                self.assertEqual(a_target.read_bytes(), b_source.read_bytes())
                self.assertEqual(b_target.read_bytes(), a_source.read_bytes())
            finally:
                sender_socket.close()
                receiver_socket.close()
                if thread.is_alive():
                    receiver_socket.close()
                    thread.join(timeout=1)

    def test_simultaneous_bidirectional_transfer(self) -> None:
        """Both directions run at the same time on one socket."""

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            a_source = root / "a.bin"
            b_source = root / "b.bin"
            a_target = root / "a-target.bin"
            b_target = root / "b-target.bin"
            a_source.write_bytes(bytes(range(256)) * 80)
            b_source.write_bytes(bytes(reversed(range(256))) * 60)
            config = make_config()
            options = make_options(config, "sr")
            receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            receiver_socket.bind(("127.0.0.1", 0))
            sender_socket.bind(("127.0.0.1", 0))
            b = Connection(receiver_socket)
            a = Connection(sender_socket)
            errors: list[BaseException] = []
            metrics: dict[str, object] = {}

            def side_b() -> None:
                try:
                    b.accept(options=options, retries=60, timeout=0.08)
                    _, received = transfer(
                        b,
                        config,
                        "sr",
                        "reno",
                        send_path=b_source,
                        receive_path=b_target,
                    )
                    metrics["b_receive"] = received.summary() if received else None
                except BaseException as error:  # noqa: BLE001
                    errors.append(error)

            thread = threading.Thread(target=side_b)
            thread.start()
            try:
                a.connect(receiver_socket.getsockname(), options=options, retries=60, timeout=0.08)
                _, received = transfer(
                    a,
                    config,
                    "sr",
                    "reno",
                    send_path=a_source,
                    receive_path=a_target,
                )
                metrics["a_receive"] = received.summary() if received else None
                thread.join(timeout=20)
                self.assertFalse(thread.is_alive())
                self.assertEqual(errors, [])
                self.assertEqual(a_target.read_bytes(), b_source.read_bytes())
                self.assertEqual(b_target.read_bytes(), a_source.read_bytes())
                self.assertEqual(metrics["a_receive"]["bytes_delivered"], b_source.stat().st_size)
                self.assertEqual(metrics["b_receive"]["bytes_delivered"], a_source.stat().st_size)
            finally:
                sender_socket.close()
                receiver_socket.close()
                if thread.is_alive():
                    receiver_socket.close()
                    thread.join(timeout=1)


    def test_small_payload_fragments_metadata_instead_of_failing(self) -> None:
        """A payload below the FILE_META size must still transfer.

        This used to raise 'max_payload 43 is too small for the FILE_META
        record'; the record is now fragmented into META_PART pieces and the
        file size travels inside the metadata blob. The test keeps the
        original tiny sizes so it fails if fragmentation regresses.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "a-long-enough-name-for-the-meta-record.bin"
            target = root / "target.bin"
            source.write_bytes(b"x" * 1024)
            config = make_config()
            tiny = Config(
                transport=TransportConfig(
                    max_payload=43,
                    receive_buffer_bytes=64,
                    window_packets=4,
                    max_retransmissions=40,
                    idle_timeout_ms=15000,
                ),
                timer=config.timer,
                congestion=config.congestion,
                fault_injection=config.fault_injection,
            )
            options = NegotiatedOptions(
                max_payload=43,
                receive_buffer_bytes=64,
                arq_mode=2,
                cc_mode=0,
                sack_bits=32,
                window_packets=4,
            )
            receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            receiver_socket.bind(("127.0.0.1", 0))
            sender_socket.bind(("127.0.0.1", 0))
            receiver = Connection(receiver_socket)
            sender = Connection(sender_socket)
            errors: list[BaseException] = []

            def receive_side() -> None:
                try:
                    receiver.accept(options=options, retries=60, timeout=0.08)
                    receive_file(receiver, target, tiny, "sr", "none")
                except BaseException as error:  # noqa: BLE001
                    errors.append(error)

            thread = threading.Thread(target=receive_side)
            thread.start()
            try:
                sender.connect(
                    receiver_socket.getsockname(), options=options, retries=60, timeout=0.08
                )
                send_file(sender, source, tiny, "sr", "none")
                thread.join(timeout=30)
                self.assertEqual(errors, [])
                self.assertFalse(thread.is_alive())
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

    def test_missing_input_file_resets_the_peer(self) -> None:
        """A transfer that cannot start must not leave the peer waiting.

        Without a RST the receiver would sit until its idle timeout, which
        looks like a network fault instead of a local mistake.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "target.bin"
            config = make_config()
            options = make_options(config, "sr")
            receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            receiver_socket.bind(("127.0.0.1", 0))
            sender_socket.bind(("127.0.0.1", 0))
            receiver = Connection(receiver_socket)
            sender = Connection(sender_socket)
            errors: list[BaseException] = []

            def receive_side() -> None:
                try:
                    receiver.accept(options=options, retries=60, timeout=0.08)
                    receive_file(receiver, target, config, "sr", "reno")
                except BaseException as error:  # noqa: BLE001
                    errors.append(error)

            thread = threading.Thread(target=receive_side)
            thread.start()
            started = time.monotonic()
            try:
                sender.connect(
                    receiver_socket.getsockname(), options=options, retries=60, timeout=0.08
                )
                with self.assertRaises(FileNotFoundError):
                    send_file(sender, root / "does-not-exist.bin", config, "sr", "reno")
                thread.join(timeout=10)
                elapsed = time.monotonic() - started
                self.assertFalse(thread.is_alive(), "peer kept waiting for data")
                self.assertEqual(len(errors), 1)
                self.assertIn("reset", str(errors[0]).lower())
                self.assertLess(elapsed, 5.0)
                self.assertFalse(target.exists())
            finally:
                sender_socket.close()
                receiver_socket.close()
                if thread.is_alive():
                    receiver_socket.close()
                    thread.join(timeout=1)


if __name__ == "__main__":
    unittest.main()
