import socket
import unittest

from rudp.constants import FLAG_ACK
from rudp.packet import Packet, decode, encode


class UdpSocketIntegrationTests(unittest.TestCase):
    def test_two_endpoints_exchange_a_real_udp_datagram(self) -> None:
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        try:
            receiver.bind(("127.0.0.1", 0))
            receiver.settimeout(1.0)
            receiver_address = receiver.getsockname()
            packet = Packet(
                flags=FLAG_ACK,
                connection_id=42,
                sequence_number=7,
                ack_number=9,
                payload=b"real UDP integration test",
            )

            sender.sendto(encode(packet), receiver_address)
            datagram, peer = receiver.recvfrom(2048)

            self.assertEqual(peer[0], "127.0.0.1")
            self.assertEqual(decode(datagram), packet)
        finally:
            sender.close()
            receiver.close()


if __name__ == "__main__":
    unittest.main()
