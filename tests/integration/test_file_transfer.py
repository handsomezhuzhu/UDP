import hashlib
from pathlib import Path
import socket
import tempfile
import threading
import unittest

from rudp.connection import Connection
from rudp.file_transfer import receive_file, send_file


class FileTransferIntegrationTests(unittest.TestCase):
    def test_file_transfer_over_udp_socket(self) -> None:
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            source = root / "source.bin"
            target = root / "received.bin"
            source.write_bytes(bytes(range(256)) * 20)

            receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            receiver_socket.bind(("127.0.0.1", 0))
            sender_socket.bind(("127.0.0.1", 0))
            receiver = Connection(receiver_socket)
            sender = Connection(sender_socket)
            errors: list[BaseException] = []

            def receive() -> None:
                try:
                    receiver.accept(retries=10, timeout=0.1)
                    receive_file(receiver, target)
                except BaseException as error:
                    errors.append(error)

            thread = threading.Thread(target=receive)
            thread.start()
            try:
                sender.connect(receiver_socket.getsockname(), retries=10, timeout=0.1)
                send_file(sender, source)
                thread.join(timeout=5)
                self.assertFalse(thread.is_alive())
                self.assertEqual(errors, [])
                self.assertEqual(
                    hashlib.sha256(source.read_bytes()).digest(),
                    hashlib.sha256(target.read_bytes()).digest(),
                )
            finally:
                sender_socket.close()
                receiver_socket.close()
                if thread.is_alive():
                    receiver_socket.close()
                    thread.join(timeout=1)


if __name__ == "__main__":
    unittest.main()
