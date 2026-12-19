"""Expose byte exchanges without exposing the simulated world."""

from dataclasses import dataclass
from typing import Protocol


@dataclass(frozen=True, slots=True)
class Delivered:
    """Return raw bytes, their exchange window and the peer identity."""

    body: bytes
    started_at: int
    arrived_at: int
    peer_endpoint: str


@dataclass(frozen=True, slots=True)
class TimedOut:
    """Return the exchange window without revealing where the loss occurred."""

    started_at: int
    ended_at: int


class Transport(Protocol):
    """Expose only the two wire exchanges to caller-side code."""

    def send_write(self, credential: str, body: bytes) -> Delivered | TimedOut:
        """Send one write exchange."""
        ...

    def send_query(self, credential: str, body: bytes) -> Delivered | TimedOut:
        """Send one query exchange."""
        ...
