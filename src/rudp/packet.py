"""Encoding and validation for version 1 reliable UDP packets."""

from __future__ import annotations

from dataclasses import dataclass
import struct

from .checksum import crc32
from .constants import (
    HEADER_SIZE,
    KNOWN_FLAGS,
    MAGIC,
    MAX_PAYLOAD,
    WIRE_MAX_PAYLOAD,
    VERSION,
)


HEADER_STRUCT = struct.Struct("!HBBHIIIIIHIQI")


@dataclass(frozen=True, slots=True)
class Packet:
    flags: int
    connection_id: int
    sequence_number: int
    ack_number: int
    sack_bitmap: int = 0
    receive_window: int = 0
    payload: bytes = b""
    timestamp: int = 0


class PacketError(ValueError):
    """Raised when a packet violates the version 1 wire format."""


def _validate_packet(packet: Packet, max_payload: int) -> None:
    if packet.flags & ~KNOWN_FLAGS:
        raise PacketError("unknown flag bit")
    if not 0 <= packet.connection_id <= 0xFFFFFFFF:
        raise PacketError("connection_id is outside uint32")
    if not 0 <= packet.sequence_number <= 0xFFFFFFFF:
        raise PacketError("sequence_number is outside uint32")
    if not 0 <= packet.ack_number <= 0xFFFFFFFF:
        raise PacketError("ack_number is outside uint32")
    if not 0 <= packet.sack_bitmap <= 0xFFFFFFFF:
        raise PacketError("sack_bitmap is outside uint32")
    if not 0 <= packet.receive_window <= 0xFFFFFFFF:
        raise PacketError("receive_window is outside uint32")
    if not 0 <= packet.timestamp <= 0xFFFFFFFFFFFFFFFF:
        raise PacketError("timestamp is outside uint64")
    if len(packet.payload) > max_payload:
        raise PacketError("payload is too large")


def _pack_header(packet: Packet, checksum: int) -> bytes:
    return HEADER_STRUCT.pack(
        MAGIC,
        VERSION,
        packet.flags,
        HEADER_SIZE,
        packet.connection_id,
        packet.sequence_number,
        packet.ack_number,
        packet.sack_bitmap,
        packet.receive_window,
        len(packet.payload),
        0,
        packet.timestamp,
        checksum,
    )


def encode(packet: Packet, max_payload: int = WIRE_MAX_PAYLOAD) -> bytes:
    """Encode a packet, including its CRC32 checksum.

    ``max_payload`` defaults to the largest payload a UDP datagram can carry
    (:data:`WIRE_MAX_PAYLOAD`), not to the recommended 1200 bytes: a codec
    should reject only what the wire format cannot represent. The usable
    limit is a configuration decision, enforced when the config is loaded and
    negotiated in the handshake.
    """

    _validate_packet(packet, max_payload)
    header_without_checksum = _pack_header(packet, checksum=0)
    checksum = crc32(header_without_checksum + packet.payload)
    return _pack_header(packet, checksum) + packet.payload


def decode(datagram: bytes, max_payload: int = WIRE_MAX_PAYLOAD) -> Packet:
    """Decode and validate a version 1 packet."""

    if len(datagram) < HEADER_SIZE:
        raise PacketError("datagram is shorter than the fixed header")

    fields = HEADER_STRUCT.unpack_from(datagram)
    (
        magic,
        version,
        flags,
        header_len,
        connection_id,
        sequence_number,
        ack_number,
        sack_bitmap,
        receive_window,
        payload_length,
        reserved,
        timestamp,
        received_checksum,
    ) = fields

    if magic != MAGIC or version != VERSION:
        raise PacketError("unsupported magic or version")
    if header_len != HEADER_SIZE:
        raise PacketError("unsupported header length")
    if reserved != 0:
        raise PacketError("reserved field must be zero")
    if flags & ~KNOWN_FLAGS:
        raise PacketError("unknown flag bit")
    if payload_length > max_payload:
        raise PacketError("payload is too large")
    if len(datagram) != HEADER_SIZE + payload_length:
        raise PacketError("payload length does not match datagram length")

    payload = datagram[HEADER_SIZE:]
    packet = Packet(
        flags=flags,
        connection_id=connection_id,
        sequence_number=sequence_number,
        ack_number=ack_number,
        sack_bitmap=sack_bitmap,
        receive_window=receive_window,
        payload=payload,
        timestamp=timestamp,
    )
    expected_checksum = crc32(_pack_header(packet, checksum=0) + payload)
    if received_checksum != expected_checksum:
        raise PacketError("checksum mismatch")
    return packet


if HEADER_STRUCT.size != HEADER_SIZE:
    raise RuntimeError("version 1 header size does not match the protocol specification")
