import unittest

from rudp.constants import FLAG_ACK, FLAG_DATA, HEADER_SIZE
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


if __name__ == "__main__":
    unittest.main()
