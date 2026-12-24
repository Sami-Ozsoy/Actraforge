"""Choose and track the next step of a claimed action."""

from dataclasses import dataclass, replace
from enum import StrEnum
from typing import Final, assert_never

from .outcome import ActionAxes, ActionResolution, write_permitted
from .recovery import AttemptOutcome, DecisionKind, RecoveryContext, decide_after_attempt
from .state_machine import (
    ActionState,
    Lifecycle,
    RecordEvaluation,
    RecordSendStarted,
    RefusalCode,
    ReservationState,
    Seal,
    SendState,
    TransitionContext,
    apply,
    axes_of,
)

SEND_ABORT_REFUSALS: Final = (
    RefusalCode.RESERVATION_RELEASED,
    RefusalCode.CANCELLATION_REQUESTED,
    RefusalCode.REJECTION_RECORDED,
    RefusalCode.WRITE_NOT_PERMITTED,
    RefusalCode.SEND_CUTOFF_PASSED,
)


class NextStepError(ValueError):
    """Signal a violated run loop precondition or inconsistent decision."""


@dataclass(frozen=True, slots=True)
class RunPolicy:
    """Set wait limits and whether to exercise a permitted resend first."""

    poll_interval_ms: int = 1000
    max_waits: int | None = 5
    resend_before_reconcile: bool = False

    def __post_init__(self) -> None:
        """Reject invalid wait settings and resend flags."""
        if type(self.poll_interval_ms) is not int or self.poll_interval_ms < 0:
            raise ValueError("poll_interval_ms must be a nonnegative integer")
        if self.max_waits is not None and (type(self.max_waits) is not int or self.max_waits < 0):
            raise ValueError("max_waits must be a nonnegative integer or None")
        if type(self.resend_before_reconcile) is not bool:
            raise ValueError("resend_before_reconcile must be a bool")


@dataclass(frozen=True, slots=True)
class RunProgress:
    """Keep orchestration progress for this claiming run."""

    observed: bool = False
    reconcile_due: bool = True
    after_send: bool = False
    pending_send: str | None = None
    send_paused: bool = False
    waits_used: int = 0


class StopReason(StrEnum):
    """Explain why the loop stops with the action unsealed."""

    WAITS_EXHAUSTED = "WAITS_EXHAUSTED"
    IN_REVIEW = "IN_REVIEW"


@dataclass(frozen=True, slots=True)
class DispatchPlan:
    """Describe a new operation or carry the original key and expiry for a resend."""

    kind: DecisionKind
    operation_key: str | None = None
    expires_at: int | None = None


@dataclass(frozen=True, slots=True)
class FinishedStep:
    """Finish the run with the action's sealed resolution."""

    resolution: ActionResolution


@dataclass(frozen=True, slots=True)
class StopStep:
    """Stop the run without sealing the action."""

    reason: StopReason


@dataclass(frozen=True, slots=True)
class EvaluateStep:
    """Record an updated evaluation of the evidence snapshot."""


@dataclass(frozen=True, slots=True)
class ReconcileStep:
    """Query operations, wait for settling, read the goal and record evaluation."""

    wait_ms: int


@dataclass(frozen=True, slots=True)
class SealStep:
    """Seal a terminal machine resolution."""


@dataclass(frozen=True, slots=True)
class DispatchStep:
    """Record an intent with the planned operation key and expiry."""

    plan: DispatchPlan


@dataclass(frozen=True, slots=True)
class StartSendStep:
    """Commit send start before sending once and evaluating the result."""

    attempt_id: str


@dataclass(frozen=True, slots=True)
class AbortSendStep:
    """Record an intent as aborted before any send starts."""

    attempt_id: str


@dataclass(frozen=True, slots=True)
class WaitStep:
    """Wait before the next reconciliation."""

    wait_ms: int


type Step = (
    FinishedStep
    | StopStep
    | EvaluateStep
    | ReconcileStep
    | SealStep
    | DispatchStep
    | StartSendStep
    | AbortSendStep
    | WaitStep
)


def dispatch_plan(state: ActionState, axes: ActionAxes) -> DispatchPlan:
    """Plan the operation identity of a permitted dispatch under §5."""
    if not write_permitted(axes):
        raise NextStepError("Dispatch plan requires write permission")
    decision = decide_after_attempt(
        RecoveryContext(axes.history, axes.retry_safety, axes.idempotency_window)
    ).kind
    match decision:
        case DecisionKind.DISPATCH | DecisionKind.NEW_ATTEMPT:
            return DispatchPlan(decision)
        case DecisionKind.RETRY_SAME_OPERATION_KEY:
            if not state.attempts:
                raise NextStepError("Resend requires an earlier attempt")
            latest = state.attempts[-1].record
            return DispatchPlan(decision, latest.operation_key, latest.expires_at)
        case DecisionKind.PROCEED_TO_VERIFY | DecisionKind.RECONCILE | DecisionKind.STOP:
            raise NextStepError(f"Write permission disagrees with {decision}")
        case _:
            assert_never(decision)


def next_step(
    state: ActionState, context: TransitionContext, progress: RunProgress, policy: RunPolicy
) -> Step:
    """Return the first matching step under §4 without committing a command."""
    match state.lifecycle:
        case Lifecycle.PENDING | Lifecycle.START_REQUESTED:
            raise NextStepError("The action must be claimed before entering the run loop")
        case Lifecycle.CLOSED:
            if state.sealed is None:
                raise NextStepError("A closed action requires a sealed resolution")
            return FinishedStep(state.sealed)
        case Lifecycle.REVIEW:
            return StopStep(StopReason.IN_REVIEW)
        case Lifecycle.RUNNING:
            token = state.claim_token
            if token is None:
                raise NextStepError("A running action requires a claim token")
        case _:
            assert_never(state.lifecycle)

    latest = state.attempts[-1] if state.attempts else None
    if latest is not None and latest.send is SendState.INTENT:
        if apply(state, RecordEvaluation(), context).event is not None:
            return EvaluateStep()
        attempt_id = latest.record.attempt_id
        if progress.pending_send != attempt_id:
            return AbortSendStep(attempt_id)
        start = apply(state, RecordSendStarted(token, attempt_id), context)
        if start.event is not None:
            return StartSendStep(attempt_id)
        if start.code in SEND_ABORT_REFUSALS:
            return AbortSendStep(attempt_id)
        raise NextStepError(f"RecordSendStarted returned {start.code}")

    if progress.reconcile_due and not (
        progress.after_send
        and policy.resend_before_reconcile
        and latest is not None
        and latest.assessment.outcome is AttemptOutcome.UNKNOWN
        and write_permitted(axes_of(state, context))
    ):
        return ReconcileStep(context.definition.settle_ms if progress.observed else 0)
    if apply(state, RecordEvaluation(), context).event is not None:
        return EvaluateStep()
    if apply(state, Seal(token), context).event is not None:
        return SealStep()
    if not progress.send_paused and state.reservation is not ReservationState.RELEASED:
        axes = axes_of(state, context)
        if write_permitted(axes):
            return DispatchStep(dispatch_plan(state, axes))
    if policy.max_waits is None or progress.waits_used < policy.max_waits:
        return WaitStep(policy.poll_interval_ms)
    return StopStep(StopReason.WAITS_EXHAUSTED)


def record_step(
    progress: RunProgress, step: Step, applied: bool, attempt_id: str | None = None
) -> RunProgress:
    """Update this run's progress from the effect or command result under §6."""
    match step:
        case ReconcileStep():
            return replace(progress, observed=True, reconcile_due=False, after_send=False)
        case DispatchStep():
            if applied:
                if attempt_id is None:
                    raise NextStepError("An applied dispatch requires an attempt id")
                return replace(
                    progress, pending_send=attempt_id, reconcile_due=False, after_send=False
                )
            return replace(progress, send_paused=True, reconcile_due=True)
        case StartSendStep():
            if applied:
                return replace(
                    progress,
                    pending_send=None,
                    send_paused=False,
                    reconcile_due=True,
                    after_send=True,
                )
            return progress
        case AbortSendStep():
            if applied:
                return replace(progress, pending_send=None, send_paused=True, reconcile_due=True)
            return replace(progress, pending_send=None)
        case WaitStep():
            return replace(
                progress, waits_used=progress.waits_used + 1, send_paused=False, reconcile_due=True
            )
        case EvaluateStep() | SealStep() | FinishedStep() | StopStep():
            return progress
        case _:
            assert_never(step)
