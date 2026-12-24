"""Manual runtime time shared by the caller and target."""

from dataclasses import dataclass
from typing import Protocol


class Clock(Protocol):
    """Expose runtime time in integer milliseconds."""

    @property
    def now(self) -> int:
        """Return the current runtime time."""
        ...


@dataclass(slots=True)
class ManualClock:
    """Advance integer milliseconds only when directed by the simulation."""

    _now: int = 0

    @property
    def now(self) -> int:
        """Return the current runtime time."""
        return self._now

    def advance(self, milliseconds: int) -> None:
        """Move time forward by a nonnegative number of milliseconds."""
        if type(milliseconds) is not int or milliseconds < 0:
            raise ValueError("Clock advances must be nonnegative integer milliseconds")
        self._now += milliseconds
