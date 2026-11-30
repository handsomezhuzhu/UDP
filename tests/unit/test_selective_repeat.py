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


if __name__ == "__main__":
    unittest.main()
