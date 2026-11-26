import socket
import threading
import unittest

from rudp.connection import Connection, ConnectionState


class ConnectionIntegrationTests(unittest.TestCase):
    def test_three_way_handshake_uses_real_udp(self) -> None:
        receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver_socket.bind(("127.0.0.1", 0))
        sender_socket.bind(("127.0.0.1", 0))
        receiver = Connection(receiver_socket)
        sender = Connection(sender_socket)
        errors: list[BaseException] = []

        def accept() -> None:
            try:
                receiver.accept(retries=10, timeout=0.1)
            except BaseException as error:
                errors.append(error)

        thread = threading.Thread(target=accept)
        thread.start()
        try:
            sender.connect(receiver_socket.getsockname(), retries=10, timeout=0.1)
            thread.join(timeout=2)
            self.assertFalse(thread.is_alive())
            self.assertEqual(errors, [])
            self.assertEqual(sender.state, ConnectionState.ESTABLISHED)
            self.assertEqual(receiver.state, ConnectionState.ESTABLISHED)
            self.assertEqual(sender.peer, receiver_socket.getsockname())
        finally:
            sender.close()
            receiver_socket.close()
            if thread.is_alive():
                receiver_socket.close()
                thread.join(timeout=1)


if __name__ == "__main__":
    unittest.main()
