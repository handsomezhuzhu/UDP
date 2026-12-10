import unittest

from rudp.arq.go_back_n import GoBackNReceiver, GoBackNSender
from rudp.constants import FLAG_DATA
from rudp.packet import Packet


class GoBackNTests(unittest.TestCase):
    def test_window_limits_new_packets(self) -> None:
        sender = GoBackNSender(
            connection_id=1, initial_sequence=10, window_packets=2, max_payload=1
        )
        sender.queue(b"abcd")

        packets = sender.poll_new_packets(now=1.0)

        self.assertEqual([packet.sequence_number for packet in packets], [10, 11])
        self.assertEqual(sender.in_flight, 2)
        self.assertEqual(sender.pending, [b"c", b"d"])

    def test_cumulative_ack_slides_window(self) -> None:
        sender = GoBackNSender(
            connection_id=1, initial_sequence=10, window_packets=3, max_payload=1
        )
        sender.queue(b"abc")
        sender.poll_new_packets(now=1.0)

        acknowledged = sender.on_ack(12, now=1.1)

        self.assertEqual([segment.packet.sequence_number for segment in acknowledged], [10, 11])
        self.assertEqual(sender.send_base, 12)
        self.assertEqual(sender.in_flight, 1)

    def test_timeout_retransmits_all_unacknowledged_packets(self) -> None:
        sender = GoBackNSender(
            connection_id=1, initial_sequence=10, window_packets=3, max_payload=1
        )
        sender.queue(b"abc")
        sender.poll_new_packets(now=1.0)

        packets = sender.timeout_packets(now=2.0, rto=1.0)

        self.assertEqual([packet.sequence_number for packet in packets], [10, 11, 12])
        self.assertEqual(sender.retransmissions, 3)

    def test_duplicate_ack_is_counted_without_sliding(self) -> None:
        sender = GoBackNSender(
            connection_id=1, initial_sequence=10, window_packets=2, max_payload=1
        )
        sender.queue(b"ab")
        sender.poll_new_packets(now=1.0)

        sender.on_ack(10)
        sender.on_ack(10)
        sender.on_ack(10)

        self.assertEqual(sender.duplicate_ack_count, 3)
        self.assertEqual(sender.send_base, 10)

    def test_byte_budget_limits_new_packets(self) -> None:
        sender = GoBackNSender(
            connection_id=1, initial_sequence=10, window_packets=8, max_payload=100
        )
        sender.queue(b"a" * 250)

        packets = sender.poll_new_packets(now=1.0, max_bytes=200)

        self.assertEqual([len(packet.payload) for packet in packets], [100, 100])
        self.assertEqual(sender.in_flight_bytes, 200)
        self.assertEqual(sender.pending, [b"a" * 50])

    def test_fast_retransmit_resends_the_whole_window(self) -> None:
        """GBN discards out-of-order data, so the whole window is lost."""

        sender = GoBackNSender(
            connection_id=1, initial_sequence=10, window_packets=3, max_payload=1
        )
        sender.queue(b"abc")
        sender.poll_new_packets(now=1.0)

        packets = sender.fast_retransmit(now=1.1)

        self.assertEqual([packet.sequence_number for packet in packets], [10, 11, 12])
        self.assertEqual(sender.retransmissions, 3)
        self.assertEqual(sender.outstanding[10].retransmission_count, 1)
        self.assertEqual(sender.outstanding[12].retransmission_count, 1)

    def test_receiver_delivers_only_in_order(self) -> None:
        receiver = GoBackNReceiver(initial_sequence=10)
        packet_11 = Packet(FLAG_DATA, 1, 11, 0, payload=b"b")
        packet_10 = Packet(FLAG_DATA, 1, 10, 0, payload=b"a")
        packet_12 = Packet(FLAG_DATA, 1, 12, 0, payload=b"c")

        self.assertIsNone(receiver.receive(packet_11))
        self.assertEqual(receiver.out_of_order, 1)
        self.assertEqual(receiver.receive(packet_10), b"a")
        self.assertIsNone(receiver.receive(packet_12))
        self.assertEqual(receiver.out_of_order, 2)
        self.assertEqual(receiver.receive(packet_11), b"b")
        self.assertEqual(receiver.receive(packet_10), None)
        self.assertEqual(receiver.receive_next, 12)
        self.assertEqual(receiver.duplicates, 1)


if __name__ == "__main__":
    unittest.main()
