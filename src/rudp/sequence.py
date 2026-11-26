"""Modulo-2^32 sequence-number operations."""

from .constants import SEQUENCE_HALF_RANGE, SEQUENCE_MODULUS


def add(sequence: int, amount: int = 1) -> int:
    """Advance a sequence number with 32-bit wraparound."""

    return (sequence + amount) % SEQUENCE_MODULUS


def distance(start: int, end: int) -> int:
    """Return the forward distance from *start* to *end*."""

    return (end - start) % SEQUENCE_MODULUS


def before(left: int, right: int) -> bool:
    """Return whether *left* precedes *right* in the sequence space."""

    return 0 < distance(left, right) < SEQUENCE_HALF_RANGE


def before_or_equal(left: int, right: int) -> bool:
    """Return whether *left* precedes or equals *right*."""

    return left == right or before(left, right)


def in_window(sequence: int, start: int, size: int) -> bool:
    """Return whether *sequence* belongs to ``[start, start + size)``."""

    return distance(start, sequence) < size
