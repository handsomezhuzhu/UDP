import hashlib
from pathlib import Path
import socket
import tempfile
import threading
import unittest

from rudp.config import (
    Config,
    CongestionConfig,
    FaultInjectionConfig,
    TimerConfig,
    TransportConfig,
)
from rudp.connection import Connection
from rudp.constants import SEQUENCE_MODULUS
from rudp.file_transfer import TransferSession, receive_file, send_file
from rudp.options import NegotiatedOptions


def config() -> Config:
    return Config(
        transport=TransportConfig(
            max_payload=256,
            receive_buffer_bytes=8192,
            window_packets=8,
            max_retransmissions=40,
            idle_timeout_ms=20000,
        ),
        timer=TimerConfig(
            initial_rto_ms=120,
            min_rto_ms=60,
            max_rto_ms=1200,
            ack_delay_ms=0,
            time_wait_ms=100,
            linger_ms=150,
        ),
        congestion=CongestionConfig(
            initial_cwnd_packets=8,
            initial_ssthresh_packets=24,
            algorithm="reno",
        ),
        fault_injection=FaultInjectionConfig(),
    )


def options() -> NegotiatedOptions:
    return NegotiatedOptions(
        max_payload=256,
        receive_buffer_bytes=8192,
        arq_mode=2,
        cc_mode=2,
        sack_bits=32,
        window_packets=8,
    )


class SequenceWraparoundTests(unittest.TestCase):
    """Drive a real connection across the 2^32 sequence boundary.

    The unit tests cover add/distance/before on paper. This one makes the
    *protocol* wrap: both endpoints start with a send_next just below 2^32,
    so every DATA, ACK and comparison crosses zero. A single place that used
    plain integer comparison instead of the modular helpers would show up
    here as a stalled transfer or a corrupt file.
    """

    def _transfer_starting_at(self, near: int, size: int) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.bin"
            target = root / "target.bin"
            source.write_bytes(bytes(range(256)) * (size // 256 + 1))
            source.write_bytes(source.read_bytes()[:size])
            config_ = config()
            opts = options()
            receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            receiver_socket.bind(("127.0.0.1", 0))
            sender_socket.bind(("127.0.0.1", 0))
            receiver = Connection(receiver_socket)
            sender = Connection(sender_socket)
            errors: list[BaseException] = []
            sent_sequences: list[int] = []

            def receive_side() -> None:
                try:
                    receiver.accept(options=opts, retries=60, timeout=0.05)
                    # Rewind both directions to just below the wrap point.
                    receiver.send_next = near
                    receiver.receive_next = (near + 7) % SEQUENCE_MODULUS
                    receive_file(receiver, target, config_, "sr", "reno")
                except BaseException as error:  # noqa: BLE001
                    errors.append(error)

            thread = threading.Thread(target=receive_side)
            thread.start()
            try:
                sender.connect(
                    receiver_socket.getsockname(), options=opts, retries=60, timeout=0.05
                )
                sender.send_next = (near + 7) % SEQUENCE_MODULUS
                sender.receive_next = near
                session = TransferSession(sender, config_, "sr", "reno")
                session.send_file(source)
                # Wrap-counting on the real socket traffic: the sender's own
                # sequence space must be observed crossing zero, not assumed.
                transmit = session._transmit

                def record(packet):
                    sent_sequences.append(packet.sequence_number)
                    return transmit(packet)

                session._transmit = record  # type: ignore[method-assign]
                session.run(timeout=60)
                thread.join(timeout=60)

                self.assertEqual(errors, [])
                self.assertFalse(thread.is_alive(), "receiver stalled at the wrap")
                self.assertEqual(
                    hashlib.sha256(source.read_bytes()).digest(),
                    hashlib.sha256(target.read_bytes()).digest(),
                )
                # The run must actually have crossed zero, otherwise this test
                # would silently prove nothing.
                self.assertGreater(len(sent_sequences), 120)
                self.assertTrue(
                    any(seq > SEQUENCE_MODULUS - 4096 for seq in sent_sequences),
                    "no sequence near 2^32 was used",
                )
                self.assertTrue(
                    any(seq < 4096 for seq in sent_sequences),
                    "no sequence after the wrap was used",
                )
                # Sequence numbers must be strictly increasing modulo 2^32.
                from rudp.sequence import add

                for previous, current in zip(sent_sequences, sent_sequences[1:]):
                    self.assertEqual(add(previous), current)
            finally:
                sender_socket.close()
                receiver_socket.close()
                if thread.is_alive():
                    receiver_socket.close()
                    thread.join(timeout=1)

    def test_transfer_crossing_the_boundary(self) -> None:
        # ~200 segments of 256 bytes, starting 100 below the wrap point.
        self._transfer_starting_at(SEQUENCE_MODULUS - 100, 51200)


class AckWraparoundTests(unittest.TestCase):
    def test_cumulative_ack_before_the_wrap_is_not_treated_as_old(self) -> None:
        """ack_number below send_base across zero must still advance."""

        from rudp.arq.selective_repeat import SelectiveRepeatSender

        sender = SelectiveRepeatSender(
            connection_id=1,
            initial_sequence=SEQUENCE_MODULUS - 2,
            window_packets=4,
            max_payload=4,
        )
        sender.queue(b"abcdefghijklmnop")
        packets = sender.poll_new_packets(0.0)

        self.assertEqual(
            [p.sequence_number for p in packets],
            [SEQUENCE_MODULUS - 2, SEQUENCE_MODULUS - 1, 0, 1],
        )

        # Acknowledge the two below zero and the two above it.
        acknowledged = sender.on_ack(2)

        self.assertEqual(
            acknowledged,
            [SEQUENCE_MODULUS - 2, SEQUENCE_MODULUS - 1, 0, 1],
        )
        self.assertEqual(sender.send_base, 2)
        self.assertEqual(sender.outstanding, {})


if __name__ == "__main__":
    unittest.main()
