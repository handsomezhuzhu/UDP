import unittest

from rudp.sequence import add, before, before_or_equal, distance, in_window


class SequenceTests(unittest.TestCase):
    def test_wraparound_addition(self) -> None:
        self.assertEqual(add(0xFFFFFFFF), 0)
        self.assertEqual(add(0xFFFFFFFF, 2), 1)

    def test_wraparound_order(self) -> None:
        self.assertTrue(before(0xFFFFFFFF, 0))
        self.assertTrue(before(0, 1))
        self.assertTrue(before_or_equal(0, 0))
        self.assertEqual(distance(0xFFFFFFFF, 1), 2)

    def test_window(self) -> None:
        self.assertTrue(in_window(0xFFFFFFFF, 0xFFFFFFFE, 3))
        self.assertTrue(in_window(0, 0xFFFFFFFE, 3))
        self.assertFalse(in_window(1, 0xFFFFFFFE, 3))


if __name__ == "__main__":
    unittest.main()
