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
from rudp.file_transfer import receive_file, send_file
from rudp.options import NegotiatedOptions


def options(payload: int, buffer: int, mode: str = "gbn") -> NegotiatedOptions:
    return NegotiatedOptions(
        max_payload=payload,
        receive_buffer_bytes=buffer,
        arq_mode={"stop": 0, "gbn": 1, "sr": 2}[mode],
        cc_mode=0,
        sack_bits=32 if mode == "sr" else 0,
        window_packets=8,
    )


def config(payload: int, buffer: int, consumer_delay_ms: int) -> Config:
    return Config(
        transport=TransportConfig(
            max_payload=payload,
            receive_buffer_bytes=buffer,
            window_packets=8,
            max_retransmissions=40,
            idle_timeout_ms=8000,
            consumer_delay_ms=consumer_delay_ms,
        ),
        timer=TimerConfig(
            initial_rto_ms=150,
            min_rto_ms=75,
            max_rto_ms=600,
            ack_delay_ms=0,
            time_wait_ms=50,
            linger_ms=200,
        ),
        congestion=CongestionConfig(
            initial_cwnd_packets=4,
            initial_ssthresh_packets=16,
            algorithm="none",
        ),
        fault_injection=FaultInjectionConfig(),
    )


class TinyBufferProgressTests(unittest.TestCase):
    """A buffer that holds barely one record must not deadlock.

    These sizes used to fail with 'transfer idle timeout'. The receiver could
    only advertise a window smaller than the next record, which blocked the
    sender; the window-update threshold (two MSS) could never be reached in a
    buffer that small, and the retransmission probe only armed for a *zero*
    window. Nothing could wake the sender up.
    """

    def _run(self, payload: int, buffer: int, size: int, delay_ms: int) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.bin"
            target = root / "target.bin"
            source.write_bytes(bytes(range(256)) * (size // 256 + 1))
            source.write_bytes(source.read_bytes()[:size])
            config_ = config(payload, buffer, delay_ms)
            opts = options(payload, buffer)
            receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            receiver_socket.bind(("127.0.0.1", 0))
            sender_socket.bind(("127.0.0.1", 0))
            receiver = Connection(receiver_socket)
            sender = Connection(sender_socket)
            errors: list[BaseException] = []
            started = time.monotonic()

            def receive_side() -> None:
                try:
                    receiver.accept(options=opts, retries=60, timeout=0.05)
                    receive_file(receiver, target, config_, "gbn", "none")
                except BaseException as error:  # noqa: BLE001
                    errors.append(error)

            thread = threading.Thread(target=receive_side)
            thread.start()
            try:
                sender.connect(
                    receiver_socket.getsockname(), options=opts, retries=60, timeout=0.05
                )
                send_file(sender, source, config_, "gbn", "none")
                thread.join(timeout=30)
                elapsed = time.monotonic() - started
                self.assertEqual(errors, [])
                self.assertFalse(thread.is_alive())
                self.assertEqual(
                    hashlib.sha256(source.read_bytes()).digest(),
                    hashlib.sha256(target.read_bytes()).digest(),
                )
                # The idle timeout is 8 s; a working transfer takes well under.
                self.assertLess(elapsed, 6.0, "transfer stalled on a tiny window")
            finally:
                sender_socket.close()
                receiver_socket.close()
                if thread.is_alive():
                    receiver_socket.close()
                    thread.join(timeout=1)

    def test_buffer_equal_to_one_segment(self) -> None:
        self._run(payload=512, buffer=512, size=4096, delay_ms=20)

    def test_buffer_equal_to_one_segment_with_small_payload(self) -> None:
        self._run(payload=256, buffer=256, size=16384, delay_ms=5)

    def test_single_byte_file_with_minimal_buffer(self) -> None:
        self._run(payload=128, buffer=128, size=1, delay_ms=20)


if __name__ == "__main__":
    unittest.main()
