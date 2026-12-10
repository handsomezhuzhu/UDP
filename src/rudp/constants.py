"""Wire-level constants for the reliable UDP protocol."""

MAGIC = 0x5255
VERSION = 1
HEADER_SIZE = 44
MAX_PAYLOAD = 1200
# Largest payload a UDP datagram can carry: 65507 bytes of UDP data minus
# the fixed header. The codec accepts up to this; the recommended 1200 is a
# configuration default that avoids IP fragmentation.
WIRE_MAX_PAYLOAD = 65507 - HEADER_SIZE
MAX_DATAGRAM_SIZE = HEADER_SIZE + MAX_PAYLOAD
# recvfrom() must be given room for the largest datagram the peer may
# send, otherwise the OS truncates it (and on Windows raises WSAEMSGSIZE).
# Using the wire limit keeps the codec independent of the configured MSS.
RECV_BUFFER_SIZE = HEADER_SIZE + WIRE_MAX_PAYLOAD
SACK_BITS = 32
SEQUENCE_MODULUS = 1 << 32
SEQUENCE_HALF_RANGE = 1 << 31

FLAG_SYN = 0x01
FLAG_ACK = 0x02
FLAG_DATA = 0x04
FLAG_FIN = 0x08
FLAG_RST = 0x10
FLAG_PROBE = 0x20
FLAG_META = 0x40
FLAG_KEEPALIVE = 0x80

KNOWN_FLAGS = (
    FLAG_SYN
    | FLAG_ACK
    | FLAG_DATA
    | FLAG_FIN
    | FLAG_RST
    | FLAG_PROBE
    | FLAG_META
    | FLAG_KEEPALIVE
)

ARQ_STOP_AND_WAIT = 0
ARQ_GO_BACK_N = 1
ARQ_SELECTIVE_REPEAT = 2

CC_NONE = 0
CC_TAHOE = 1
CC_RENO = 2
