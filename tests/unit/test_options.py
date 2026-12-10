import unittest

from rudp.constants import ARQ_GO_BACK_N, ARQ_SELECTIVE_REPEAT, CC_RENO, CC_TAHOE
from rudp.options import (
    NegotiatedOptions,
    OptionError,
    decode,
    encode,
    negotiate,
)


class HandshakeOptionTests(unittest.TestCase):
    def test_round_trip(self) -> None:
        options = NegotiatedOptions(
            max_payload=900,
            receive_buffer_bytes=48000,
            arq_mode=ARQ_SELECTIVE_REPEAT,
            cc_mode=CC_TAHOE,
            sack_bits=32,
            window_packets=16,
        )

        self.assertEqual(decode(encode(options)), options)

    def test_empty_payload_is_a_legacy_peer(self) -> None:
        self.assertIsNone(decode(b""))

    def test_small_receive_buffer_shrinks_the_negotiated_payload(self) -> None:
        """A window smaller than one segment would never accept a packet."""

        local = NegotiatedOptions(max_payload=1200, receive_buffer_bytes=1200, arq_mode=2)
        peer = NegotiatedOptions(max_payload=1200, receive_buffer_bytes=100, arq_mode=2)

        result = negotiate(local, peer)

        self.assertEqual(result.receive_buffer_bytes, 100)
        self.assertEqual(result.max_payload, 100)

    def test_negotiation_uses_smaller_windows_and_requires_same_arq(self) -> None:
        local = NegotiatedOptions(
            max_payload=1200,
            receive_buffer_bytes=65536,
            arq_mode=ARQ_GO_BACK_N,
            cc_mode=CC_RENO,
            sack_bits=32,
            window_packets=32,
        )
        peer = NegotiatedOptions(
            max_payload=500,
            receive_buffer_bytes=32000,
            arq_mode=ARQ_GO_BACK_N,
            cc_mode=CC_TAHOE,
            sack_bits=0,
            window_packets=8,
        )

        result = negotiate(local, peer)

        self.assertEqual(result.max_payload, 500)
        self.assertEqual(result.receive_buffer_bytes, 32000)
        self.assertEqual(result.cc_mode, CC_TAHOE)
        self.assertEqual(result.sack_bits, 0)
        self.assertEqual(result.window_packets, 8)

        peer_with_other_arq = NegotiatedOptions(arq_mode=ARQ_SELECTIVE_REPEAT)
        with self.assertRaises(OptionError):
            negotiate(local, peer_with_other_arq)

    def test_malformed_payload_is_rejected(self) -> None:
        with self.assertRaises(OptionError):
            decode(b"\x01\x01")
        with self.assertRaises(OptionError):
            decode(b"\x02\x01\x02\x00\x01")


if __name__ == "__main__":
    unittest.main()
