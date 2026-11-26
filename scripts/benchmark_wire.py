"""Small standard-library benchmark for the version 1 wire codec."""

from __future__ import annotations

import argparse
import time

from rudp.constants import FLAG_ACK, FLAG_DATA
from rudp.packet import Packet, decode, encode


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--rounds", type=int, default=100_000)
    args = parser.parse_args()

    packet = Packet(
        flags=FLAG_ACK | FLAG_DATA,
        connection_id=1,
        sequence_number=2,
        ack_number=3,
        payload=b"x" * 1000,
    )

    encode_start = time.perf_counter_ns()
    encoded = b""
    for _ in range(args.rounds):
        encoded = encode(packet)
    encode_elapsed = time.perf_counter_ns() - encode_start

    decode_start = time.perf_counter_ns()
    for _ in range(args.rounds):
        decode(encoded)
    decode_elapsed = time.perf_counter_ns() - decode_start

    print(f"rounds={args.rounds}")
    print(f"payload_bytes={len(packet.payload)}")
    print(f"encode_ns_per_op={encode_elapsed / args.rounds:.2f}")
    print(f"decode_ns_per_op={decode_elapsed / args.rounds:.2f}")


if __name__ == "__main__":
    main()
