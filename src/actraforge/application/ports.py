"""Target exchanges used by the action run loop."""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Protocol

from actraforge.domain import (
    ActionDefinition,
    AttemptRecord,
    CanonicalObject,
    CanonicalValue,
    EvidenceRecord,
    ResourceKey,
)


class TargetAdapter(Protocol):
    """Render requests and translate target exchanges into domain evidence."""

    def render(
        self,
        definition: ActionDefinition,
        resource_key: ResourceKey,
        payload: CanonicalValue,
        operation_key: str,
        expires_at: int | None = None,
    ) -> CanonicalObject:
        """Render the request at the recorded operation key and expiry."""
        ...

    def write(
        self,
        definition: ActionDefinition,
        resource: ResourceKey,
        payload: CanonicalValue,
        attempt: AttemptRecord,
    ) -> EvidenceRecord:
        """Send one recorded attempt and return request-bound evidence."""
        ...

    def read_state(self, resource: ResourceKey, action_id: str) -> tuple[EvidenceRecord, ...]:
        """Read the goal resource."""
        ...

    def operation_status(
        self, resource: ResourceKey, key: str, action_id: str
    ) -> tuple[EvidenceRecord, ...]:
        """Read the status of an operation."""
        ...

    def effect_events(
        self, resource: ResourceKey, key: str, action_id: str
    ) -> tuple[EvidenceRecord, ...]:
        """Read completed effects for an operation."""
        ...


@dataclass(frozen=True, slots=True)
class SendDeadline:
    """Require both worker clocks to remain before their send cutoffs."""

    monotonic_deadline: float
    wall_deadline_ms: int
    monotonic: Callable[[], float]
    wall_ms: Callable[[], int]

    def passed(self) -> bool:
        """Refuse connection at or beyond either deadline."""
        return (
            self.monotonic() >= self.monotonic_deadline or self.wall_ms() >= self.wall_deadline_ms
        )
