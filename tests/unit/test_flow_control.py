import unittest

from rudp.flow_control import ReceiveWindow


class ReceiveWindowTests(unittest.TestCase):
    def test_advertised_window_decreases_and_recovers(self) -> None:
        window = ReceiveWindow(1000)

        self.assertTrue(window.reserve(400))
        self.assertEqual(window.advertised_window, 600)
        window.consume(400)
        self.assertEqual(window.advertised_window, 1000)

    def test_reserve_rejects_data_beyond_capacity(self) -> None:
        window = ReceiveWindow(100)

        self.assertTrue(window.reserve(80))
        self.assertFalse(window.reserve(30))
        # A rejected reservation must not change the accounting.
        self.assertEqual(window.buffered_bytes, 80)

    def test_force_reserve_accounts_for_overflow(self) -> None:
        """An overshooting sender must not desynchronise the bookkeeping."""

        window = ReceiveWindow(100)
        self.assertTrue(window.reserve(80))

        self.assertFalse(window.reserve(50))
        window.force_reserve(50)

        self.assertEqual(window.buffered_bytes, 130)
        self.assertEqual(window.advertised_window, 0)

    def test_consume_rejects_more_than_buffered(self) -> None:
        window = ReceiveWindow(100)
        window.reserve(40)
        with self.assertRaises(ValueError):
            window.consume(41)

    def test_zero_capacity_is_rejected(self) -> None:
        with self.assertRaises(ValueError):
            ReceiveWindow(0)


if __name__ == "__main__":
    unittest.main()
