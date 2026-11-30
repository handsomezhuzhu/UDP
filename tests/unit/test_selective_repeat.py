import unittest

from rudp.arq.selective_repeat import SelectiveRepeatReceiver, SelectiveRepeatSender
from rudp.constants import FLAG_ACK, FLAG_DATA
from rudp.packet import Packet


class SelectiveRepeatTests(unittest.TestCase):
    def test_receiver_caches_out_of_order_data(self) -> None:
        receiver = SelectiveRepeatReceiver(initial_sequence=10, window_packets=4)
        packet_11 = Packet(FLAG_DATA, 1, 11, 0, payload=b"b")
        packet_10 = Packet(FLAG_DATA, 1, 10, 0, payload=b"a")

        self.assertEqual(receiver.receive(packet_11), [])
        self.assertEqual(receiver.sack_bitmap() & 1, 1)
        self.assertEqual(receiver.receive(packet_10), [b"a", b"b"])
        self.assertEqual(receiver.receive_next, 12)

    def test_sender_selectively_acknowledges_sack_data(self) -> None:
        sender = SelectiveRepeatSender(connection_id=1, initial_sequence=10, window_packets=4, max_payload=1)
        sender.queue(b"abcd")
        sender.poll_new_packets(now=1.0)

        acknowledged = sender.on_ack(10, sack_bitmap=(1 << 0), now=1.1)

        self.assertEqual(acknowledged, [11])
        self.assertIn(10, sender.outstanding)
        self.assertTrue(sender.outstanding[11].acknowledged)

    def test_sender_retransmits_only_the_expired_segment(self) -> None:
        sender = SelectiveRepeatSender(connection_id=1, initial_sequence=10, window_packets=3, max_payload=1)
        sender.queue(b"abc")
        sender.poll_new_packets(now=1.0)
        sender.on_ack(10, sack_bitmap=(1 << 0), now=1.1)

        packets = sender.timeout_packets(now=2.0, rto=1.0)

        self.assertEqual([packet.sequence_number for packet in packets], [10, 12])
        self.assertEqual(sender.retransmissions, 2)

    def test_receiver_tracks_buffered_bytes(self) -> None:
        receiver = SelectiveRepeatReceiver(initial_sequence=10, window_packets=4)
        packet_11 = Packet(FLAG_DATA, 1, 11, 0, payload=b"xx")

        self.assertEqual(receiver.receive(packet_11), [])
        self.assertEqual(receiver.buffered_bytes, 2)
        self.assertEqual(receiver.receive(packet_11), [])
        self.assertEqual(receiver.buffered_bytes, 2)
        self.assertEqual(receiver.receive(Packet(FLAG_DATA, 1, 10, 0, payload=b"a")), [b"a", b"xx"])
        self.assertEqual(receiver.buffered_bytes, 0)

    def test_fast_retransmit_uses_the_earliest_gap(self) -> None:
        sender = SelectiveRepeatSender(connection_id=1, initial_sequence=10, window_packets=4, max_payload=1)
        sender.queue(b"abcd")
        sender.poll_new_packets(now=1.0)
        sender.on_ack(10, sack_bitmap=(1 << 0) | (1 << 1), now=1.1)

        packets = sender.fast_retransmit(now=1.2)

        self.assertEqual([packet.sequence_number for packet in packets], [10])
        self.assertEqual(sender.retransmissions, 1)


    def test_in_flight_bytes_tracks_the_outstanding_window(self) -> None:
        """The counter must never drift from the segments it describes."""

        sender = SelectiveRepeatSender(
            connection_id=1, initial_sequence=10, window_packets=4, max_payload=100
        )
        sender.queue(b"a" * 250)

        # 250 bytes split into 100 + 100 + 50: the window of 4 takes all three.
        sender.poll_new_packets(now=1.0)
        self.assertEqual(sender.in_flight_bytes, 250)

        # A SACK-only ACK acknowledges the second segment out of order.
        sender.on_ack(10, sack_bitmap=(1 << 0), now=1.1)
        self.assertEqual(sender.in_flight_bytes, 150)

        # Cumulative progress releases the first two; the trailing 50-byte
        # segment was only SACKed implicitly and remains in flight.
        sender.on_ack(12, now=1.2)
        self.assertEqual(sender.in_flight_bytes, 50)

        # ... until the cumulative ACK reaches past it.
        sender.on_ack(13, now=1.3)
        self.assertEqual(sender.in_flight_bytes, 0)

    def test_in_flight_bytes_matches_a_recomputation(self) -> None:
        sender = SelectiveRepeatSender(
            connection_id=1, initial_sequence=0, window_packets=8, max_payload=64
        )
        sender.queue(b"x" * 500)
        sender.poll_new_packets(now=0.0)
        sender.on_ack(0, sack_bitmap=0b1010, now=0.1)
        sender.poll_new_packets(now=0.2)
        sender.on_ack(1, sack_bitmap=0b1, now=0.3)

        recomputed = sum(
            len(segment.packet.payload)
            for segment in sender.outstanding.values()
            if not segment.acknowledged
        )
        self.assertEqual(sender.in_flight_bytes, recomputed)

if __name__ == "__main__":
    unittest.main()
