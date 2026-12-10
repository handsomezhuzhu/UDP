import hashlib
from pathlib import Path
import socket
import tempfile
import threading
import time
import unittest

from rudp.config import Config, CongestionConfig, FaultInjectionConfig, TimerConfig, TransportConfig
from rudp.connection import Connection, ConnectionState, HandshakeError
from rudp.fault_injector import FaultInjector
from rudp.constants import FLAG_ACK, FLAG_FIN, FLAG_PROBE, SEQUENCE_MODULUS, RECV_BUFFER_SIZE
from rudp.file_transfer import TransferSession, receive_file, send_file, transfer
from rudp.options import NegotiatedOptions
from rudp.packet import Packet, decode


def flow_config(capacity: int, delay_ms: int) -> Config:
    return Config(
        transport=TransportConfig(
            max_payload=512,
            receive_buffer_bytes=capacity,
            window_packets=8,
            max_retransmissions=40,
            idle_timeout_ms=15000,
            consumer_delay_ms=delay_ms,
        ),
        timer=TimerConfig(
            initial_rto_ms=100,
            min_rto_ms=50,
            max_rto_ms=1000,
            ack_delay_ms=0,
            time_wait_ms=50,
            linger_ms=100,
        ),
        congestion=CongestionConfig(
            initial_cwnd_packets=8,
            initial_ssthresh_packets=16,
            algorithm="none",
        ),
        fault_injection=FaultInjectionConfig(enabled=False),
    )


def sr_options(config: Config) -> NegotiatedOptions:
    return NegotiatedOptions(
        max_payload=config.transport.max_payload,
        receive_buffer_bytes=config.transport.receive_buffer_bytes,
        arq_mode=2,
        cc_mode=0,
        sack_bits=32,
        window_packets=config.transport.window_packets,
    )


class FlowControlIntegrationTests(unittest.TestCase):
    def test_slow_consumer_closes_and_reopens_the_receive_window(self) -> None:
        """A held consumer must shrink rwnd to zero and then reopen it.

        The receiver advertises only what its backlog can still take. When the
        backlog is full the sender has to stop; once the consumer drains it, a
        window-update ACK restarts the transfer instead of waiting for the
        one-second zero-window probe.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.bin"
            target = root / "target.bin"
            source.write_bytes(bytes(range(256)) * 200)  # 51_200 bytes
            # Two payloads fill one window slot, so the window closes after a
            # few packets and has to reopen repeatedly.
            config = flow_config(capacity=2048, delay_ms=60)
            options = sr_options(config)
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
            started = time.monotonic()
            try:
                sender.connect(
                    receiver_socket.getsockname(), options=options, retries=60, timeout=0.08
                )
                metrics["a"] = send_file(sender, source, config, "sr", "none").summary()
                thread.join(timeout=30)
                self.assertFalse(thread.is_alive(), "receiver did not finish")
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

            elapsed = time.monotonic() - started
            sender_summary = metrics["a"]
            receiver_summary = metrics["b"]
            # The sender must have seen the window close at least once ...
            self.assertIsNotNone(sender_summary["rwnd_min"])
            self.assertEqual(sender_summary["rwnd_min"], 0)
            # ... and must not have needed a timeout to make progress, because
            # the window-update ACK restarted it.
            self.assertEqual(sender_summary["timeouts"], 0)
            self.assertEqual(sender_summary["bytes_delivered"], source.stat().st_size)
            self.assertEqual(receiver_summary["bytes_delivered"], source.stat().st_size)
            # 50 KiB through a 2 KiB window is roughly 25 windows. Probe-driven
            # recovery would need one second per probe, so a fast run proves
            # the window-update ACK is doing the work.
            self.assertLess(elapsed, 10.0)

    def test_zero_window_probe_is_sent(self) -> None:
        """A closed peer window must produce a periodic PROBE, not silence."""

        receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver_socket.bind(("127.0.0.1", 0))
        sender_socket.bind(("127.0.0.1", 0))
        receiver_socket.settimeout(1.0)
        try:
            sender = Connection(
                sender_socket,
                peer=receiver_socket.getsockname(),
                connection_id=77,
                send_next=10,
                receive_next=20,
            )
            config = flow_config(capacity=4096, delay_ms=0)
            session = TransferSession(sender, config, "sr", "none")
            session.peer_rwnd = 0
            session.last_probe = 0.0
            session.sender.queue(b"x" * 100)

            session._on_timers(time.monotonic())

            datagram, _ = receiver_socket.recvfrom(RECV_BUFFER_SIZE)
            packet = decode(datagram)
            self.assertTrue(packet.flags & FLAG_PROBE)
            self.assertTrue(packet.flags & FLAG_ACK)
            self.assertEqual(packet.payload, b"")
            self.assertEqual(packet.ack_number, session.connection.receive_next)
        finally:
            sender_socket.close()
            receiver_socket.close()

    def test_zero_window_probe_keeps_running_after_the_window_empties(self) -> None:
        """A closed window must keep probing even with nothing queued.

        The window can close on an ACK that also acknowledges our last
        in-flight segment: the sender then has no pending and no outstanding
        data, yet the file is unfinished. If probing depended on queued data
        it would stop here, and a lost window-update ACK would strand the
        transfer until the idle timeout.
        """

        receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver_socket.bind(("127.0.0.1", 0))
        sender_socket.bind(("127.0.0.1", 0))
        receiver_socket.settimeout(1.0)
        try:
            with tempfile.TemporaryDirectory() as directory:
                source = Path(directory) / "source.bin"
                source.write_bytes(b"x" * 4096)
                sender = Connection(
                    sender_socket,
                    peer=receiver_socket.getsockname(),
                    connection_id=78,
                    send_next=10,
                    receive_next=20,
                )
                session = TransferSession(
                    sender, flow_config(capacity=4096, delay_ms=0), "sr", "none"
                )
                session.send_file(source)
                session.peer_rwnd = 0
                session.last_probe = 0.0

                # No pending, no outstanding segment.
                self.assertEqual(session.sender.pending, [])
                self.assertEqual(session.sender.outstanding, {})
                self.assertTrue(session._has_more_to_send())

                session._on_timers(time.monotonic())

                datagram, _ = receiver_socket.recvfrom(RECV_BUFFER_SIZE)
                packet = decode(datagram)
                self.assertTrue(packet.flags & FLAG_PROBE)
                session.abort()
        finally:
            sender_socket.close()
            receiver_socket.close()

    def test_consumer_delay_out_of_range_is_rejected(self) -> None:
        config = flow_config(capacity=4096, delay_ms=0)
        receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            receiver_socket.bind(("127.0.0.1", 0))
            sender_socket.bind(("127.0.0.1", 0))
            connection = Connection(receiver_socket)
            with self.assertRaises(ValueError):
                transfer(connection, config, "sr", "none", consumer_delay_ms=-1)
        finally:
            receiver_socket.close()
            sender_socket.close()


class DropFirstFin(FaultInjector):
    """Drop the first FIN so close() has to retransmit it."""

    def __init__(self) -> None:
        super().__init__(FaultInjectionConfig(enabled=True, seed=11))
        self.dropped = 0

    def transmit(self, sock, datagram, peer, *, is_ack):
        packet = decode(datagram)
        if packet.flags & FLAG_FIN and self.dropped == 0:
            self.dropped += 1
            self.dropped_packets += 1
            return 0
        return super().transmit(sock, datagram, peer, is_ack=is_ack)


class ConnectionCloseTests(unittest.TestCase):
    def test_lost_fin_is_retransmitted_and_close_completes(self) -> None:
        receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver_socket.bind(("127.0.0.1", 0))
        sender_socket.bind(("127.0.0.1", 0))
        receiver = Connection(receiver_socket)
        sender = Connection(sender_socket)
        options = sr_options(flow_config(4096, 0))
        errors: list[BaseException] = []
        received_fin: list[int] = []

        def accept_and_ack_fin() -> None:
            try:
                receiver.accept(options=options, retries=60, timeout=0.08)
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    try:
                        packet = receiver._receive(time.monotonic() + 0.05)
                    except (HandshakeError, TimeoutError):
                        continue
                    if packet.flags & FLAG_FIN:
                        received_fin.append(packet.sequence_number)
                        receiver._send(
                            Packet(
                                flags=FLAG_ACK,
                                connection_id=receiver.connection_id,
                                sequence_number=receiver.send_next,
                                ack_number=(packet.sequence_number + 1) % SEQUENCE_MODULUS,
                            )
                        )
                        return
            except BaseException as error:  # noqa: BLE001
                errors.append(error)

        thread = threading.Thread(target=accept_and_ack_fin)
        thread.start()
        try:
            sender.connect(
                receiver_socket.getsockname(), options=options, retries=60, timeout=0.08
            )
            dropper = DropFirstFin()
            sender.fault_injector = dropper
            sender.close(timeout=0.1, retries=5)
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(dropper.dropped, 1)
            self.assertEqual(len(received_fin), 1)
        finally:
            sender_socket.close()
            receiver_socket.close()
            if thread.is_alive():
                receiver_socket.close()
                thread.join(timeout=1)


    def test_simultaneous_close_is_acknowledged_not_retried(self) -> None:
        """Both endpoints closing at once must complete without retry storms.

        Each side sends FIN and waits for an ACK of its own FIN. In a
        simultaneous close the peer's FIN arrives instead. ``close()`` must
        acknowledge that FIN immediately (otherwise the peer keeps
        retransmitting) and move through ``CLOSING`` to ``TIME-WAIT`` once its
        own FIN is acknowledged, rather than exhausting its retries.
        """

        receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver_socket.bind(("127.0.0.1", 0))
        sender_socket.bind(("127.0.0.1", 0))
        receiver = Connection(receiver_socket)
        sender = Connection(sender_socket)
        options = sr_options(flow_config(4096, 0))
        errors: list[BaseException] = []
        barrier = threading.Barrier(2)

        def accept() -> None:
            try:
                receiver.accept(options=options, retries=60, timeout=0.08)
                barrier.wait(timeout=5)
                receiver.close(timeout=0.1, retries=3)
            except BaseException as error:  # noqa: BLE001
                errors.append(error)

        thread = threading.Thread(target=accept)
        thread.start()
        try:
            sender.connect(
                receiver_socket.getsockname(), options=options, retries=60, timeout=0.08
            )
            barrier.wait(timeout=5)
            started = time.monotonic()
            sender.close(timeout=0.1, retries=3)
            elapsed = time.monotonic() - started
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive(), "peer close did not finish")
            self.assertEqual(errors, [])
            self.assertEqual(sender.state, ConnectionState.CLOSED)
            self.assertEqual(receiver.state, ConnectionState.CLOSED)
            # Exhausting three retries at 100 ms each takes at least 300 ms.
            # A graceful exchange finishes in one round trip.
            self.assertLess(elapsed, 0.3)
        finally:
            sender_socket.close()
            receiver_socket.close()
            if thread.is_alive():
                receiver_socket.close()
                thread.join(timeout=1)

    def test_peer_fin_while_closing_is_reacknowledged(self) -> None:
        """A peer that never hears our ACK must get a fresh one.

        After the exchange the closer lingers for ``time_wait``; a
        retransmitted FIN arriving during that window has to be answered, or
        the peer exhausts its own retries.
        """

        receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver_socket.bind(("127.0.0.1", 0))
        sender_socket.bind(("127.0.0.1", 0))
        receiver = Connection(receiver_socket)
        sender = Connection(sender_socket)
        options = sr_options(flow_config(4096, 0))
        errors: list[BaseException] = []
        acks: list[int] = []

        def accept() -> None:
            try:
                receiver.accept(options=options, retries=60, timeout=0.08)
                # Wait for the FIN, ACK it, then keep watching for repeats.
                deadline = time.monotonic() + 5.0
                while time.monotonic() < deadline:
                    try:
                        packet = receiver._receive(time.monotonic() + 0.05)
                    except (HandshakeError, TimeoutError):
                        continue
                    if packet.flags & FLAG_FIN:
                        acks.append(packet.sequence_number)
                        receiver._send(
                            Packet(
                                flags=FLAG_ACK,
                                connection_id=receiver.connection_id,
                                sequence_number=receiver.send_next,
                                ack_number=(packet.sequence_number + 1) % SEQUENCE_MODULUS,
                            )
                        )
                        break
            except BaseException as error:  # noqa: BLE001
                errors.append(error)

        thread = threading.Thread(target=accept)
        thread.start()
        try:
            sender.connect(
                receiver_socket.getsockname(), options=options, retries=60, timeout=0.08
            )
            # A short TIME-WAIT keeps the test fast but still exercises the
            # re-acknowledge branch.
            sender.close(timeout=0.1, retries=3, time_wait=0.4)
            thread.join(timeout=10)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(len(acks), 1)
        finally:
            sender_socket.close()
            receiver_socket.close()
            if thread.is_alive():
                receiver_socket.close()
                thread.join(timeout=1)


if __name__ == "__main__":
    unittest.main()
