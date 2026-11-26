"""Checksums used by the reliable UDP wire format."""

import zlib


def crc32(data: bytes) -> int:
    """Return an unsigned CRC32 value for *data*."""

    return zlib.crc32(data) & 0xFFFFFFFF
