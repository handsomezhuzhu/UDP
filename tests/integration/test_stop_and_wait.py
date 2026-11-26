import socket
import threading
import unittest

from rudp.arq.stop_and_wait import StopAndWaitReceiver, StopAndWaitSender
from rudp.config import FaultInjectionConfig
from rudp.connection import Connection
from rudp.fault_injector import FaultInjector


class DropFirstAckInjector(FaultInjector):
    def __init__(self) -> None:
        super().__init__(FaultInjectionConfig(enabled=False))
        self.dropped_first_ack = False

    def transmit(self, sock, datagram, peer, *, is_ack):
        if is_ack and not self.dropped_first_ack:
            self.dropped_first_ack = True
            return 0
        return super().transmit(sock, datagram, peer, is_ack=is_ack)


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

    def test_lost_ack_causes_retransmission_without_duplicate_delivery(self) -> None:
        receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver_socket.bind(("127.0.0.1", 0))
        sender_socket.bind(("127.0.0.1", 0))
        receiver_connection = Connection(
            receiver_socket,
            peer=sender_socket.getsockname(),
            connection_id=89,
            send_next=20,
            receive_next=100,
            fault_injector=DropFirstAckInjector(),
        )
        sender_connection = Connection(
            sender_socket,
            peer=receiver_socket.getsockname(),
            connection_id=89,
            send_next=100,
            receive_next=20,
        )
        receiver = StopAndWaitReceiver(receiver_connection)
        sender = StopAndWaitSender(sender_connection, rto=0.05, max_retries=5)
        received: list[bytes | None] = []

        def receive() -> None:
            received.append(receiver.receive_once(timeout=1.0))
            # Process the retransmitted duplicate and send its ACK again.
            receiver.receive_once(timeout=1.0)

        thread = threading.Thread(target=receive)
        thread.start()
        try:
            sender.send(b"ACK loss must be recoverable")
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(received, [b"ACK loss must be recoverable"])
            self.assertEqual(receiver.delivered, [b"ACK loss must be recoverable"])
            self.assertEqual(sender.retransmissions, 1)
        finally:
            sender_socket.close()
            receiver_socket.close()


if __name__ == "__main__":
    unittest.main()
