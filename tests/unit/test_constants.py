import unittest

from rudp.constants import HEADER_SIZE, KNOWN_FLAGS, MAX_DATAGRAM_SIZE, MAX_PAYLOAD


class ConstantTests(unittest.TestCase):
    def test_datagram_size_is_header_plus_payload(self) -> None:
        self.assertEqual(MAX_DATAGRAM_SIZE, HEADER_SIZE + MAX_PAYLOAD)

    def test_all_wire_flags_fit_in_one_byte(self) -> None:
        self.assertLessEqual(KNOWN_FLAGS, 0xFF)


if __name__ == "__main__":
    unittest.main()
