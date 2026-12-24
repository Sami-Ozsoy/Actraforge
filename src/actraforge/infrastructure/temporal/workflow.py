"""Interpret the deterministic action run loop using Temporal activities."""

from datetime import timedelta
from typing import assert_never

from temporalio import workflow
from temporalio.common import RetryPolicy
from temporalio.exceptions import ActivityError, ApplicationError, TemporalError

with workflow.unsafe.imports_passed_through():
    from actraforge.domain import (
        AbortSendStep,
        DispatchStep,
        EvaluateStep,
        FinishedStep,
        ReconcileStep,
        RunPolicy,
        RunProgress,
        SealStep,
        StartSendStep,
        StopStep,
        WaitStep,
        record_step,
    )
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

_POLICY = RunPolicy(poll_interval_ms=1000, max_waits=120, resend_before_reconcile=False)
_SEND_RETRY = RetryPolicy(maximum_attempts=1)
_RETRY = RetryPolicy(
    maximum_attempts=5,
    initial_interval=timedelta(seconds=1),
    backoff_coefficient=2,
    maximum_interval=timedelta(seconds=10),
)


async def _execute[T](name: str, message: object, expected: type[T]) -> T:
    is_send = name == "send"
    result = await workflow.execute_activity(
        name,
        dumps(message),
        result_type=str,
        retry_policy=_SEND_RETRY if is_send else _RETRY,
        start_to_close_timeout=timedelta(seconds=60 if is_send else 30),
    )
    return loads(result, expected)


async def _send(request: SendInput) -> ActivityResult:
    try:
        return await _execute("send", request, ActivityResult)
    except ActivityError as error:
        cause = error.cause
        if isinstance(cause, ApplicationError) and cause.type in {
            "RequestHashMismatch",
            "ClockSkewRefused",
            "SendDefect",
            "EvidenceIdConflict",
            "EvidenceTenantMismatch",
            "CodecError",
        }:
            raise
        return ActivityResult(StepStatus.CURRENT, None, True)


@workflow.defn
class ActionWorkflow:
    """Run one action using the sequence returned by each command transaction."""

    @workflow.run
    async def run(self, encoded: str) -> None:
        """Claim the action and interpret steps until the domain finishes or stops."""
        try:
            action = loads(encoded, ActionInput)
            if action.workflow_id != workflow.info().workflow_id:
                raise ApplicationError("Workflow input does not match its ID", non_retryable=True)
            await self._run(action)
        except TemporalError:
            # Keep Temporal's workflow-task behavior for nondeterminism.
            raise
        except Exception as error:
            name = type(error).__name__
            raise ApplicationError(name, type=name, non_retryable=True) from None

    async def _run(self, action: ActionInput) -> None:
        token = str(workflow.uuid4())
        claim = await _execute("claim", RunInput(action, token), ActivityResult)
        if claim.status is StepStatus.NOT_CLAIMED:
            return
        sequence = claim.sequence
        progress = RunProgress()
        stalled = 0
        while True:
            run = RunInput(action, token, sequence)
            answer = await _execute("step", StepInput(run, progress, _POLICY), StepResult)
            result, step = answer.result, answer.step
            if result.status is StepStatus.NOT_CLAIMED:
                return
            sequence = result.sequence
            advanced = False
            applied = result.applied
            if result.status is not StepStatus.STALE:
                match step:
                    case FinishedStep() | StopStep():
                        record_step(progress, step, applied)
                        return
                    case ReconcileStep(wait_ms):
                        result = await _execute(
                            "reconcile", RunInput(action, token, sequence), ActivityResult
                        )
                        if result.status is StepStatus.CURRENT:
                            sequence = result.sequence
                            await workflow.sleep(timedelta(milliseconds=wait_ms))
                            advanced = True
                            result = await _execute(
                                "observe", RunInput(action, token, sequence), ActivityResult
                            )
                        applied = result.status is StepStatus.CURRENT
                    case WaitStep(wait_ms):
                        await workflow.sleep(timedelta(milliseconds=wait_ms))
                        advanced = True
                    case StartSendStep(attempt_id):
                        result = await _send(
                            SendInput(RunInput(action, token, sequence), attempt_id)
                        )
                        applied = result.applied
                        # A pre-start infrastructure failure returns neither an effect nor a fence.
                        advanced = applied or (
                            result.status is StepStatus.CURRENT and result.sequence is not None
                        )
                    case EvaluateStep() | SealStep() | AbortSendStep() | DispatchStep():
                        advanced = applied
                    case None:
                        raise ApplicationError("Step activity returned no step", non_retryable=True)
                    case _:
                        assert_never(step)
            if result.status is StepStatus.NOT_CLAIMED:
                return
            sequence = result.sequence
            if step is not None and (
                not isinstance(step, ReconcileStep) or result.status is StepStatus.CURRENT
            ):
                progress = record_step(progress, step, applied, answer.attempt_id)
            stalled = 0 if advanced or result.command_committed else stalled + 1
            if stalled > 10:
                raise ApplicationError("Action workflow made no progress", non_retryable=True)
