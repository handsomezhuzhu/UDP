"""Binary application records for file transfer."""

from __future__ import annotations

from dataclasses import dataclass
from enum import IntEnum
import struct


class RecordKind(IntEnum):
    FILE_META = 1
    FILE_CHUNK = 2
    FILE_END = 3
    CONTROL = 4
    STATUS = 5


class ControlCommand(IntEnum):
    """One-byte commands carried in a CONTROL record body."""

    PAUSE = 1
    RESUME = 2
    CANCEL = 3


CONTROL_NAMES = {
    ControlCommand.PAUSE: "PAUSE",
    ControlCommand.RESUME: "RESUME",
    ControlCommand.CANCEL: "CANCEL",
}
CONTROL_BY_NAME = {name: command for command, name in CONTROL_NAMES.items()}


RECORD_HEADER = struct.Struct("!BIQQ")
RECORD_HEADER_SIZE = RECORD_HEADER.size


@dataclass(frozen=True, slots=True)
class ApplicationRecord:
    kind: RecordKind
    transfer_id: int
    offset: int
    total_size: int
    body: bytes


class RecordError(ValueError):
    """Raised when an application record is malformed."""


def encode(record: ApplicationRecord) -> bytes:
    if not 0 <= record.transfer_id <= 0xFFFFFFFF:
        raise RecordError("transfer_id is outside uint32")
    if not 0 <= record.offset <= 0xFFFFFFFFFFFFFFFF:
        raise RecordError("offset is outside uint64")
    if not 0 <= record.total_size <= 0xFFFFFFFFFFFFFFFF:
        raise RecordError("total_size is outside uint64")
    return RECORD_HEADER.pack(
        int(record.kind),
        record.transfer_id,
        record.offset,
        record.total_size,
    ) + record.body


def decode(payload: bytes) -> ApplicationRecord:
    if len(payload) < RECORD_HEADER_SIZE:
        raise RecordError("application record is too short")
    kind, transfer_id, offset, total_size = RECORD_HEADER.unpack_from(payload)
    try:
        record_kind = RecordKind(kind)
    except ValueError as error:
        raise RecordError("unknown application record kind") from error
    return ApplicationRecord(
        kind=record_kind,
        transfer_id=transfer_id,
        offset=offset,
        total_size=total_size,
        body=payload[RECORD_HEADER_SIZE:],
    )


def make_file_meta(transfer_id: int, name: str, size: int, digest: bytes) -> ApplicationRecord:
    name_bytes = name.encode("utf-8")
    if len(name_bytes) > 0xFFFF:
        raise RecordError("file name is too long")
    if len(digest) != 32:
        raise RecordError("SHA-256 digest must contain 32 bytes")
    body = struct.pack("!H", len(name_bytes)) + name_bytes + digest
    return ApplicationRecord(RecordKind.FILE_META, transfer_id, 0, size, body)


def parse_file_meta(record: ApplicationRecord) -> tuple[str, bytes]:
    if record.kind is not RecordKind.FILE_META or len(record.body) < 34:
        raise RecordError("invalid file metadata record")
    name_length = struct.unpack_from("!H", record.body)[0]
    end = 2 + name_length
    if len(record.body) != end + 32:
        raise RecordError("invalid file metadata length")
    return record.body[2:end].decode("utf-8"), record.body[end:]


def make_control(transfer_id: int, command: ControlCommand) -> ApplicationRecord:
    return ApplicationRecord(
        RecordKind.CONTROL, transfer_id, 0, 0, bytes([int(command)])
    )


def parse_control(record: ApplicationRecord) -> ControlCommand:
    if record.kind is not RecordKind.CONTROL:
        raise RecordError("not a control record")
    if len(record.body) != 1:
        raise RecordError("control record must carry exactly one command byte")
    try:
        return ControlCommand(record.body[0])
    except ValueError as error:
        raise RecordError("unknown control command") from error
