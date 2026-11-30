import socket
import time
import unittest

from rudp.config import FaultInjectionConfig
from rudp.fault_injector import FaultInjector


class FaultInjectorTests(unittest.TestCase):
    def test_disabled_injector_sends_one_datagram(self) -> None:
        injector = FaultInjector(FaultInjectionConfig(enabled=False))
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver.bind(("127.0.0.1", 0))
        try:
            count = injector.transmit(sender, b"packet", receiver.getsockname(), is_ack=False)
            receiver.settimeout(1)
            self.assertEqual(count, 1)
            self.assertEqual(receiver.recvfrom(100)[0], b"packet")
        finally:
            sender.close()
            receiver.close()

    def test_full_drop_rate_drops_without_sending(self) -> None:
        injector = FaultInjector(
            FaultInjectionConfig(enabled=True, drop_rate=1.0)
        )
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver.bind(("127.0.0.1", 0))
        try:
            count = injector.transmit(sender, b"packet", receiver.getsockname(), is_ack=False)
            self.assertEqual(count, 0)
            self.assertEqual(injector.dropped_packets, 1)
        finally:
            sender.close()
            receiver.close()

    def test_reorder_holds_one_datagram_and_releases_it_after_the_next(self) -> None:
        injector = FaultInjector(
            FaultInjectionConfig(enabled=True, reorder_rate=1.0)
        )
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver.bind(("127.0.0.1", 0))
        receiver.settimeout(1)
        try:
            self.assertEqual(
                injector.transmit(sender, b"first", receiver.getsockname(), is_ack=False),
                0,
            )
            self.assertEqual(
                injector.transmit(sender, b"second", receiver.getsockname(), is_ack=False),
                2,
            )
            self.assertEqual(receiver.recvfrom(100)[0], b"second")
            self.assertEqual(receiver.recvfrom(100)[0], b"first")
            self.assertEqual(injector.held_packets, 1)
            self.assertEqual(injector.reordered_packets, 1)
        finally:
            sender.close()
            receiver.close()


    def test_jitter_adds_a_bounded_random_delay(self) -> None:
        """Jitter must stay within [delay, delay + jitter] and be counted."""

        injector = FaultInjector(
            FaultInjectionConfig(enabled=True, seed=5, delay_ms=10, jitter_ms=20)
        )
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver.bind(("127.0.0.1", 0))
        try:
            started = time.monotonic()
            injector.transmit(sender, b"packet", receiver.getsockname(), is_ack=False)
            elapsed_ms = (time.monotonic() - started) * 1000

            self.assertGreaterEqual(elapsed_ms, 9.0)
            self.assertLess(elapsed_ms, 10 + 20 + 100)
            self.assertEqual(injector.delayed_packets, 1)
        finally:
            sender.close()
            receiver.close()

    def test_zero_jitter_keeps_the_delay_deterministic(self) -> None:
        injector = FaultInjector(
            FaultInjectionConfig(enabled=True, seed=5, delay_ms=0, jitter_ms=0)
        )
        receiver = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        sender = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
        receiver.bind(("127.0.0.1", 0))
        try:
            injector.transmit(sender, b"packet", receiver.getsockname(), is_ack=False)
            self.assertEqual(injector.delayed_packets, 0)
        finally:
            sender.close()
            receiver.close()


if __name__ == "__main__":
    unittest.main()
