"""Workflow and activity messages carried as codec JSON strings."""

from dataclasses import dataclass
from enum import StrEnum

from actraforge.domain import RunPolicy, RunProgress, Step
from actraforge.infrastructure import codec


class StepStatus(StrEnum):
    """Tell the workflow whether the activity used the expected action snapshot."""

    CURRENT = "current"
    STALE = "stale"
    NOT_CLAIMED = "not_claimed"


@dataclass(frozen=True, slots=True)
class ActionInput:
    """Identify the action in workflow and activity requests."""

    tenant_id: str
    action_id: str

    @property
    def workflow_id(self) -> str:
        """Return the unique Temporal workflow id for this action."""
        return f"action/{self.tenant_id}/{self.action_id}"


@dataclass(frozen=True, slots=True)
class RunInput:
    """Supply the run token and last known sequence to an activity."""

    action: ActionInput
    token: str
    sequence: int | None = None


@dataclass(frozen=True, slots=True)
class StepInput:
    """Supply the deterministic run progress and policy to the step chooser."""

    run: RunInput
    progress: RunProgress
    policy: RunPolicy


@dataclass(frozen=True, slots=True)
class SendInput:
    """Identify the attempt to start and send once."""

    run: RunInput
    attempt_id: str


@dataclass(frozen=True, slots=True)
class ActivityResult:
    """Return the state of the run fence and any known resulting sequence."""

    status: StepStatus
    sequence: int | None
    applied: bool = False
    command_committed: bool = False

    def __post_init__(self) -> None:
        object.__setattr__(self, "status", StepStatus(self.status))


@dataclass(frozen=True, slots=True)
class StepResult:
    """Return the chosen step and the result of its command, if any."""

    result: ActivityResult
    step: Step | None = None
    attempt_id: str | None = None


_RECORDS: codec.RecordEncoders = dict(
    (
        codec.record_encoder(
            ActionInput,
            lambda v: {
                "tenant_id": v.tenant_id,
                "action_id": v.action_id,
            },
        ),
        codec.record_encoder(
            RunInput,
            lambda v: {
                "action": v.action,
                "token": v.token,
                "sequence": v.sequence,
            },
        ),
        codec.record_encoder(
            StepInput,
            lambda v: {
                "run": v.run,
                "progress": v.progress,
                "policy": v.policy,
            },
        ),
        codec.record_encoder(
            SendInput,
            lambda v: {
                "run": v.run,
                "attempt_id": v.attempt_id,
            },
        ),
        codec.record_encoder(
            ActivityResult,
            lambda v: {
                "status": v.status.value,
                "sequence": v.sequence,
                "applied": v.applied,
                "command_committed": v.command_committed,
            },
        ),
        codec.record_encoder(
            StepResult,
            lambda v: {
                "result": v.result,
                "step": v.step,
                "attempt_id": v.attempt_id,
            },
        ),
    )
)


def dumps(value: object) -> str:
    """Encode a workflow or activity message."""
    return codec.dumps(value, records=_RECORDS)


def loads[T](value: str, expected: type[T]) -> T:
    """Decode a workflow or activity message with the expected type."""
    return codec.loads(value, expected, records=_RECORDS)
