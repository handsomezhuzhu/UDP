"""Command-line file-transfer endpoint for the current stop-and-wait stage."""

from __future__ import annotations

import argparse
import hashlib
from pathlib import Path
import secrets
import socket

from rudp.application.records import (
    ApplicationRecord,
    RecordKind,
    decode,
    encode,
    make_file_meta,
    parse_file_meta,
)
from rudp.arq.stop_and_wait import StopAndWaitReceiver, StopAndWaitSender
from rudp.connection import Connection
from rudp.config import Config, load
from rudp.constants import MAX_PAYLOAD
from rudp.fault_injector import FaultInjector


def parse_address(value: str) -> tuple[str, int]:
    host, separator, port = value.rpartition(":")
    if not separator or not host:
        raise argparse.ArgumentTypeError("address must be HOST:PORT")
    return host, int(port)


def send_file(connection: Connection, path: Path, config: Config | None = None) -> None:
    config = config or Config()
    sender = StopAndWaitSender(
        connection,
        rto=config.timer.initial_rto_ms / 1000,
        max_retries=config.transport.max_retransmissions,
    )
    transfer_id = secrets.randbits(32) or 1
    data = path.read_bytes()
    digest = hashlib.sha256(data).digest()
    sender.send(encode(make_file_meta(transfer_id, path.name, len(data), digest)))

    chunk_size = config.transport.max_payload - 21
    for offset in range(0, len(data), chunk_size):
        sender.send(
            encode(
                ApplicationRecord(
                    RecordKind.FILE_CHUNK,
                    transfer_id,
                    offset,
                    len(data),
                    data[offset : offset + chunk_size],
                )
            )
        )
    sender.send(
        encode(ApplicationRecord(RecordKind.FILE_END, transfer_id, len(data), len(data), digest))
    )


def receive_file(connection: Connection, output: Path, config: Config | None = None) -> None:
    config = config or Config()
    receiver = StopAndWaitReceiver(connection)
    file_data = bytearray()
    expected_digest: bytes | None = None
    expected_size: int | None = None
    transfer_id: int | None = None

    while True:
        payload = receiver.receive_once(timeout=30.0)
        if payload is None:
            raise TimeoutError("timed out while receiving file")
        record = decode(payload)
        if transfer_id is None:
            transfer_id = record.transfer_id
        if record.transfer_id != transfer_id:
            raise ValueError("received more than one transfer")
        if record.kind is RecordKind.FILE_META:
            _, expected_digest = parse_file_meta(record)
            expected_size = record.total_size
        elif record.kind is RecordKind.FILE_CHUNK:
            if record.offset != len(file_data):
                raise ValueError("file chunks arrived out of order")
            file_data.extend(record.body)
        elif record.kind is RecordKind.FILE_END:
            if expected_size != len(file_data) or expected_digest != record.body:
                raise ValueError("file metadata or digest mismatch")
            if hashlib.sha256(file_data).digest() != expected_digest:
                raise ValueError("received file SHA-256 mismatch")
            output.parent.mkdir(parents=True, exist_ok=True)
            output.write_bytes(file_data)
            return


def main() -> None:
    parser = argparse.ArgumentParser()
    parser.add_argument("--role", choices=("A", "B"), required=True)
    parser.add_argument("--bind", type=parse_address, required=True)
    parser.add_argument("--peer", type=parse_address)
    parser.add_argument("--input", type=Path)
    parser.add_argument("--output", type=Path)
    parser.add_argument("--mode", choices=("stop", "gbn", "sr"), default="stop")
    parser.add_argument("--cc", choices=("none", "tahoe", "reno"), default="none")
    parser.add_argument("--config", type=Path)
    parser.add_argument("--log", type=Path)
    args = parser.parse_args()

    if args.mode != "stop":
        parser.error("gbn and sr endpoints are not wired to the socket yet")
    config = load(args.config)

    sock = socket.socket(socket.AF_INET, socket.SOCK_DGRAM)
    sock.bind(args.bind)
    injector = FaultInjector(config.fault_injection)
    connection = Connection(sock, fault_injector=injector)
    try:
        if args.role == "A":
            if args.peer is None or args.input is None:
                parser.error("role A requires --peer and --input")
            connection.connect(args.peer)
            send_file(connection, args.input, config)
        else:
            if args.output is None:
                parser.error("role B requires --output")
            connection.accept()
            receive_file(connection, args.output, config)
    finally:
        connection.close()


if __name__ == "__main__":
    main()
