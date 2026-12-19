"""Independent, append-only observations of the simulated world."""

from collections.abc import Callable
from dataclasses import dataclass
from enum import StrEnum


class TruthKind(StrEnum):
    """Identify what actually happened at the transport or target."""

    WRITE_SENT = "WRITE_SENT"
    REQUEST_LOST = "REQUEST_LOST"
    WRITE_REFUSED = "WRITE_REFUSED"
    DUPLICATE_SUPPRESSED = "DUPLICATE_SUPPRESSED"
    WRITE_ACCEPTED = "WRITE_ACCEPTED"
    EFFECT_APPLIED = "EFFECT_APPLIED"
    RESPONSE_LOST = "RESPONSE_LOST"
    REQUEST_DELAYED = "REQUEST_DELAYED"
    REQUEST_DUPLICATED = "REQUEST_DUPLICATED"
    COMMAND_QUEUED = "COMMAND_QUEUED"
    COMMAND_EXPIRED = "COMMAND_EXPIRED"
    SUCCESS_WITHOUT_EFFECT = "SUCCESS_WITHOUT_EFFECT"


@dataclass(frozen=True, slots=True)
class TruthEntry:
    """Record one fact without using any runtime evidence type."""

    sequence: int
    at: int
    kind: TruthKind
    write_number: int
    tenant_id: str | None
    device_id: str | None
    operation_key: str | None
    detail: str | None


class GroundTruth:
    """Keep the simulator's actual history and expose immutable snapshots."""

    def __init__(self, flush_due: Callable[[], None] | None = None) -> None:
        self._entries: list[TruthEntry] = []
        self._flush_due = flush_due

    def snapshot(self) -> tuple[TruthEntry, ...]:
        """Complete due effects and return a copy of the history."""
        if self._flush_due is not None:
            self._flush_due()
        return tuple(self._entries)

    def _append(
        self,
        at: int,
        kind: TruthKind,
        write_number: int,
        *,
        tenant_id: str | None = None,
        device_id: str | None = None,
        operation_key: str | None = None,
        detail: str | None = None,
    ) -> None:
        if self._flush_due is not None:
            self._flush_due()
        if self._entries and at < self._entries[-1].at:
            raise ValueError("Ground truth timestamps must be nondecreasing")
        self._entries.append(
            TruthEntry(
                len(self._entries) + 1,
                at,
                kind,
                write_number,
                tenant_id,
                device_id,
                operation_key,
                detail,
            )
        )
