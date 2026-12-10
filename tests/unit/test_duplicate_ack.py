import socket
import tempfile
import unittest
from pathlib import Path

from rudp.connection import Connection
from rudp.congestion_control import CongestionState
from rudp.constants import FLAG_ACK, FLAG_DATA
from rudp.file_transfer import TransferSession
from rudp.config import Config, CongestionConfig, FaultInjectionConfig, TimerConfig, TransportConfig
from rudp.packet import Packet


def make_config(algorithm: str = "reno") -> Config:
    return Config(
        transport=TransportConfig(
            max_payload=512,
            receive_buffer_bytes=65536,
            window_packets=8,
            max_retransmissions=20,
            idle_timeout_ms=10000,
        ),
        timer=TimerConfig(
            initial_rto_ms=200,
            min_rto_ms=100,
            max_rto_ms=1000,
            ack_delay_ms=0,
            time_wait_ms=0,
            linger_ms=0,
        ),
        congestion=CongestionConfig(
            initial_cwnd_packets=8,
            initial_ssthresh_packets=32,
            algorithm=algorithm,
        ),
        fault_injection=FaultInjectionConfig(enabled=False),
    )


class DuplicateAckCountingTests(unittest.TestCase):
    """A SACK-only ACK must still count as a duplicate ACK (RFC 5681)."""

    def _session(self, algorithm: str = "reno"):
        peer = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        peer.bind(("127.0.0.1", 0))
        own = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        own.bind(("127.0.0.1", 0))
        self.addCleanup(peer.close)
        self.addCleanup(own.close)
        connection = Connection(
            own,
            peer=peer.getsockname(),
            connection_id=91,
            send_next=10,
            receive_next=20,
        )
        session = TransferSession(connection, make_config(algorithm), "sr", algorithm)
        peer.settimeout(0.0)
        return session, peer

    def _fill_window(self, session: TransferSession) -> list[Packet]:
        session.sender.queue(b"a" * 100)
        session.sender.queue(b"b" * 100)
        session.sender.queue(b"c" * 100)
        session.sender.queue(b"d" * 100)
        return session.sender.poll_new_packets(0.0)

    def test_sack_progress_does_not_reset_the_duplicate_counter(self) -> None:
        session, _ = self._session()
        self._fill_window(session)
        # Base is seq 10. Three ACKs that keep ack_number at 10 but report
        # newly SACKed data at 11, 12, 13.
        for bit in range(3):
            ack = Packet(
                flags=FLAG_ACK,
                connection_id=91,
                sequence_number=1,
                ack_number=10,
                sack_bitmap=1 << bit,
                receive_window=65536,
            )
            session._on_ack(ack, 0.1 + bit * 0.01)

        self.assertEqual(session.duplicate_acks, 3)
        self.assertEqual(session.fast_retransmitted_for, 10)
        self.assertEqual(session.controller.state, CongestionState.FAST_RECOVERY)

        session._on_ack(Packet(FLAG_ACK, 91, 1, 14, receive_window=65536), 0.2)
        self.assertEqual(session.controller.state, CongestionState.CONGESTION_AVOIDANCE)

    def test_cumulative_progress_clears_the_counter(self) -> None:
        session, _ = self._session()
        self._fill_window(session)
        session._on_ack(
            Packet(FLAG_ACK, 91, 1, 10, receive_window=65536), 0.1
        )
        session._on_ack(
            Packet(FLAG_ACK, 91, 1, 10, receive_window=65536), 0.11
        )
        self.assertEqual(session.duplicate_acks, 2)

        session._on_ack(
            Packet(FLAG_ACK, 91, 1, 11, receive_window=65536), 0.12
        )
        self.assertEqual(session.duplicate_acks, 0)

    def test_three_duplicates_trigger_one_fast_retransmit(self) -> None:
        session, _ = self._session("tahoe")
        self._fill_window(session)
        for index in range(5):
            session._on_ack(
                Packet(
                    flags=FLAG_ACK,
                    connection_id=91,
                    sequence_number=1,
                    ack_number=10,
                    receive_window=65536,
                ),
                0.1 + index * 0.01,
            )

        # The extra duplicates after the retransmit must not trigger again.
        self.assertEqual(session.duplicate_acks, 5)
        # Only the third duplicate armed the retransmit; the counter keeps
        # rising but (ack_number) is remembered so it cannot fire twice.
        self.assertEqual(session.fast_retransmitted_for, 10)


    def test_piggybacked_ack_does_not_trigger_fast_retransmit(self) -> None:
        session, _ = self._session()
        self._fill_window(session)
        for sequence in range(20, 25):
            session._on_ack(Packet(FLAG_ACK | FLAG_DATA, 91, sequence, 10,
                                   receive_window=65536, payload=b"reverse DATA"), 0.1)
        self.assertIsNone(session.fast_retransmitted_for)
        self.assertEqual(session.duplicate_acks, 0)

    def test_window_updates_do_not_trigger_fast_retransmit(self) -> None:
        session, _ = self._session()
        self._fill_window(session)
        for window in (60000, 61000, 62000):
            session._on_ack(Packet(FLAG_ACK, 91, 1, 10, receive_window=window), 0.1)
        self.assertEqual(session.duplicate_acks, 0)
        self.assertIsNone(session.fast_retransmitted_for)

    def test_duplicate_acks_do_not_retry_an_already_retransmitted_base(self) -> None:
        session, _ = self._session()
        self._fill_window(session)
        session.sender.timeout_packets(1.0, 0.2)
        for _ in range(3):
            session._on_ack(Packet(FLAG_ACK, 91, 1, 10, receive_window=65536), 1.1)
        self.assertEqual(session.sender.outstanding[10].retransmission_count, 1)
        self.assertIsNone(session.fast_retransmitted_for)

    def test_no_duplicate_counting_without_outstanding_data(self) -> None:
        """A stale ACK with an empty window must not trigger a retransmit.

        Every ACK carries ack_number == send_base once the window drains, so
        counting them would make the sender retransmit data that is already
        acknowledged.
        """

        session, _ = self._session()
        # Nothing queued and nothing outstanding.
        self.assertEqual(session.sender.outstanding, {})
        for _ in range(3):
            session._on_ack(
                Packet(FLAG_ACK, 91, 1, 10, receive_window=65536), 0.1
            )

        self.assertEqual(session.duplicate_acks, 0)
        self.assertIsNone(session.fast_retransmitted_for)


if __name__ == "__main__":
    unittest.main()
