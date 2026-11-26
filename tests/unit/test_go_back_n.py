import unittest

from rudp.arq.go_back_n import GoBackNSender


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


if __name__ == "__main__":
    unittest.main()
