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
from rudp.application.records import ControlCommand, decode as decode_record, parse_control
from rudp.connection import Connection
from rudp.constants import FLAG_ACK, FLAG_PROBE
from rudp.fault_injector import FaultInjector
from rudp.packet import decode as decode_packet
from rudp.file_transfer import TransferError, TransferSession
from rudp.options import NegotiatedOptions


def config() -> Config:
    return Config(
        transport=TransportConfig(
            max_payload=512,
            receive_buffer_bytes=16384,
            window_packets=8,
            max_retransmissions=40,
            idle_timeout_ms=30000,
        ),
        timer=TimerConfig(
            initial_rto_ms=120,
            min_rto_ms=60,
            max_rto_ms=1200,
            ack_delay_ms=0,
            time_wait_ms=120,
            linger_ms=200,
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


class PauseSemanticsTests(unittest.TestCase):
    def test_pause_stops_new_data_and_resume_finishes_the_transfer(self) -> None:
        """CONTROL PAUSE must actually stall the sender.

        The command used to be recorded and ignored, so a peer that asked for
        a pause kept receiving data. This drives a real socket pair: the
        receiver pauses once the transfer is under way, the sender's byte
        counter must stop advancing, and RESUME must let it complete.
        """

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
            shared: dict[str, object] = {}
            paused_bytes: list[int] = []

            def receive_side() -> None:
                try:
                    receiver.accept(options=opts, retries=60, timeout=0.05)
                    # The session must be built after accept(), otherwise it
                    # captures the pre-handshake receive_next.
                    session = TransferSession(receiver, config_, "sr", "reno")
                    session.receive_file(target)
                    shared["receiver_session"] = session
                    session.run(timeout=90)
                except BaseException as error:  # noqa: BLE001
                    errors["receiver"] = error

            thread = threading.Thread(target=receive_side)
            thread.start()
            try:
                sender.connect(
                    receiver_socket.getsockname(), options=opts, retries=60, timeout=0.05
                )
                sender_session = TransferSession(sender, config_, "sr", "reno")
                sender_session.send_file(source)

                def watch() -> None:
                    deadline = time.monotonic() + 30
                    while time.monotonic() < deadline:
                        session = shared.get("receiver_session")
                        if session is not None and session.inbound is not None:
                            if session.inbound.transfer_id is not None:
                                break
                        time.sleep(0.005)
                    else:
                        return
                    session = shared["receiver_session"]
                    session.request_pause()
                    time.sleep(0.5)
                    paused_bytes.append(sender_session.send_metrics.bytes_sent)
                    time.sleep(0.5)
                    paused_bytes.append(sender_session.send_metrics.bytes_sent)
                    session.request_resume()

                watcher = threading.Thread(target=watch)
                watcher.start()
                sender_session.run(timeout=90)
                watcher.join(timeout=40)
                thread.join(timeout=90)

                self.assertEqual(errors, {})
                self.assertFalse(thread.is_alive(), "receiver did not finish")
                self.assertEqual(len(paused_bytes), 2, "watcher never paused")
                self.assertEqual(
                    paused_bytes[0],
                    paused_bytes[1],
                    "sender kept sending new data while the peer was paused",
                )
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

    def test_lost_resume_is_retried_and_stale_pause_is_ignored(self) -> None:
        class DropFirstResume(FaultInjector):
            resume_dropped = False

            def transmit(self, sock, datagram, peer, *, is_ack):
                packet = decode_packet(datagram)
                if (
                    packet.flags == FLAG_PROBE | FLAG_ACK
                    and parse_control(decode_record(packet.payload)) is ControlCommand.RESUME
                    and not self.resume_dropped
                ):
                    self.resume_dropped = True
                    return 0
                return super().transmit(sock, datagram, peer, is_ack=is_ack)

        with tempfile.TemporaryDirectory() as directory, socket.socket(
            socket.AF_INET, socket.SOCK_DGRAM
        ) as a_sock, socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as b_sock:
            a_sock.bind(("127.0.0.1", 0))
            b_sock.bind(("127.0.0.1", 0))
            a = Connection(a_sock, peer=b_sock.getsockname(), connection_id=4, extended_records=True)
            injector = DropFirstResume(FaultInjectionConfig())
            b = Connection(b_sock, peer=a_sock.getsockname(), connection_id=4,
                           extended_records=True, fault_injector=injector)
            send = TransferSession(a, config(), "sr", "none")
            receive = TransferSession(b, config(), "sr", "none")
            path = Path(directory) / "source.bin"
            path.write_bytes(b"sample")
            send.send_file(path)
            receive.receive_file(Path(directory) / "target.bin")
            send._flush_new_data(time.monotonic())
            receive._on_packet(receive._receive(1), time.monotonic())

            receive.request_pause()
            receive._service_controls(10.0)
            pause = send._receive(1)
            send._on_packet(pause, 10.0)
            receive._on_packet(receive._receive(1), 10.0)
            self.assertTrue(send.peer_paused)

            receive.request_resume()
            receive._service_controls(10.1)
            self.assertTrue(injector.resume_dropped)
            self.assertTrue(send.peer_paused)
            # The receiver retries without another request_resume() call.
            receive._service_controls(10.4)
            send._on_packet(send._receive(1), 10.4)
            receive._on_packet(receive._receive(1), 10.4)
            send._on_packet(pause, 10.5)
            self.assertFalse(send.peer_paused)
            self.assertEqual(send.last_peer_control, "RESUME")
            send.abort()
            receive.abort()

    def test_pause_before_metadata_is_rejected(self) -> None:
        receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            receiver_socket.bind(("127.0.0.1", 0))
            sender_socket.bind(("127.0.0.1", 0))
            connection = Connection(receiver_socket)
            session = TransferSession(connection, config(), "sr", "reno")

            with self.assertRaises(TransferError):
                session.request_pause()
        finally:
            receiver_socket.close()
            sender_socket.close()


if __name__ == "__main__":
    unittest.main()
