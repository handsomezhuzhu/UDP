import unittest

from rudp.constants import FLAG_ACK, FLAG_DATA, HEADER_SIZE, WIRE_MAX_PAYLOAD
from rudp.packet import Packet, PacketError, decode, encode


class PacketTests(unittest.TestCase):
    def make_packet(self) -> Packet:
        return Packet(
            flags=FLAG_ACK | FLAG_DATA,
            connection_id=7,
            sequence_number=12,
            ack_number=33,
            sack_bitmap=0b101,
            receive_window=65536,
            payload=b"course-networking",
            timestamp=123456,
        )

    def test_header_has_fixed_size(self) -> None:
        self.assertEqual(HEADER_SIZE, 44)

    def test_encode_decode_round_trip(self) -> None:
        packet = self.make_packet()
        encoded = encode(packet)

        self.assertEqual(len(encoded), HEADER_SIZE + len(packet.payload))
        self.assertEqual(decode(encoded), packet)

    def test_checksum_rejects_corruption(self) -> None:
        encoded = bytearray(encode(self.make_packet()))
        encoded[-1] ^= 0x01

        with self.assertRaisesRegex(PacketError, "checksum"):
            decode(bytes(encoded))

    def test_length_mismatch_is_rejected(self) -> None:
        encoded = encode(self.make_packet())

        with self.assertRaises(PacketError):
            decode(encoded[:-1])

    def test_oversized_payload_is_rejected(self) -> None:
        packet = self.make_packet()

        with self.assertRaises(PacketError):
            encode(packet, max_payload=4)

    def test_default_limit_is_the_wire_limit_not_the_recommendation(self) -> None:
        """The codec must accept anything a UDP datagram can carry.

        Defaulting to the recommended 1200 bytes made a configured
        max_payload above that unreachable: encode() rejected the packet the
        transport layer had just been told to build.
        """

        payload = b"x" * 9000
        packet = Packet(
            flags=FLAG_DATA,
            connection_id=1,
            sequence_number=2,
            ack_number=3,
            payload=payload,
        )

        encoded = encode(packet)

        self.assertEqual(decode(encoded).payload, payload)

    def test_a_payload_larger_than_a_udp_datagram_is_rejected(self) -> None:
        packet = Packet(
            flags=FLAG_DATA,
            connection_id=1,
            sequence_number=2,
            ack_number=3,
            payload=b"x" * (WIRE_MAX_PAYLOAD + 1),
        )

        with self.assertRaises(PacketError):
            encode(packet)


if __name__ == "__main__":
    unittest.main()
