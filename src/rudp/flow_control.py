"""Receiver-side flow-control state."""

from __future__ import annotations


class ReceiveWindow:
    """Track receive-buffer occupancy and the advertised byte window."""

    def __init__(self, capacity_bytes: int) -> None:
        if capacity_bytes < 1:
            raise ValueError("receive capacity must be positive")
        self.capacity_bytes = capacity_bytes
        self.buffered_bytes = 0

    @property
    def available_bytes(self) -> int:
        return self.capacity_bytes - self.buffered_bytes

    @property
    def advertised_window(self) -> int:
        return max(0, self.available_bytes)

    def reserve(self, byte_count: int) -> bool:
        """Reserve buffer space for a received segment.

        Returns ``False`` when the sender would exceed the advertised window.
        The caller has already accepted the data at that point, so the normal
        response is to count a protocol violation and keep the window pinned
        at zero rather than to drop a segment that was already stored.
        """

        if byte_count < 0:
            raise ValueError("byte_count cannot be negative")
        if byte_count > self.available_bytes:
            return False
        self.buffered_bytes += byte_count
        return True

    def force_reserve(self, byte_count: int) -> None:
        """Account for accepted data even if it overflows the window."""

        if byte_count < 0:
            raise ValueError("byte_count cannot be negative")
        self.buffered_bytes += byte_count

    def consume(self, byte_count: int) -> None:
        """Release bytes after the application consumes delivered data."""

        if byte_count < 0 or byte_count > self.buffered_bytes:
            raise ValueError("cannot consume more bytes than buffered")
        self.buffered_bytes -= byte_count
