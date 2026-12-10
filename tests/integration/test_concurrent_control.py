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
from rudp.file_transfer import TransferError, TransferSession, receive_file, send_file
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


class ConcurrentControlTests(unittest.TestCase):
    def test_pause_and_resume_from_another_thread_do_not_corrupt_the_queue(
        self,
    ) -> None:
        """request_pause/resume are public and get called off-thread.

        They used to append straight to the ARQ queue while the run loop was
        popping from it, so a caller in another thread could lose a record or
        corrupt the list. Requests now go through a locked outbox that the run
        loop drains, which this test hammers from a second thread.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.bin"
            target = root / "target.bin"
            source.write_bytes(bytes(range(256)) * 2048)  # 512 KiB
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

            def receive_side() -> None:
                try:
                    receiver.accept(options=opts, retries=60, timeout=0.05)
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
                session = TransferSession(sender, config_, "sr", "reno")
                session.send_file(source)

                stop = threading.Event()

                def toggle() -> None:
                    # Flip pause/resume as fast as the loop allows; if either
                    # path raced with the run loop the transfer would fail.
                    while not stop.is_set():
                        receiver_session = shared.get("receiver_session")
                        if (
                            receiver_session is not None
                            and receiver_session.inbound.transfer_id is not None
                        ):
                            receiver_session.request_pause()
                            receiver_session.request_resume()
                        time.sleep(0.001)

                toggler = threading.Thread(target=toggle)
                toggler.start()
                session.run(timeout=90)
                stop.set()
                toggler.join(timeout=10)
                thread.join(timeout=90)

                self.assertEqual(errors, {})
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

    def test_cancel_from_another_thread_stops_the_transfer(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.bin"
            target = root / "target.bin"
            source.write_bytes(bytes(range(256)) * 4096)  # 1 MiB, slow enough
            config_ = config()
            opts = options()
            receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            receiver_socket.bind(("127.0.0.1", 0))
            sender_socket.bind(("127.0.0.1", 0))
            receiver = Connection(receiver_socket)
            sender = Connection(sender_socket)
            errors: dict[str, BaseException] = {}

            def receive_side() -> None:
                try:
                    receiver.accept(options=opts, retries=60, timeout=0.05)
                    receive_file(receiver, target, config_, "sr", "reno")
                except BaseException as error:  # noqa: BLE001
                    errors["receiver"] = error

            thread = threading.Thread(target=receive_side)
            thread.start()
            try:
                sender.connect(
                    receiver_socket.getsockname(), options=opts, retries=60, timeout=0.05
                )
                session = TransferSession(sender, config_, "sr", "reno")
                session.send_file(source)

                def cancel_soon() -> None:
                    time.sleep(0.05)
                    session.peer_paused = True
                    session.cancel("integration test")

                canceller = threading.Thread(target=cancel_soon)
                canceller.start()
                with self.assertRaises(TransferError):
                    session.run(timeout=30)
                canceller.join(timeout=10)
                thread.join(timeout=30)

                self.assertFalse(thread.is_alive())
                self.assertIn("receiver", errors)
                self.assertFalse(target.exists())
            finally:
                sender_socket.close()
                receiver_socket.close()
                if thread.is_alive():
                    receiver_socket.close()
                    thread.join(timeout=1)


if __name__ == "__main__":
    unittest.main()
