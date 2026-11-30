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
    # Fragment of a metadata blob whose FILE_META record would not fit in one
    # payload. ``offset`` is the byte position inside the whole blob and the
    # last fragment is marked by ``total_size`` being the blob length.
    META_PART = 6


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
    if record.kind is not RecordKind.FILE_META:
        raise RecordError("invalid file metadata record")
    name, digest, _ = parse_meta_blob(meta_blob(record))
    return name, digest


def meta_blob(record: ApplicationRecord) -> bytes:
    """Return the metadata body as an ``8-byte size | name | digest`` blob.

    The declared file size is prepended so the blob is self-contained: a
    fragmented FILE_META replaces the record's ``total_size`` field with the
    blob length, and the receiver still has to learn how big the file is.
    """

    if record.kind is not RecordKind.FILE_META:
        raise RecordError("not a FILE_META record")
    return struct.pack("!Q", record.total_size) + record.body


def parse_meta_blob(blob: bytes) -> tuple[str, bytes, int]:
    """Decode ``name_length | name | digest`` and the declared file size.

    The size is not stored in the blob itself - it travels in the record's
    ``total_size`` field. For a fragmented FILE_META that field instead holds
    the blob length, so callers pass the size in separately; this helper only
    validates the shape.
    """

    if len(blob) < 42:
        raise RecordError("invalid file metadata record")
    total_size = struct.unpack_from("!Q", blob)[0]
    name_length = struct.unpack_from("!H", blob, 8)[0]
    end = 10 + name_length
    if len(blob) != end + 32:
        raise RecordError("invalid file metadata length")
    return blob[10:end].decode("utf-8"), blob[end:], total_size


def split_meta(
    transfer_id: int,
    name: str,
    size: int,
    digest: bytes,
    max_body: int,
) -> list[ApplicationRecord]:
    """Encode the metadata, fragmenting it when it exceeds one payload.

    Returns a single FILE_META record when it fits, otherwise a run of
    META_PART records. The receiver concatenates the fragments by offset, so
    the first fragment does not have to be first on the wire.
    """

    if max_body < 1:
        raise RecordError("max_body must be positive")
    blob = meta_blob(make_file_meta(transfer_id, name, size, digest))
    if len(blob) <= max_body:
        return [make_file_meta(transfer_id, name, size, digest)]
    parts: list[ApplicationRecord] = []
    for offset in range(0, len(blob), max_body):
        parts.append(
            ApplicationRecord(
                RecordKind.META_PART,
                transfer_id,
                offset,
                len(blob),
                blob[offset : offset + max_body],
            )
        )
    return parts


def make_file_end(transfer_id: int, size: int) -> ApplicationRecord:
    """End-of-file marker.

    The digest used to be repeated in this record, which made it 53 bytes on
    the wire and therefore impossible to send at all once ``max_payload`` was
    small. The receiver already has to compute the SHA-256 itself - comparing
    a value the sender computed against a value the sender sent proves
    nothing - so the record only needs to carry the final size.
    """

    return ApplicationRecord(RecordKind.FILE_END, transfer_id, size, size, b"")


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
