import socket
import tempfile
import threading
import time
import unittest
from pathlib import Path

from rudp.config import Config, CongestionConfig, FaultInjectionConfig, TimerConfig, TransportConfig
from rudp.connection import Connection
from rudp.constants import FLAG_RST
from rudp.fault_injector import FaultInjector
from rudp.file_transfer import receive_file, send_file
from rudp.options import NegotiatedOptions
from rudp.packet import decode


def config() -> Config:
    return Config(
        transport=TransportConfig(
            max_payload=512,
            receive_buffer_bytes=16384,
            window_packets=4,
            max_retransmissions=2,
            idle_timeout_ms=60000,
        ),
        timer=TimerConfig(
            initial_rto_ms=120,
            min_rto_ms=60,
            max_rto_ms=1000,
            ack_delay_ms=0,
            time_wait_ms=200,
            linger_ms=200,
        ),
        congestion=CongestionConfig(
            initial_cwnd_packets=2,
            initial_ssthresh_packets=8,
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
        window_packets=4,
    )


class DropDataKeepControl(FaultInjector):
    """Drop all DATA but let ACKs and RST through.

    This models "the data path is dead but signalling still works", which is
    exactly the situation where the sender's decision to give up must reach
    the peer: otherwise the receiver waits out its whole idle timeout.
    """

    def transmit(self, sock, datagram, peer, *, is_ack):
        if is_ack:
            return super().transmit(sock, datagram, peer, is_ack=is_ack)
        if decode(datagram).flags & FLAG_RST:
            return super().transmit(sock, datagram, peer, is_ack=is_ack)
        return 0


class RetransmissionLimitTests(unittest.TestCase):
    def test_limit_reaches_the_peer_as_a_reset(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.bin"
            target = root / "target.bin"
            source.write_bytes(b"x" * 65536)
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
            started = time.monotonic()
            try:
                sender.connect(
                    receiver_socket.getsockname(), options=opts, retries=60, timeout=0.05
                )
                sender.fault_injector = DropDataKeepControl(config_.fault_injection)
                with self.assertRaises(Exception) as caught:
                    send_file(sender, source, config_, "sr", "reno")
                thread.join(timeout=30)
                elapsed = time.monotonic() - started

                self.assertIn("retransmission", str(caught.exception).lower())
                self.assertFalse(thread.is_alive(), "receiver kept waiting")
                self.assertIn("receiver", errors)
                # The receiver must learn *why*, not just time out.
                self.assertIn("reset", str(errors["receiver"]).lower())
                self.assertIn("retransmission", str(errors["receiver"]).lower())
                # The idle timeout is 60 s, so any prompt failure is the point.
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
