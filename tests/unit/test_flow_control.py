import unittest

from rudp.flow_control import ReceiveWindow


class ReceiveWindowTests(unittest.TestCase):
    def test_advertised_window_decreases_and_recovers(self) -> None:
        window = ReceiveWindow(10)

        self.assertTrue(window.reserve(6))
        self.assertEqual(window.advertised_window, 4)
        window.consume(6)
        self.assertEqual(window.advertised_window, 10)

    def test_reserve_rejects_data_beyond_capacity(self) -> None:
        window = ReceiveWindow(10)

        self.assertFalse(window.reserve(11))
        self.assertEqual(window.buffered_bytes, 0)


if __name__ == "__main__":
    unittest.main()
