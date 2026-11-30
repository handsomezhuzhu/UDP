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
