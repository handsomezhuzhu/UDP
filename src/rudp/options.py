"""Handshake option negotiation for the reliable UDP protocol.

Options are encoded as a one-byte version followed by ``type, length, value``
triples.  The payload is carried in SYN and SYN-ACK packets; an empty payload
means "use the defaults", which keeps the first protocol version compatible
with peers that predate option negotiation.
"""

from __future__ import annotations

from dataclasses import dataclass
import struct

from .constants import (
    ARQ_GO_BACK_N,
    ARQ_SELECTIVE_REPEAT,
    ARQ_STOP_AND_WAIT,
    CC_NONE,
    CC_RENO,
    CC_TAHOE,
    MAX_PAYLOAD,
    SACK_BITS,
)

OPTIONS_VERSION = 1

OPT_MAX_PAYLOAD = 1
OPT_RECEIVE_BUFFER = 2
OPT_ARQ_MODE = 3
OPT_CC_MODE = 4
OPT_SACK_BITS = 5
OPT_WINDOW_PACKETS = 6

ARQ_NAME_TO_ID = {
    "stop": ARQ_STOP_AND_WAIT,
    "gbn": ARQ_GO_BACK_N,
    "sr": ARQ_SELECTIVE_REPEAT,
}
ARQ_ID_TO_NAME = {value: key for key, value in ARQ_NAME_TO_ID.items()}

CC_NAME_TO_ID = {"none": CC_NONE, "tahoe": CC_TAHOE, "reno": CC_RENO}
CC_ID_TO_NAME = {value: key for key, value in CC_NAME_TO_ID.items()}


@dataclass(frozen=True, slots=True)
class NegotiatedOptions:
    max_payload: int = MAX_PAYLOAD
    receive_buffer_bytes: int = 65536
    arq_mode: int = ARQ_STOP_AND_WAIT
    cc_mode: int = CC_RENO
    sack_bits: int = SACK_BITS
    window_packets: int = 32


class OptionError(ValueError):
    """Raised when a handshake option payload is malformed or incompatible."""


def _append(payload: bytearray, option_type: int, value: bytes) -> None:
    if len(value) > 255:
        raise OptionError("handshake option is too long")
    payload.extend((option_type, len(value)))
    payload.extend(value)


def encode(options: NegotiatedOptions) -> bytes:
    """Encode the local option set for a SYN/SYN-ACK payload."""

    if options.max_payload < 1:
        raise OptionError("max_payload must be positive")
    if options.receive_buffer_bytes < 1:
        raise OptionError("receive_buffer_bytes must be positive")
    if options.arq_mode not in ARQ_ID_TO_NAME:
        raise OptionError("unknown ARQ mode")
    if options.cc_mode not in CC_ID_TO_NAME:
        raise OptionError("unknown congestion-control mode")
    if options.sack_bits not in (0, SACK_BITS):
        raise OptionError("sack_bits must be 0 or 32")
    if not 1 <= options.window_packets <= 255:
        raise OptionError("window_packets must fit in one byte")

    payload = bytearray((OPTIONS_VERSION,))
    _append(payload, OPT_MAX_PAYLOAD, struct.pack("!H", options.max_payload))
    _append(payload, OPT_RECEIVE_BUFFER, struct.pack("!I", options.receive_buffer_bytes))
    _append(payload, OPT_ARQ_MODE, bytes((options.arq_mode,)))
    _append(payload, OPT_CC_MODE, bytes((options.cc_mode,)))
    _append(payload, OPT_SACK_BITS, bytes((options.sack_bits,)))
    _append(payload, OPT_WINDOW_PACKETS, bytes((options.window_packets,)))
    return bytes(payload)


def decode(payload: bytes) -> NegotiatedOptions | None:
    """Decode an option payload; return ``None`` for an empty legacy payload."""

    if not payload:
        return None
    if len(payload) < 1 or payload[0] != OPTIONS_VERSION:
        raise OptionError("unsupported options version")

    values: dict[int, int] = {}
    offset = 1
    while offset < len(payload):
        if offset + 2 > len(payload):
            raise OptionError("truncated option header")
        option_type = payload[offset]
        length = payload[offset + 1]
        offset += 2
        if offset + length > len(payload):
            raise OptionError("truncated option value")
        value = payload[offset : offset + length]
        offset += length
        if option_type == OPT_MAX_PAYLOAD and length == 2:
            values[option_type] = struct.unpack("!H", value)[0]
        elif option_type == OPT_RECEIVE_BUFFER and length == 4:
            values[option_type] = struct.unpack("!I", value)[0]
        elif option_type in (
            OPT_ARQ_MODE,
            OPT_CC_MODE,
            OPT_SACK_BITS,
            OPT_WINDOW_PACKETS,
        ) and length == 1:
            values[option_type] = value[0]
        else:
            raise OptionError("unknown option type or wrong length")

    if OPT_MAX_PAYLOAD not in values:
        raise OptionError("missing max_payload option")
    max_payload = values[OPT_MAX_PAYLOAD]
    if max_payload < 1:
        raise OptionError("invalid max_payload")
    arq_mode = values.get(OPT_ARQ_MODE, ARQ_STOP_AND_WAIT)
    if arq_mode not in ARQ_ID_TO_NAME:
        raise OptionError("invalid ARQ mode")
    cc_mode = values.get(OPT_CC_MODE, CC_RENO)
    if cc_mode not in CC_ID_TO_NAME:
        raise OptionError("invalid congestion-control mode")
    sack_bits = values.get(OPT_SACK_BITS, SACK_BITS)
    if sack_bits not in (0, SACK_BITS):
        raise OptionError("invalid SACK width")
    window_packets = values.get(OPT_WINDOW_PACKETS, 32)
    if not 1 <= window_packets <= 255:
        raise OptionError("invalid window_packets")
    return NegotiatedOptions(
        max_payload=max_payload,
        receive_buffer_bytes=values.get(OPT_RECEIVE_BUFFER, 65536),
        arq_mode=arq_mode,
        cc_mode=cc_mode,
        sack_bits=sack_bits,
        window_packets=window_packets,
    )


def negotiate(local: NegotiatedOptions, peer: NegotiatedOptions | None) -> NegotiatedOptions:
    """Return the intersection of two option sets.

    The ARQ mode is a hard requirement: a GBN receiver cannot correctly
    interpret a Selective Repeat sender, so mismatches fail the handshake
    instead of silently falling back to a different protocol.
    """

    if peer is None:
        return local
    if local.arq_mode != peer.arq_mode:
        raise OptionError("ARQ mode mismatch")
    max_payload = min(local.max_payload, peer.max_payload)
    receive_buffer = min(local.receive_buffer_bytes, peer.receive_buffer_bytes)
    # A receiver whose buffer is smaller than one maximum segment would
    # advertise a window that can never fit a full packet. The negotiating
    # sides cannot fix each other's buffer, so shrink the shared MSS instead:
    # that keeps the advertised window usable by at least one segment.
    if receive_buffer < max_payload:
        max_payload = max(1, receive_buffer)
    return NegotiatedOptions(
        max_payload=max_payload,
        receive_buffer_bytes=receive_buffer,
        arq_mode=local.arq_mode,
        cc_mode=min(local.cc_mode, peer.cc_mode),
        sack_bits=min(local.sack_bits, peer.sack_bits),
        window_packets=min(local.window_packets, peer.window_packets),
    )
