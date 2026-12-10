import hashlib
from pathlib import Path
import socket
import tempfile
import threading
import unittest

from rudp.config import Config, CongestionConfig, FaultInjectionConfig, TimerConfig, TransportConfig
from rudp.connection import Connection, ConnectionState
from rudp.file_transfer import receive_file, send_file
from rudp.options import NegotiatedOptions


def config() -> Config:
    return Config(
        transport=TransportConfig(
            max_payload=512,
            receive_buffer_bytes=32768,
            window_packets=8,
            max_retransmissions=40,
            idle_timeout_ms=20000,
        ),
        timer=TimerConfig(
            initial_rto_ms=200,
            min_rto_ms=100,
            max_rto_ms=2000,
            ack_delay_ms=0,
            time_wait_ms=100,
            linger_ms=150,
        ),
        congestion=CongestionConfig(
            initial_cwnd_packets=6,
            initial_ssthresh_packets=24,
            algorithm="reno",
        ),
        fault_injection=FaultInjectionConfig(),
    )


def options() -> NegotiatedOptions:
    return NegotiatedOptions(
        max_payload=512,
        receive_buffer_bytes=32768,
        arq_mode=2,
        cc_mode=2,
        sack_bits=32,
        window_packets=8,
    )


class ListenerReuseTests(unittest.TestCase):
    def test_one_listening_socket_serves_several_connections(self) -> None:
        """``accept`` must not destroy the listener between connections.

        A server that owns one bound socket has to keep it: closing it after
        the first connection makes every later handshake fail with
        ConnectionResetError on the client. ``close(close_socket=False)``
        hands ownership back to the caller.
        """

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            listener.bind(("127.0.0.1", 0))
            address = listener.getsockname()
            count = 3
            for index in range(count):
                (root / f"source-{index}.bin").write_bytes(
                    bytes([index + 1]) * (8192 + index * 3000)
                )
            config_ = config()
            opts = options()
            served: list[tuple[int, bool]] = []
            errors: list[BaseException] = []

            def serve() -> None:
                for index in range(count):
                    try:
                        connection = Connection(listener)
                        connection.accept(options=opts, retries=60, timeout=0.05)
                        target = root / f"target-{index}.bin"
                        receive_file(connection, target, config_, "sr", "reno")
                        connection.close(close_socket=False)
                        served.append(
                            (
                                index,
                                hashlib.sha256(target.read_bytes()).digest()
                                == hashlib.sha256(
                                    (root / f"source-{index}.bin").read_bytes()
                                ).digest(),
                            )
                        )
                    except BaseException as error:  # noqa: BLE001
                        errors.append(error)

            thread = threading.Thread(target=serve)
            thread.start()
            try:
                for index in range(count):
                    client = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
                    client.bind(("127.0.0.1", 0))
                    connection = Connection(client)
                    try:
                        connection.connect(address, options=opts, retries=60, timeout=0.05)
                        send_file(
                            connection,
                            root / f"source-{index}.bin",
                            config_,
                            "sr",
                            "reno",
                        )
                        connection.close(timeout=0.1, retries=10, time_wait=0.1)
                    finally:
                        client.close()
                thread.join(timeout=60)
                self.assertFalse(thread.is_alive(), "server thread did not finish")
                self.assertEqual(errors, [])
                self.assertEqual(served, [(0, True), (1, True), (2, True)])
            finally:
                listener.close()
                if thread.is_alive():
                    thread.join(timeout=1)

    def test_close_leaves_a_foreign_socket_open(self) -> None:
        """``close_socket=False`` must not touch a socket the caller owns."""

        listener = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        listener.bind(("127.0.0.1", 0))
        try:
            connection = Connection(listener)
            connection.close(close_socket=False)

            self.assertEqual(connection.state, ConnectionState.CLOSED)
            # Still usable: bind() would raise had close() released it.
            probe = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
            try:
                probe.bind(("127.0.0.1", 0))
                probe.sendto(b"ping", listener.getsockname())
                listener.settimeout(1.0)
                self.assertEqual(listener.recvfrom(64)[0], b"ping")
            finally:
                probe.close()
        finally:
            listener.close()


if __name__ == "__main__":
    unittest.main()
