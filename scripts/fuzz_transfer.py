"""Randomised end-to-end integrity check across the whole configuration space.

Not a unit test: it drives many real UDP transfers with randomly chosen
transport, timer, congestion and fault-injection settings, and asserts the one
invariant that must hold for every combination - the received file is
byte-identical to the source and the connection ends up cleanly closed.

    python scripts/fuzz_transfer.py --iterations 40 --seed 1
"""

from __future__ import annotations

import argparse
import hashlib
import random
from pathlib import Path
import socket
import tempfile
import threading
import time

from rudp.config import (
    Config,
    CongestionConfig,
    FaultInjectionConfig,
    TimerConfig,
    TransportConfig,
)
from rudp.connection import Connection, ConnectionState
from rudp.file_transfer import receive_file, send_file
from rudp.options import NegotiatedOptions

MODES = ("stop", "gbn", "sr")


def _random_config(rng: random.Random, mode: str) -> Config:
    # ``source.bin`` needs 65 bytes for FILE_META (21 header + 2 length +
    # 10 name + 32 digest), so 64 would fail before any data is sent - a
    # configuration error, not a protocol fault.
    payload = rng.choice((128, 256, 512, 1200))
    buffer = rng.choice((payload, payload * 2, payload * 8, payload * 32, 65536))
    tmo = rng.choice((80, 150, 300))
    return Config(
        transport=TransportConfig(
            max_payload=payload,
            receive_buffer_bytes=max(buffer, payload),
            window_packets=rng.choice((1, 2, 4, 8, 16, 32)),
            max_retransmissions=rng.choice((10, 20, 40)),
            idle_timeout_ms=20000,
            consumer_delay_ms=rng.choice((0, 0, 5, 20)),
        ),
        timer=TimerConfig(
            initial_rto_ms=tmo,
            min_rto_ms=max(20, tmo // 2),
            max_rto_ms=tmo * 4,
            ack_delay_ms=rng.choice((0, 0, 5, 20)),
            time_wait_ms=50,
            linger_ms=rng.choice((100, 300)),
        ),
        congestion=CongestionConfig(
            initial_cwnd_packets=rng.choice((1, 2, 4, 8)),
            initial_ssthresh_packets=rng.choice((4, 16, 32)),
            algorithm=rng.choice(("none", "tahoe", "reno")),
        ),
        fault_injection=FaultInjectionConfig(
            enabled=True,
            seed=rng.randrange(1, 10_000),
            drop_rate=rng.choice((0.0, 0.0, 0.02, 0.05, 0.10)),
            ack_drop_rate=rng.choice((0.0, 0.0, 0.02, 0.10)),
            duplicate_rate=rng.choice((0.0, 0.0, 0.05)),
            reorder_rate=rng.choice((0.0, 0.0, 0.05, 0.15)),
            corrupt_rate=rng.choice((0.0, 0.0, 0.02, 0.05)),
            delay_ms=rng.choice((0, 0, 2)),
        ),
    )


def _options(config: Config, mode: str) -> NegotiatedOptions:
    return NegotiatedOptions(
        max_payload=config.transport.max_payload,
        receive_buffer_bytes=config.transport.receive_buffer_bytes,
        arq_mode={"stop": 0, "gbn": 1, "sr": 2}[mode],
        cc_mode={"none": 0, "tahoe": 1, "reno": 2}[config.congestion.algorithm],
        sack_bits=32 if mode == "sr" else 0,
        window_packets=config.transport.window_packets,
    )


def run_once(
    rng: random.Random, mode: str, size: int, timeout: float
) -> tuple[bool, str, dict[str, object]]:
    config = _random_config(rng, mode)
    options = _options(config, mode)
    directory = tempfile.mkdtemp()
    root = Path(directory)
    source = root / "source.bin"
    target = root / "target.bin"
    source.write_bytes(bytes(rng.randrange(256) for _ in range(size)))
    receiver_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sender_socket = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    receiver_socket.bind(("127.0.0.1", 0))
    sender_socket.bind(("127.0.0.1", 0))
    receiver = Connection(receiver_socket)
    sender = Connection(sender_socket)
    errors: dict[str, str] = {}
    started = time.monotonic()

    def receive_side() -> None:
        try:
            receiver.accept(options=options, retries=80, timeout=0.05)
            receive_file(receiver, target, config, mode, config.congestion.algorithm)
        except BaseException as error:  # noqa: BLE001
            errors["receiver"] = f"{type(error).__name__}: {error}"

    thread = threading.Thread(target=receive_side)
    thread.start()
    sender_error = ""
    try:
        sender.connect(receiver_socket.getsockname(), options=options, retries=80, timeout=0.05)
        send_file(sender, source, config, mode, config.congestion.algorithm)
    except BaseException as error:  # noqa: BLE001
        sender_error = f"{type(error).__name__}: {error}"
    thread.join(timeout)
    elapsed = time.monotonic() - started
    alive = thread.is_alive()

    detail = {
        "mode": mode,
        "payload": config.transport.max_payload,
        "buffer": config.transport.receive_buffer_bytes,
        "window": config.transport.window_packets,
        "cc": config.congestion.algorithm,
        "ack_delay": config.timer.ack_delay_ms,
        "consumer_delay": config.transport.consumer_delay_ms,
        "faults": {
            "drop": config.fault_injection.drop_rate,
            "ack_drop": config.fault_injection.ack_drop_rate,
            "dup": config.fault_injection.duplicate_rate,
            "reorder": config.fault_injection.reorder_rate,
            "corrupt": config.fault_injection.corrupt_rate,
        },
        "elapsed_s": round(elapsed, 2),
        "receiver_state": str(receiver.state),
    }
    # Closing is part of the contract: the receiver must be able to shut down
    # cleanly once the file is delivered.
    try:
        receiver.close(timeout=0.1, retries=3)
    except BaseException as error:  # noqa: BLE001
        errors["receiver_close"] = f"{type(error).__name__}: {error}"
    receiver_state = receiver.state
    sender_socket.close()
    receiver_socket.close()
    if alive:
        thread.join(timeout=2)

    if sender_error or errors or alive:
        return False, f"sender={sender_error!r} receiver={errors!r} alive={alive}", detail
    if not target.exists():
        return False, "no output file", detail
    if hashlib.sha256(source.read_bytes()).digest() != hashlib.sha256(
        target.read_bytes()
    ).digest():
        return False, "content mismatch", detail
    if receiver_state is not ConnectionState.CLOSED:
        return False, f"receiver state {receiver_state}", detail
    return True, "", detail


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--iterations", type=int, default=30)
    parser.add_argument("--seed", type=int, default=1)
    parser.add_argument("--timeout", type=float, default=120.0)
    args = parser.parse_args(argv)

    rng = random.Random(args.seed)
    failures = 0
    for index in range(1, args.iterations + 1):
        mode = rng.choice(MODES)
        size = rng.choice((0, 1, 700, 4096, 16384, 65600))
        ok, reason, detail = run_once(rng, mode, size, args.timeout)
        status = "ok" if ok else "FAIL"
        if not ok:
            failures += 1
        print(f"[{index:3d}/{args.iterations}] {status:4s} size={size:6d} {detail}")
        if not ok:
            print(f"        reason: {reason}")
    print(f"iterations={args.iterations} failures={failures}")
    return 1 if failures else 0


if __name__ == "__main__":
    raise SystemExit(main())
