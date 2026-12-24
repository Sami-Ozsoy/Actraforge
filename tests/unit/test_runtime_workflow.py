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
    AbortSendStep,
    ActionResolution,
    DecisionKind,
    DispatchPlan,
    DispatchStep,
    EvaluateStep,
    FinishedStep,
    ReconcileStep,
    RunProgress,
    SealStep,
    StartSendStep,
    Step,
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
        "SendDefect",
        "EvidenceIdConflict",
        "EvidenceTenantMismatch",
        "CodecError",
    ],
)
def test_send_surfaces_fatal_failures(error_type: str, monkeypatch: pytest.MonkeyPatch) -> None:
    action = ActionInput("tenant", "action")
    error = _activity_error(error_type)

    async def execute(name: str, encoded: str, **kwargs: object) -> str:
        match name:
            case "claim":
                return dumps(ActivityResult(StepStatus.CURRENT, 1, True))
            case "step":
                return dumps(
                    StepResult(ActivityResult(StepStatus.CURRENT, 1), StartSendStep("attempt"))
                )
            case "send":
                assert loads(encoded, SendInput).attempt_id == "attempt"
                raise error
            case _:
                pytest.fail(f"Unexpected activity {name}")

    monkeypatch.setattr(workflow, "info", lambda: SimpleNamespace(workflow_id=action.workflow_id))
    monkeypatch.setattr(workflow, "uuid4", lambda: UUID(int=1))
    monkeypatch.setattr(workflow, "execute_activity", execute)
    with pytest.raises(ActivityError) as caught:
        asyncio.run(runtime.ActionWorkflow().run(dumps(action)))
    assert caught.value is error


@pytest.mark.parametrize(
    "step",
    [None, EvaluateStep(), SealStep(), AbortSendStep("attempt"), StartSendStep("attempt")],
    ids=["stale", "refused-evaluate", "refused-seal", "refused-abort", "send-before-start"],
)
def test_workflow_fails_after_eleven_steps_without_progress(
    step: Step | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    action = ActionInput("tenant", "action")
    seen: list[int | None] = []

    async def execute(name: str, encoded: str, **kwargs: object) -> str:
        if name == "claim":
            return dumps(ActivityResult(StepStatus.CURRENT, 1, True))
        if name == "send":
            assert isinstance(step, StartSendStep)
            return dumps(ActivityResult(StepStatus.CURRENT, None))
        assert name == "step"
        sequence = loads(encoded, StepInput).run.sequence
        seen.append(sequence)
        if step is None or sequence is None:
            return dumps(StepResult(ActivityResult(StepStatus.STALE, len(seen) + 1)))
        return dumps(StepResult(ActivityResult(StepStatus.CURRENT, sequence), step))

    monkeypatch.setattr(workflow, "info", lambda: SimpleNamespace(workflow_id=action.workflow_id))
    monkeypatch.setattr(workflow, "uuid4", lambda: UUID(int=1))
    monkeypatch.setattr(workflow, "execute_activity", execute)
    with pytest.raises(ApplicationError, match="made no progress") as caught:
        asyncio.run(runtime.ActionWorkflow().run(dumps(action)))
    assert caught.value.non_retryable
    if step is None:
        assert seen == list(range(1, 12))
    elif isinstance(step, StartSendStep):
        assert seen == [1, None, 3, None, 5, None, 7, None, 9, None, 11]
    else:
        assert seen == [1] * 11


@pytest.mark.parametrize("progress_kind", ["timer", "send", "refused-send", "reconcile", "command"])
def test_each_kind_of_progress_resets_the_workflow_bound(
    progress_kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    action = ActionInput("tenant", "action")
    stale = StepResult(ActivityResult(StepStatus.STALE, 1))
    current = ActivityResult(StepStatus.CURRENT, 1)
    # A completed send can lose its sequence after the write already started.
    # A rejection commits a command without applying the chosen dispatch step.
    send_step = StepResult(current, StartSendStep("attempt"))
    progress = {
        "timer": StepResult(current, WaitStep(0)),
        "send": send_step,
        "refused-send": send_step,
        "reconcile": StepResult(current, ReconcileStep(0)),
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
                if progress_kind == "refused-send":
                    return dumps(ActivityResult(StepStatus.CURRENT, 2))
                return dumps(ActivityResult(StepStatus.CURRENT, None, applied=True))
            case "reconcile" | "observe":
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
    assert timers == ([timedelta(0)] if progress_kind in {"timer", "reconcile"} else [])
    assert effects == {
        "send": ["send"],
        "refused-send": ["send"],
        "reconcile": ["reconcile", "observe"],
    }.get(progress_kind, [])


def test_workflow_leaves_nondeterminism_to_temporal(monkeypatch: pytest.MonkeyPatch) -> None:
    action = ActionInput("tenant", "action")
    error = workflow.NondeterminismError("injected replay failure")

    async def execute(*args: object, **kwargs: object) -> str:
        raise error

    monkeypatch.setattr(workflow, "info", lambda: SimpleNamespace(workflow_id=action.workflow_id))
    monkeypatch.setattr(workflow, "uuid4", lambda: UUID(int=1))
    monkeypatch.setattr(workflow, "execute_activity", execute)
    with pytest.raises(workflow.NondeterminismError) as caught:
        asyncio.run(runtime.ActionWorkflow().run(dumps(action)))
    assert caught.value is error


def test_workflow_converts_code_defects_to_non_retryable_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    action = ActionInput("tenant", "action")

    def uuid4() -> UUID:
        raise ValueError("injected workflow defect")

    monkeypatch.setattr(workflow, "info", lambda: SimpleNamespace(workflow_id=action.workflow_id))
    monkeypatch.setattr(workflow, "uuid4", uuid4)
    with pytest.raises(ApplicationError) as caught:
        asyncio.run(runtime.ActionWorkflow().run(dumps(action)))
    assert caught.value.type == "ValueError"
    assert caught.value.non_retryable
