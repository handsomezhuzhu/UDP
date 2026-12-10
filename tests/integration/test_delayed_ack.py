"""Delayed ACK over real loopback UDP sockets (spec: ack-policy)."""

import dataclasses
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
from rudp.constants import (
    FLAG_ACK,
    ARQ_GO_BACK_N,
    ARQ_SELECTIVE_REPEAT,
    ARQ_STOP_AND_WAIT,
    FLAG_DATA,
)
from rudp.fault_injector import FaultInjector
from rudp.file_transfer import TransferSession, transfer
from rudp.options import NegotiatedOptions
from rudp.packet import Packet, decode
from rudp.sequence import add

ARQ = {"stop": ARQ_STOP_AND_WAIT, "gbn": ARQ_GO_BACK_N, "sr": ARQ_SELECTIVE_REPEAT}


def make_config(window_packets: int = 8) -> Config:
    return Config(
        transport=TransportConfig(
            max_payload=512,
            receive_buffer_bytes=16384,
            window_packets=window_packets,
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


def make_options(config: Config, mode: str) -> NegotiatedOptions:
    return NegotiatedOptions(
        max_payload=config.transport.max_payload,
        receive_buffer_bytes=config.transport.receive_buffer_bytes,
        arq_mode=ARQ[mode],
        cc_mode=2,
        sack_bits=32 if mode == "sr" else 0,
        window_packets=config.transport.window_packets,
    )


class ReorderDataOnly(FaultInjector):
    def __init__(self) -> None:
        super().__init__(FaultInjectionConfig(enabled=True, seed=3, reorder_rate=1.0))

    def transmit(self, sock, datagram, peer, *, is_ack):
        if decode(datagram).flags & FLAG_DATA:
            return super().transmit(sock, datagram, peer, is_ack=is_ack)
        sock.sendto(datagram, peer)
        return 1


def payload(size: int, salt: int = 0) -> bytes:
    return bytes((i * 7 + salt) % 256 for i in range(size))


class DelayedAckTests(unittest.TestCase):
    def _run(
        self,
        mode: str,
        *,
        a_size: int | None,
        b_size: int | None = None,
        a_ack_delay: int = 0,
        b_ack_delay: int = 0,
        config: Config | None = None,
        a_injector: FaultInjector | None = None,
    ) -> dict[str, dict]:
        """A sends ``a_size`` bytes to B; with ``b_size`` B also sends to A.

        Both directions run in one ``transfer`` call per side. Returns the
        receive-direction summaries keyed ``"b"`` (A to B) and ``"a"``, and
        the send-direction summaries keyed ``"a_send"`` and ``"b_send"``.
        """

        config = config or make_config()
        options = make_options(config, mode)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            a_source, b_source = root / "a.bin", root / "b.bin"
            a_target, b_target = root / "a-target.bin", root / "b-target.bin"
            if a_size is not None:
                a_source.write_bytes(payload(a_size))
            if b_size is not None:
                b_source.write_bytes(payload(b_size, salt=3))
            a_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            b_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            a_sock.bind(("127.0.0.1", 0))
            b_sock.bind(("127.0.0.1", 0))
            a, b = Connection(a_sock), Connection(b_sock)
            errors: list[BaseException] = []
            results: dict[str, dict] = {}

            def side_b() -> None:
                try:
                    b.accept(options=options, retries=60, timeout=0.08)
                    sent, received = transfer(
                        b,
                        config,
                        mode,
                        "reno",
                        send_path=b_source if b_size is not None else None,
                        receive_path=b_target if a_size is not None else None,
                        ack_delay_ms=b_ack_delay,
                    )
                    if received is not None:
                        results["b"] = received.summary()
                    if sent is not None:
                        results["b_send"] = sent.summary()
                except BaseException as error:  # noqa: BLE001 - asserted below
                    errors.append(error)

            thread = threading.Thread(target=side_b)
            thread.start()
            try:
                a.connect(b_sock.getsockname(), options=options, retries=60, timeout=0.08)
                if a_injector is not None:
                    a.fault_injector = a_injector
                sent, received = transfer(
                    a,
                    config,
                    mode,
                    "reno",
                    send_path=a_source if a_size is not None else None,
                    receive_path=a_target if b_size is not None else None,
                    ack_delay_ms=a_ack_delay,
                    timeout=20,
                )
                if received is not None:
                    results["a"] = received.summary()
                if sent is not None:
                    results["a_send"] = sent.summary()
                thread.join(timeout=20)
                self.assertFalse(thread.is_alive(), "side B did not finish")
                self.assertEqual(errors, [])
                if a_size is not None:
                    self.assertEqual(
                        hashlib.sha256(b_target.read_bytes()).digest(),
                        hashlib.sha256(a_source.read_bytes()).digest(),
                    )
                if b_size is not None:
                    self.assertEqual(
                        hashlib.sha256(a_target.read_bytes()).digest(),
                        hashlib.sha256(b_source.read_bytes()).digest(),
                    )
                return results
            finally:
                a_sock.close()
                b_sock.close()
                if thread.is_alive():
                    thread.join(timeout=1)

    def test_default_delay_acks_every_data_immediately(self) -> None:
        summary = self._run("sr", a_size=32768)["b"]
        self.assertEqual(summary["ack_delay_ms"], 0)
        self.assertEqual(summary["delayed_acks"], 0)

    def _assert_fewer_acks(self, mode: str) -> None:
        immediate = self._run(mode, a_size=65536)["b"]
        delayed = self._run(mode, a_size=65536, b_ack_delay=10)["b"]
        self.assertEqual(delayed["ack_delay_ms"], 10)
        self.assertGreater(delayed["delayed_acks"], 0)
        self.assertLess(delayed["ack_packets_sent"], immediate["ack_packets_sent"])

    def test_sr_delayed_ack_sends_fewer_acks(self) -> None:
        self._assert_fewer_acks("sr")

    def test_gbn_delayed_ack_sends_fewer_acks(self) -> None:
        self._assert_fewer_acks("gbn")

    def test_lone_data_is_acknowledged_when_the_delay_expires(self) -> None:
        # A one-packet window means every DATA arrives alone: nothing can be
        # coalesced, so each ACK is sent by the delay timer (or because the
        # file is complete) and the transfer must still finish.
        summary = self._run(
            "gbn", a_size=2048, b_ack_delay=10, config=make_config(window_packets=1)
        )["b"]
        self.assertGreater(summary["delayed_acks"], 0)

    def test_reordered_data_is_delivered_intact(self) -> None:
        summary = self._run(
            "sr", a_size=32768, b_ack_delay=10, a_injector=ReorderDataOnly()
        )["b"]
        self.assertGreater(summary["out_of_order"], 0)

    def test_stop_and_wait_ignores_ack_delay(self) -> None:
        summary = self._run("stop", a_size=8192, b_ack_delay=10)["b"]
        self.assertEqual(summary["ack_delay_ms"], 0)
        self.assertEqual(summary["delayed_acks"], 0)
        self.assertGreaterEqual(summary["ack_packets_sent"], summary["data_packets_received"])

    def test_sr_with_one_percent_loss_delivers_the_file(self) -> None:
        config = make_config()
        lossy = FaultInjector(
            dataclasses.replace(
                config.fault_injection, enabled=True, seed=7, drop_rate=0.01
            )
        )
        summary = self._run("sr", a_size=262144, b_ack_delay=10, a_injector=lossy)["b"]
        self.assertEqual(summary["bytes_delivered"], 262144)

    def test_mixed_peers_transfer_both_directions(self) -> None:
        results = self._run(
            "sr", a_size=20480, b_size=15360, a_ack_delay=0, b_ack_delay=10
        )
        self.assertEqual(results["b"]["ack_delay_ms"], 10)
        self.assertEqual(results["a"]["ack_delay_ms"], 0)
        self.assertEqual(results["a"]["delayed_acks"], 0)


    def test_loss_free_duplex_has_no_spurious_fast_retransmit(self) -> None:
        # Every DATA in a batch piggybacks the same (ack, sack); those must
        # not be counted as duplicate ACKs (PR #7 review, P1).
        for mode in ("gbn", "sr"):
            with self.subTest(mode=mode):
                results = self._run(mode, a_size=65536, b_size=65536)
                for sender, receiver in (("a_send", "b"), ("b_send", "a")):
                    if results[receiver]["out_of_order"] == 0:
                        self.assertEqual(results[sender]["fast_retransmits"], 0,
                                         (results[sender], results[receiver]))

    def test_batch_packets_are_timed_from_their_own_send(self) -> None:
        # A synchronous 25 ms per-packet send delay makes a batch take
        # longer than the fixed 80 ms RTO; packets must not time out just
        # because they were stamped with the batch start (PR #7 review).
        config = make_config()
        config = dataclasses.replace(
            config,
            timer=dataclasses.replace(
                config.timer, initial_rto_ms=80, min_rto_ms=80, max_rto_ms=80
            ),
        )
        slow = FaultInjector(
            dataclasses.replace(config.fault_injection, enabled=True, seed=1, delay_ms=25)
        )
        results = self._run("sr", a_size=8192, config=config, a_injector=slow)
        self.assertEqual(results["a_send"]["timeouts"], 0)
        self.assertEqual(results["a_send"]["retransmissions"], 0)


class PiggybackSackTests(unittest.TestCase):
    def test_piggybacked_ack_carries_the_sack_bitmap(self) -> None:
        # Receiver expects n, has buffered n+1 and sends its own DATA: the
        # piggybacked ACK must report n+1 in the SACK bitmap (PR #7 review).
        config = make_config()
        options = make_options(config, "sr")
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "b.bin"
            source.write_bytes(payload(4096))
            a_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            b_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            a_sock.bind(("127.0.0.1", 0))
            b_sock.bind(("127.0.0.1", 0))
            try:
                a, b = Connection(a_sock), Connection(b_sock)
                thread = threading.Thread(
                    target=b.accept, kwargs={"options": options, "retries": 60, "timeout": 0.08}
                )
                thread.start()
                a.connect(b_sock.getsockname(), options=options, retries=60, timeout=0.08)
                thread.join(timeout=5)
                session = TransferSession(b, config, "sr", "reno")
                session.send_file(source)
                session.receive_file(Path(directory) / "unused.bin")
                expected = b.receive_next
                session._on_data(
                    Packet(
                        flags=FLAG_DATA | FLAG_ACK,
                        connection_id=b.connection_id,
                        sequence_number=add(expected),
                        ack_number=b.send_next,
                        receive_window=16384,
                        payload=b"x" * 16,
                    ),
                    time.monotonic(),
                )
                self.assertTrue(session._flush_new_data(time.monotonic()))
                a_sock.settimeout(1.0)
                packet = decode(a_sock.recvfrom(2048)[0])
                self.assertTrue(packet.flags & FLAG_DATA)
                self.assertEqual(packet.ack_number, expected)
                self.assertEqual(packet.sack_bitmap, 1)
                session.outbound._records.close()
                session.inbound.abort()
            finally:
                a_sock.close()
                b_sock.close()

if __name__ == "__main__":
    unittest.main()
