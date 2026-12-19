"""Order all future events of a simulated world."""

from collections.abc import Callable
from dataclasses import dataclass
from heapq import heappop, heappush
from itertools import count


@dataclass(slots=True)
class ScheduledEvent:
    """Hold a callback until it runs or is cancelled."""

    callback: Callable[[int], None] | None

    def cancel(self) -> None:
        """Remove the callback from future execution."""
        self.callback = None


class Schedule:
    """Run events in due-time and insertion order, including newly due events."""

    def __init__(self) -> None:
        self._events: list[tuple[int, int, ScheduledEvent]] = []
        self._order = count()
        self._running = False

    def add(self, due: int, callback: Callable[[int], None]) -> ScheduledEvent:
        """Schedule a callback that receives its due time."""
        event = ScheduledEvent(callback)
        heappush(self._events, (due, next(self._order), event))
        return event

    @property
    def next_due(self) -> int | None:
        """Return the time of the next event, if any."""
        while self._events and self._events[0][2].callback is None:
            heappop(self._events)
        return self._events[0][0] if self._events else None

    def run_due(self, through: int) -> None:
        """Run all events due through the given time."""
        if self._running:
            return
        self._running = True
        try:
            while (next_due := self.next_due) is not None and next_due <= through:
                due, _, event = heappop(self._events)
                if event.callback is not None:
                    event.callback(due)
        finally:
            self._running = False
