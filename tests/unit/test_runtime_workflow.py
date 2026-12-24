"""Verify workflow interpretation and send-failure handling without a server."""

import asyncio
from datetime import timedelta
from types import SimpleNamespace
from uuid import UUID

import pytest
from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, RetryState

from actraforge.domain import (
    ActionResolution,
    DecisionKind,
    DispatchPlan,
    DispatchStep,
    FinishedStep,
    ReconcileStep,
    RunProgress,
    StartSendStep,
    WaitStep,
)
from actraforge.infrastructure.temporal import workflow as runtime
from actraforge.infrastructure.temporal.messages import (
    ActionInput,
    ActivityResult,
    RunInput,
    SendInput,
    StepInput,
    StepResult,
    StepStatus,
    dumps,
    loads,
)


def _activity_error(error_type: str) -> ActivityError:
    error = ActivityError(
        "activity failed",
        scheduled_event_id=1,
        started_event_id=2,
        identity="worker",
        activity_type="send",
        activity_id="send-id",
        retry_state=RetryState.MAXIMUM_ATTEMPTS_REACHED,
    )
    error.__cause__ = ApplicationError("injected failure", type=error_type, non_retryable=True)
    return error


def test_send_failure_recovers_sequence_and_reconciles(monkeypatch: pytest.MonkeyPatch) -> None:
    action = ActionInput("tenant", "action")
    token = str(UUID(int=10))
    calls: list[tuple[str, int | None]] = []
    timers: list[timedelta] = []

    async def execute(
        name: str,
        message: str,
        *,
        result_type: type[str],
        retry_policy: RetryPolicy,
        start_to_close_timeout: timedelta,
    ) -> str:
        match name:
            case "step":
                request = loads(message, StepInput)
                run = request.run
            case "send":
                send = loads(message, SendInput)
                assert send.attempt_id == "attempt"
                run = send.run
            case _:
                run = loads(message, RunInput)
        assert result_type is str
        assert run.action == action
        assert run.token == token
        assert retry_policy.maximum_attempts == (1 if name == "send" else 5)
        assert start_to_close_timeout == timedelta(seconds=60 if name == "send" else 30)
        if name != "send":
            assert retry_policy.initial_interval == timedelta(seconds=1)
            assert retry_policy.backoff_coefficient == 2
            assert retry_policy.maximum_interval == timedelta(seconds=10)
        calls.append((name, run.sequence))
        match len(calls):
            case 1:
                return dumps(ActivityResult(StepStatus.CURRENT, 3, True))
            case 2:
                assert request.progress == RunProgress()
                return dumps(
                    StepResult(
                        ActivityResult(StepStatus.CURRENT, 4, True),
                        DispatchStep(DispatchPlan(DecisionKind.DISPATCH)),
                        "attempt",
                    )
                )
            case 3:
                assert request.progress.pending_send == "attempt"
                return dumps(
                    StepResult(
                        ActivityResult(StepStatus.CURRENT, 4),
                        StartSendStep("attempt"),
                    )
                )
            case 4:
                raise _activity_error("ConnectionError")
            case 5:
                assert request.progress.pending_send is None
                assert request.progress.after_send
                return dumps(StepResult(ActivityResult(StepStatus.STALE, 5)))
            case 6:
                return dumps(StepResult(ActivityResult(StepStatus.CURRENT, 5), ReconcileStep(0)))
            case 7:
                return dumps(ActivityResult(StepStatus.CURRENT, 5))
            case 8:
                return dumps(ActivityResult(StepStatus.CURRENT, 6, True))
            case 9:
                assert request.progress.observed
                return dumps(
                    StepResult(
                        ActivityResult(StepStatus.CURRENT, 6),
                        FinishedStep(ActionResolution.VERIFIED),
                    )
                )
            case _:
                pytest.fail(f"Unexpected command {name}")

    async def sleep(duration: timedelta) -> None:
        timers.append(duration)

    monkeypatch.setattr(workflow, "info", lambda: SimpleNamespace(workflow_id=action.workflow_id))
    monkeypatch.setattr(workflow, "uuid4", lambda: UUID(int=10))
    monkeypatch.setattr(workflow, "execute_activity", execute)
    monkeypatch.setattr(workflow, "sleep", sleep)
    asyncio.run(runtime.ActionWorkflow().run(dumps(action)))
    assert calls == [
        ("claim", None),
        ("step", 3),
        ("step", 4),
        ("send", 4),
        ("step", None),
        ("step", 5),
        ("reconcile", 5),
        ("observe", 5),
        ("step", 6),
    ]
    assert timers == [timedelta(0)]


@pytest.mark.parametrize(
    "error_type",
    [
        "RequestHashMismatch",
        "ClockSkewRefused",
        "EvidenceIdConflict",
        "EvidenceTenantMismatch",
        "CodecError",
    ],
)
def test_send_surfaces_fatal_failures(error_type: str, monkeypatch: pytest.MonkeyPatch) -> None:
    error = _activity_error(error_type)

    async def execute(*args: object, **kwargs: object) -> str:
        raise error

    monkeypatch.setattr(workflow, "execute_activity", execute)
    with pytest.raises(ActivityError) as caught:
        asyncio.run(
            runtime._send(SendInput(RunInput(ActionInput("tenant", "action"), "token"), "a"))
        )
    assert caught.value is error


def test_workflow_fails_after_eleven_stale_steps(monkeypatch: pytest.MonkeyPatch) -> None:
    action = ActionInput("tenant", "action")
    seen: list[int | None] = []

    async def execute(name: str, encoded: str, **kwargs: object) -> str:
        if name == "claim":
            return dumps(ActivityResult(StepStatus.CURRENT, 1, True))
        seen.append(loads(encoded, StepInput).run.sequence)
        return dumps(StepResult(ActivityResult(StepStatus.STALE, len(seen) + 1)))

    monkeypatch.setattr(workflow, "info", lambda: SimpleNamespace(workflow_id=action.workflow_id))
    monkeypatch.setattr(workflow, "uuid4", lambda: UUID(int=1))
    monkeypatch.setattr(workflow, "execute_activity", execute)
    with pytest.raises(ApplicationError, match="made no progress") as caught:
        asyncio.run(runtime.ActionWorkflow().run(dumps(action)))
    assert caught.value.non_retryable
    assert seen == list(range(1, 12))


@pytest.mark.parametrize("progress_kind", ["timer", "effect", "command"])
def test_each_kind_of_progress_resets_the_workflow_bound(
    progress_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    action = ActionInput("tenant", "action")
    stale = StepResult(ActivityResult(StepStatus.STALE, 1))
    current = ActivityResult(StepStatus.CURRENT, 1)
    # A completed send can return without committing a command or running a timer.
    # A rejection commits a command without applying the chosen dispatch step.
    progress = {
        "timer": StepResult(current, WaitStep(0)),
        "effect": StepResult(current, StartSendStep("attempt")),
        "command": StepResult(
            ActivityResult(StepStatus.CURRENT, 2, command_committed=True),
            DispatchStep(DispatchPlan(DecisionKind.DISPATCH)),
        ),
    }[progress_kind]
    steps = iter([*[stale] * 10, progress, *[stale] * 11])
    steps_seen = 0
    effects: list[str] = []
    timers: list[timedelta] = []

    async def execute(name: str, encoded: str, **kwargs: object) -> str:
        nonlocal steps_seen
        match name:
            case "claim":
                return dumps(ActivityResult(StepStatus.CURRENT, 1, True))
            case "step":
                steps_seen += 1
                return dumps(next(steps))
            case "send":
                effects.append(name)
                return dumps(current)
            case _:
                pytest.fail(f"Unexpected activity {name}")

    async def sleep(duration: timedelta) -> None:
        timers.append(duration)

    monkeypatch.setattr(workflow, "info", lambda: SimpleNamespace(workflow_id=action.workflow_id))
    monkeypatch.setattr(workflow, "uuid4", lambda: UUID(int=1))
    monkeypatch.setattr(workflow, "execute_activity", execute)
    monkeypatch.setattr(workflow, "sleep", sleep)
    with pytest.raises(ApplicationError, match="made no progress"):
        asyncio.run(runtime.ActionWorkflow().run(dumps(action)))
    assert steps_seen == 22
    assert timers == ([timedelta(0)] if progress_kind == "timer" else [])
    assert effects == (["send"] if progress_kind == "effect" else [])
