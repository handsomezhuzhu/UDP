import socket
import threading
import unittest

from rudp.arq.stop_and_wait import StopAndWaitReceiver, StopAndWaitSender
from rudp.connection import Connection


class StopAndWaitIntegrationTests(unittest.TestCase):
    def test_data_is_delivered_in_order_and_acknowledged(self) -> None:
        receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver_socket.bind(("127.0.0.1", 0))
        sender_socket.bind(("127.0.0.1", 0))
        receiver_connection = Connection(
            receiver_socket,
            peer=sender_socket.getsockname(),
            connection_id=88,
            send_next=20,
            receive_next=100,
        )
        sender_connection = Connection(
            sender_socket,
            peer=receiver_socket.getsockname(),
            connection_id=88,
            send_next=100,
            receive_next=20,
        )
        receiver = StopAndWaitReceiver(receiver_connection)
        sender = StopAndWaitSender(sender_connection, rto=0.1)
        received: list[bytes | None] = []

        def receive() -> None:
            received.append(receiver.receive_once(timeout=1.0))

        thread = threading.Thread(target=receive)
        thread.start()
        try:
            sender.send(b"reliable UDP payload")
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(received, [b"reliable UDP payload"])
            self.assertEqual(receiver.delivered, [b"reliable UDP payload"])
            self.assertEqual(sender.retransmissions, 0)
        finally:
            sender_socket.close()
            receiver_socket.close()


if __name__ == "__main__":
    unittest.main()
