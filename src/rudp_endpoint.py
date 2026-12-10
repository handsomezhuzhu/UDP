"""Command-line endpoint for the reliable UDP file-transfer project."""

from __future__ import annotations

import argparse
import json
from pathlib import Path
import socket
import sys
import time

from rudp.config import Config, load, with_ack_delay
from rudp.connection import Connection
from rudp.constants import (
    ARQ_GO_BACK_N,
    ARQ_SELECTIVE_REPEAT,
    ARQ_STOP_AND_WAIT,
    CC_NONE,
    CC_RENO,
    CC_TAHOE,
)
from rudp.fault_injector import FaultInjector
from rudp.file_transfer import receive_file, send_file, transfer  # noqa: F401 - re-exported
from rudp.metrics import TransferMetrics
from rudp.options import (
    NegotiatedOptions,
)


def _version() -> str:
    """Return the protocol version, or a placeholder if it cannot be read."""

    try:
        import rudp

        return str(rudp.__version__)
    except Exception:  # noqa: BLE001 - --version must never fail
        return "unknown"


def parse_address(value: str) -> tuple[str, int]:
    host, separator, port = value.rpartition(":")
    if not separator or not host:
        raise argparse.ArgumentTypeError("address must be HOST:PORT")
    try:
        parsed_port = int(port)
    except ValueError as error:
        raise argparse.ArgumentTypeError("port must be an integer") from error
    if not 0 <= parsed_port <= 65535:
        raise argparse.ArgumentTypeError("port must be between 0 and 65535")
    return host, parsed_port


def _mode_id(mode: str) -> int:
    return {
        "stop": ARQ_STOP_AND_WAIT,
        "gbn": ARQ_GO_BACK_N,
        "sr": ARQ_SELECTIVE_REPEAT,
    }[mode]


def _cc_id(cc: str) -> int:
    return {"none": CC_NONE, "tahoe": CC_TAHOE, "reno": CC_RENO}[cc]


def _options(config: Config, mode: str, cc: str) -> NegotiatedOptions:
    return NegotiatedOptions(
        max_payload=config.transport.max_payload,
        receive_buffer_bytes=config.transport.receive_buffer_bytes,
        arq_mode=_mode_id(mode),
        cc_mode=_cc_id(cc),
        sack_bits=32 if mode == "sr" else 0,
        window_packets=config.transport.window_packets,
    )


def _write_summary(path: Path | None, payload: dict) -> None:
    if path is None:
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Reliable file transfer over real UDP sockets."
    )
    parser.add_argument("--role", choices=("A", "B"), required=True)
    parser.add_argument("--bind", type=parse_address, required=True)
    parser.add_argument("--peer", type=parse_address)
    parser.add_argument("--input", type=Path, help="file to send after the handshake")
    parser.add_argument("--output", type=Path, help="file to write after a transfer")
    parser.add_argument("--mode", choices=("stop", "gbn", "sr"), default="stop")
    parser.add_argument("--cc", choices=("none", "tahoe", "reno"), default=None)
    parser.add_argument("--config", type=Path)
    parser.add_argument("--log", type=Path, help="write a JSON run summary here")
    parser.add_argument(
        "--trace",
        type=Path,
        help="write the cwnd/rwnd window series as CSV (one file per direction)",
    )
    parser.add_argument(
        "--close-timeout",
        type=float,
        default=0.2,
        help="per-FIN timeout in seconds (default: 0.2)",
    )
    parser.add_argument(
        "--time-wait",
        type=float,
        default=None,
        help=(
            "keep the socket open this many seconds after the FIN exchange "
            "so a retransmitted FIN is still acknowledged "
            "(default: timer.time_wait_ms from the config)"
        ),
    )
    parser.add_argument(
        "--read-delay-ms",
        type=int,
        default=None,
        help=(
            "hold received records for this long to simulate a slow consumer "
            "(default: transport.consumer_delay_ms from the config)"
        ),
    )
    parser.add_argument(
        "--ack-delay-ms",
        type=int,
        default=None,
        help=(
            "delay standalone ACKs for in-order DATA by up to this long; "
            "ignored in stop mode (default: timer.ack_delay_ms from the config)"
        ),
    )
    parser.add_argument("--quiet", action="store_true")
    parser.add_argument(
        "--version",
        action="version",
        version=f"rudp {_version()}",
        help="show the protocol implementation version and exit",
    )
    args = parser.parse_args(argv)

    if args.role == "A" and args.peer is None:
        parser.error("role A requires --peer")
    if args.role == "A" and args.input is None and args.output is None:
        parser.error("role A requires --input and/or --output")
    if args.role == "B" and args.input is None and args.output is None:
        parser.error("role B requires --input and/or --output")
    if args.input is not None and not args.input.is_file():
        parser.error(f"input file does not exist: {args.input}")
    if args.output is not None and args.output.exists() and args.output.is_dir():
        parser.error("--output must be a file path, not a directory")
    if args.read_delay_ms is not None and not 0 <= args.read_delay_ms <= 60000:
        parser.error("--read-delay-ms must be between 0 and 60000")
    if args.time_wait is not None and not 0 <= args.time_wait <= 60:
        parser.error("--time-wait must be between 0 and 60 seconds")

    try:
        config = load(args.config)
    except (OSError, ValueError, json.JSONDecodeError) as error:
        parser.error(f"could not load config: {error}")
    if args.time_wait is None:
        args.time_wait = config.timer.time_wait_ms / 1000.0
    try:
        config = with_ack_delay(config, args.ack_delay_ms)
    except ValueError as error:
        parser.error(f"invalid --ack-delay-ms: {error}")
    cc = args.cc or config.congestion.algorithm
    options = _options(config, args.mode, cc)
    # The handshake previously used the hard-coded 5 x 0.2 s default, which
    # is only one second of tolerance: with 10% packet corruption the SYN or
    # SYN-ACK was lost often enough that a perfectly healthy pair never met.
    # Derive the budget from the configured retransmission limit and initial
    # RTO so the handshake is as resilient as the data phase.
    handshake_retries = max(5, config.transport.max_retransmissions)
    handshake_timeout = max(0.2, config.timer.initial_rto_ms / 1000.0)
    summaries: list[dict] = []
    started_at = time.monotonic()

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    try:
        sock.bind(args.bind)
        injector = FaultInjector(config.fault_injection)
        connection = Connection(sock, fault_injector=injector)
        try:
            if args.role == "A":
                assert args.peer is not None
                connection.connect(
                    args.peer,
                    options=options,
                    retries=handshake_retries,
                    timeout=handshake_timeout,
                )
            else:
                connection.accept(
                    options=options,
                    retries=handshake_retries,
                    timeout=handshake_timeout,
                )

            # A single transfer session handles both directions at once, so
            # passing --input and --output on both sides performs a
            # simultaneous bidirectional transfer over one UDP connection.
            send_metrics = (
                TransferMetrics(role=args.role, mode=args.mode, cc=cc)
                if args.input is not None
                else None
            )
            receive_metrics = (
                TransferMetrics(role=args.role, mode=args.mode, cc=cc)
                if args.output is not None
                else None
            )
            finished_send, finished_receive = transfer(
                connection,
                config,
                args.mode,
                cc,
                send_path=args.input,
                receive_path=args.output,
                send_metrics=send_metrics,
                receive_metrics=receive_metrics,
                consumer_delay_ms=args.read_delay_ms,
            )
            for metrics in (finished_send, finished_receive):
                if metrics is not None:
                    summaries.append(metrics.summary())
                    if args.trace is not None:
                        trace = args.trace
                        if metrics is finished_receive and finished_send is not None:
                            trace = trace.with_name(
                                f"{trace.stem}-receive{trace.suffix}"
                            )
                        metrics.write_trace(trace)
        finally:
            try:
                connection.close(
                    timeout=args.close_timeout,
                    retries=3,
                    time_wait=args.time_wait,
                )
            except OSError:
                sock.close()

        result = {
            "ok": True,
            "role": args.role,
            "mode": args.mode,
            "cc": cc,
            "duration_ms": round((time.monotonic() - started_at) * 1000.0, 3),
            "transfers": summaries,
        }
        _write_summary(args.log, result)
        if not args.quiet:
            print(json.dumps(result, ensure_ascii=False, indent=2))
        return 0
    except Exception as error:  # noqa: BLE001 - CLI must report a stable exit code
        result = {
            "ok": False,
            "role": args.role,
            "mode": args.mode,
            "cc": cc,
            "error": f"{type(error).__name__}: {error}",
            "transfers": summaries,
        }
        _write_summary(args.log, result)
        if not args.quiet:
            print(json.dumps(result, ensure_ascii=False, indent=2), file=sys.stderr)
        return 1
    finally:
        try:
            sock.close()
        except OSError:
            pass


if __name__ == "__main__":
    raise SystemExit(main())
