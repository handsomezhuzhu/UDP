"""Receive-loop edge cases over real loopback UDP (PR #7 review, round 2)."""

import dataclasses
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest
from unittest import mock

from rudp.config import FaultInjectionConfig
from rudp.connection import Connection
from rudp.constants import FLAG_DATA
from rudp.fault_injector import FaultInjector
from rudp.packet import decode
from rudp import file_transfer
from rudp.file_transfer import TransferSession, receive_file, send_file, transfer

if __package__:
    from .test_delayed_ack import make_config, make_options, payload
else:
    from test_delayed_ack import make_config, make_options, payload


class DropFirstWindowUpdate(FaultInjector):
    """Drop the first pure ACK that reopens a window too small for a packet."""

    def __init__(self, max_payload: int) -> None:
        super().__init__(FaultInjectionConfig(enabled=True, seed=5))
        self.max_payload = max_payload
        self.last_window: int | None = None
        self.dropped = 0

    def transmit(self, sock, datagram, peer, *, is_ack):
        packet = decode(datagram)
        if not packet.flags & FLAG_DATA:
            previous, self.last_window = self.last_window, packet.receive_window
            if (
                self.dropped == 0
                and previous is not None
                and previous < self.max_payload <= packet.receive_window
            ):
                self.dropped += 1
                self.dropped_packets += 1
                return 0
        return super().transmit(sock, datagram, peer, is_ack=is_ack)


class ReceiveLoopTests(unittest.TestCase):
    def _pair(self, mode: str, config):
        options = make_options(config, mode)
        a_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        b_sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        a_sock.bind(("127.0.0.1", 0))
        b_sock.bind(("127.0.0.1", 0))
        self.addCleanup(a_sock.close)
        self.addCleanup(b_sock.close)
        return Connection(a_sock), Connection(b_sock), options

    def test_window_smaller_than_two_packets_does_not_stall(self) -> None:
        # One full DATA leaves rwnd = 256 < max_payload; consuming it
        # reopens the window by only 512, below the 1024 update threshold.
        # The ACK must report the window after consumption, and a window
        # that regains room for one packet must be announced.
        base = make_config(window_packets=1)
        config = dataclasses.replace(
            base,
            transport=dataclasses.replace(base.transport, receive_buffer_bytes=768),
        )
        for mode in ("stop", "gbn", "sr"):
            with self.subTest(mode=mode), tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / "source.bin"
                target = Path(directory) / "target.bin"
                source.write_bytes(payload(4096))
                a, b, options = self._pair(mode, config)
                errors: list[BaseException] = []

                def side_b() -> None:
                    try:
                        b.accept(options=options, retries=60, timeout=0.08)
                        receive_file(b, target, config, mode, "reno")
                    except BaseException as error:  # noqa: BLE001
                        errors.append(error)

                thread = threading.Thread(target=side_b)
                thread.start()
                a.connect(b.sock.getsockname(), options=options, retries=60, timeout=0.08)
                send_file(a, source, config, mode, "reno")
                thread.join(timeout=20)
                self.assertFalse(thread.is_alive())
                self.assertEqual(errors, [])
                self.assertEqual(target.read_bytes(), source.read_bytes())

    def test_receive_metrics_finish_before_the_retransmission_grace_period(self) -> None:
        def check_metrics(session):
            self.assertIsNotNone(session.receive_metrics.finished_at)
            self.assertEqual(session.receive_metrics.bytes_delivered, 1024)

        with mock.patch.object(TransferSession, "_linger", check_metrics):
            self._one_way(make_config(), 1024)

    def test_sender_does_not_succeed_when_receiver_cannot_commit(self) -> None:
        # FILE_END must not be acknowledged before the file is verified and
        # moved into place; a failing os.replace() must fail the sender too.
        base = make_config()
        config = dataclasses.replace(
            base,
            transport=dataclasses.replace(base.transport, max_retransmissions=4),
        )
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.bin"
            target = Path(directory) / "target.bin"
            source.write_bytes(payload(4096))
            a, b, options = self._pair("sr", config)
            errors: list[BaseException] = []

            def side_b() -> None:
                try:
                    b.accept(options=options, retries=60, timeout=0.08)
                    receive_file(b, target, config, "sr", "reno")
                except BaseException as error:  # noqa: BLE001
                    errors.append(error)

            with mock.patch.object(
                file_transfer.os, "replace", side_effect=PermissionError("denied")
            ):
                thread = threading.Thread(target=side_b)
                thread.start()
                a.connect(b.sock.getsockname(), options=options, retries=60, timeout=0.08)
                with self.assertRaises(Exception):
                    send_file(a, source, config, "sr", "reno")
                thread.join(timeout=20)
            self.assertFalse(thread.is_alive())
            self.assertEqual(len(errors), 1)
            self.assertIsInstance(errors[0], PermissionError)
            self.assertFalse(target.exists())

    def _small_window_config(self, consumer_delay_ms: int, **timer):
        base = make_config(window_packets=1)
        return dataclasses.replace(
            base,
            transport=dataclasses.replace(
                base.transport,
                receive_buffer_bytes=768,
                consumer_delay_ms=consumer_delay_ms,
            ),
            timer=dataclasses.replace(base.timer, **timer),
        )

    def _one_way(self, config, size: int, receiver_injector=None):
        with tempfile.TemporaryDirectory() as directory:
            source = Path(directory) / "source.bin"
            target = Path(directory) / "target.bin"
            source.write_bytes(payload(size))
            a, b, options = self._pair("sr", config)
            errors: list[BaseException] = []
            result: dict[str, dict] = {}

            def side_b() -> None:
                try:
                    b.accept(options=options, retries=60, timeout=0.08)
                    if receiver_injector is not None:
                        b.fault_injector = receiver_injector
                    result["b"] = receive_file(b, target, config, "sr", "reno").summary()
                except BaseException as error:  # noqa: BLE001
                    errors.append(error)

            thread = threading.Thread(target=side_b)
            thread.start()
            a.connect(b.sock.getsockname(), options=options, retries=60, timeout=0.08)
            send_file(a, source, config, "sr", "reno")
            thread.join(timeout=20)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(target.read_bytes(), source.read_bytes())
            return result["b"]

    def test_lost_window_update_is_recovered_by_probing(self) -> None:
        # With nothing in flight and a window too small for the next packet,
        # no ACK can carry the reopened window back; the sender must probe.
        config = self._small_window_config(25)
        injector = DropFirstWindowUpdate(config.transport.max_payload)
        self._one_way(config, 4096, receiver_injector=injector)
        self.assertEqual(injector.dropped, 1)

    def test_file_end_keeps_the_consumer_delay(self) -> None:
        # Committing the file before acknowledging FILE_END must not make the
        # slow consumer skip its per-record delay.
        # The buffer holds the whole file, so only the consumer delay can
        # keep the receiver from finishing as soon as FILE_END arrives.
        base = make_config()
        config = dataclasses.replace(
            base,
            transport=dataclasses.replace(base.transport, consumer_delay_ms=300),
            timer=dataclasses.replace(base.timer, linger_ms=0),
        )
        summary = self._one_way(config, 1024)
        self.assertGreaterEqual(summary["duration_ms"], 290)

    def test_finished_session_leaves_the_next_transfer_queued(self) -> None:
        # Sequential A->B then B->A on one connection with no linger. A
        # pause after A's final ACK lets B's first reverse DATA queue up;
        # the finished send-only session must leave it for receive_file().
        base = make_config()
        config = dataclasses.replace(
            base, timer=dataclasses.replace(base.timer, linger_ms=0)
        )
        original_on_ack = TransferSession._on_ack

        def slow_last_ack(session, packet, now):
            result = original_on_ack(session, packet, now)
            if session.outbound is not None and session._send_done():
                time.sleep(0.015)
            return result

        with tempfile.TemporaryDirectory() as directory, mock.patch.object(
            TransferSession, "_on_ack", slow_last_ack
        ):
            root = Path(directory)
            a_source, b_source = root / "a.bin", root / "b.bin"
            a_target, b_target = root / "a-target.bin", root / "b-target.bin"
            a_source.write_bytes(b"A" * 12000)
            b_source.write_bytes(b"B" * 9000)
            a, b, options = self._pair("sr", config)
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
            a.connect(b.sock.getsockname(), options=options, retries=60, timeout=0.08)
            transfer(a, config, "sr", "reno", send_path=a_source)
            transfer(a, config, "sr", "reno", receive_path=a_target)
            thread.join(timeout=20)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(a_target.read_bytes(), b_source.read_bytes())
            self.assertEqual(b_target.read_bytes(), a_source.read_bytes())


if __name__ == "__main__":
    unittest.main()
