"""Exercise every decision and progress row of RUN_LOOP.md."""

from dataclasses import replace

import pytest
from test_evaluation_contract import HOLDS, REJECTED, read
from test_state_machine_contract import (
    CONTEXT,
    INTENT,
    NO_APPLY,
    OPERATOR,
    PENDING,
    REASON,
    REJECTION,
    TOKEN,
)

import actraforge.domain.run_loop as run_loop
from actraforge.domain import (
    AbortSendStep,
    ActionResolution,
    ActionState,
    DecisionKind,
    DispatchPlan,
    DispatchStep,
    EvaluateStep,
    EventType,
    FinishedStep,
    Lifecycle,
    NextStepError,
    ReasonCode,
    ReconcileStep,
    RecordEvaluation,
    RecordSendAborted,
    RecordSendStarted,
    RefusalCode,
    ReservationState,
    RiskRelease,
    RunPolicy,
    RunProgress,
    SealStep,
    SendState,
    StartSendStep,
    Step,
    StopReason,
    StopStep,
    TransitionContext,
    WaitStep,
    apply,
    axes_of,
    dispatch_plan,
    next_step,
    record_step,
    write_permitted,
)
from actraforge.domain.recovery import (
    RecoveryContext,
    RecoveryDecision,
)
from lab.scenarios import driver as driver_module
from lab.scenarios.definitions import FULL_REBOOT
from lab_support import Scenario, configure, scenario_payload

RUNNING = replace(PENDING, lifecycle=Lifecycle.RUNNING, claim_token=TOKEN, sequence=3)
INTENT_STATE = replace(
    RUNNING, reservation=ReservationState.QUARANTINED, attempts=(INTENT,), sequence=4
)
SENT = replace(INTENT_STATE, attempts=(replace(INTENT, send=SendState.SENDING),), sequence=5)
READY = RunProgress(observed=True, reconcile_due=False)
PENDING_SEND = replace(READY, pending_send="a1")
POLICY = RunPolicy(400, 1, True)
LATE_READ = read("after-intent", 105, 105)
AFTER_INTENT = replace(CONTEXT, evidence=(LATE_READ,), evidence_watermark=1, runtime_time=105)
REJECTED_CONTEXT = replace(CONTEXT, evidence=(REJECTED,), evidence_watermark=1, runtime_time=160)
REJECTED_SEND = replace(
    SENT,
    attempts=(
        replace(SENT.attempts[0], assessment=NO_APPLY, not_applied_delivery=NO_APPLY.delivery),
    ),
    evidence_watermark=1,
)
DISPATCH = DispatchStep(DispatchPlan(DecisionKind.DISPATCH))


@pytest.mark.parametrize("lifecycle", [Lifecycle.PENDING, Lifecycle.START_REQUESTED])
def test_start_protocol_is_outside_the_loop(lifecycle: Lifecycle) -> None:
    with pytest.raises(NextStepError, match="claimed"):
        next_step(replace(PENDING, lifecycle=lifecycle), CONTEXT, RunProgress(), POLICY)


@pytest.mark.parametrize(
    "policy_args",
    [(-1, 5, False), (1000, -1, False), (True, 5, False), (1000, 2.5, False), (1000, 5, 1)],
)
def test_invalid_policy_values_raise(policy_args: tuple[int, int | None, bool]) -> None:
    with pytest.raises(ValueError, match=r"(?:poll_interval_ms|max_waits|resend_before_reconcile)"):
        RunPolicy(*policy_args)


def test_rule_1_returns_the_sealed_resolution() -> None:
    state = replace(
        RUNNING,
        lifecycle=Lifecycle.CLOSED,
        reservation=ReservationState.RELEASED,
        cancellation_requested=True,
        sealed=ActionResolution.CANCELLED,
    )
    assert next_step(state, CONTEXT, RunProgress(), POLICY) == FinishedStep(
        ActionResolution.CANCELLED
    )


def test_rule_2_stops_in_review() -> None:
    state = replace(RUNNING, lifecycle=Lifecycle.REVIEW, cancellation_requested=True)
    assert next_step(state, CONTEXT, RunProgress(), POLICY) == StopStep(StopReason.IN_REVIEW)


@pytest.mark.parametrize(
    ("lifecycle", "token", "message"),
    [
        pytest.param(
            Lifecycle.CLOSED, TOKEN, "closed action requires a sealed resolution", id="unsealed"
        ),
        pytest.param(
            Lifecycle.RUNNING, None, "running action requires a claim token", id="unclaimed"
        ),
    ],
)
def test_next_step_rejects_invalid_lifecycle_state(
    monkeypatch: pytest.MonkeyPatch, lifecycle: Lifecycle, token: str | None, message: str
) -> None:
    # Skip the constructor checks only while creating the malformed input for next_step.
    with monkeypatch.context() as patch:
        patch.setattr(ActionState, "__post_init__", lambda self: None)
        state = replace(RUNNING, lifecycle=lifecycle, claim_token=token, sealed=None)

    with pytest.raises(NextStepError, match=message):
        next_step(state, CONTEXT, RunProgress(), POLICY)


def test_rule_3_1_evaluates_before_sending_or_aborting() -> None:
    for progress in (PENDING_SEND, RunProgress()):
        assert next_step(INTENT_STATE, AFTER_INTENT, progress, POLICY) == EvaluateStep()


def test_rule_3_2_starts_this_runs_intent() -> None:
    assert next_step(INTENT_STATE, CONTEXT, PENDING_SEND, POLICY) == StartSendStep("a1")


@pytest.mark.parametrize(
    ("state", "context"),
    [
        pytest.param(
            replace(INTENT_STATE, cancellation_requested=True), CONTEXT, id="cancellation"
        ),
        pytest.param(replace(INTENT_STATE, rejection=REJECTION), CONTEXT, id="rejection"),
        pytest.param(INTENT_STATE, replace(CONTEXT, runtime_time=111), id="cutoff"),
    ],
)
def test_rule_3_3_aborts_for_cancellation_rejection_or_cutoff(
    state: ActionState, context: TransitionContext
) -> None:
    assert next_step(state, context, PENDING_SEND, POLICY) == AbortSendStep("a1")


def test_rule_3_3_aborts_after_fresh_evidence_blocks_the_send() -> None:
    holds = read("post-intent-holds", 110, 110)
    context = replace(CONTEXT, evidence=(holds,), evidence_watermark=1, runtime_time=110)
    evaluation = apply(INTENT_STATE, RecordEvaluation(), context)
    assert evaluation.event is not None
    state = evaluation.state
    start = apply(state, RecordSendStarted(TOKEN, "a1"), context)
    assert start.code is RefusalCode.WRITE_NOT_PERMITTED
    assert next_step(state, context, PENDING_SEND, POLICY) == AbortSendStep("a1")


def test_rule_3_3_aborts_for_a_released_reservation() -> None:
    state = replace(INTENT_STATE, reservation=ReservationState.RELEASED)
    assert next_step(state, CONTEXT, PENDING_SEND, POLICY) == AbortSendStep("a1")


def test_rule_3_3_risk_release_aborts_the_pending_intent() -> None:
    release = apply(INTENT_STATE, RiskRelease(OPERATOR, REASON), CONTEXT)
    assert release.code is EventType.RESERVATION_RISK_RELEASED
    assert release.state.reservation is ReservationState.RELEASED

    step = next_step(release.state, CONTEXT, PENDING_SEND, POLICY)
    assert step == AbortSendStep("a1")
    aborted = apply(release.state, RecordSendAborted(TOKEN, step.attempt_id), CONTEXT)
    assert aborted.code is EventType.SEND_ABORTED
    assert aborted.state.attempts[-1].send is SendState.ABORTED
    assert aborted.state.reservation is ReservationState.RELEASED


def test_rule_3_4_raises_for_other_send_refusals() -> None:
    context = replace(CONTEXT, runtime_time=INTENT.record.intent_at - 1)
    with pytest.raises(NextStepError, match="CLOCK_REGRESSION"):
        next_step(INTENT_STATE, context, PENDING_SEND, POLICY)


@pytest.mark.parametrize("pending_send", [None, "another-attempt"])
def test_rule_3_5_aborts_an_unowned_intent(pending_send: str | None) -> None:
    progress = RunProgress(pending_send=pending_send)
    assert next_step(INTENT_STATE, CONTEXT, progress, POLICY) == AbortSendStep("a1")


@pytest.mark.parametrize(("observed", "wait_ms"), [(False, 0), (True, 10)])
def test_rule_4_reconciles_when_due(observed: bool, wait_ms: int) -> None:
    progress = RunProgress(observed=observed)
    assert next_step(RUNNING, CONTEXT, progress, POLICY) == ReconcileStep(wait_ms)


def test_rule_5_skips_reconciliation_only_for_a_permitted_unknown_resend() -> None:
    progress = RunProgress(observed=True, after_send=True)
    assert next_step(SENT, CONTEXT, progress, POLICY) == DispatchStep(
        DispatchPlan(DecisionKind.RETRY_SAME_OPERATION_KEY, "op", 150)
    )
    assert next_step(SENT, CONTEXT, replace(progress, after_send=False), POLICY) == ReconcileStep(
        10
    )
    assert next_step(
        SENT, CONTEXT, progress, replace(POLICY, resend_before_reconcile=False)
    ) == ReconcileStep(10)
    assert next_step(REJECTED_SEND, REJECTED_CONTEXT, progress, POLICY) == ReconcileStep(10)
    expired = replace(CONTEXT, runtime_time=220)
    assert next_step(SENT, expired, progress, POLICY) == ReconcileStep(10)


def test_rule_6_refreshes_evaluation_before_sealing_or_dispatching() -> None:
    context = replace(CONTEXT, evidence=(HOLDS,), evidence_watermark=1, runtime_time=120)
    assert next_step(RUNNING, context, READY, POLICY) == EvaluateStep()


def test_rule_7_seals_a_current_terminal_resolution() -> None:
    state = replace(RUNNING, cancellation_requested=True)
    assert next_step(state, CONTEXT, READY, RunPolicy(0, 0)) == SealStep()


def test_rule_8_dispatches_only_when_permitted_and_unpaused() -> None:
    assert next_step(RUNNING, CONTEXT, READY, POLICY) == DISPATCH
    assert next_step(RUNNING, CONTEXT, replace(READY, send_paused=True), POLICY) == WaitStep(400)
    assert next_step(SENT, replace(CONTEXT, runtime_time=220), READY, POLICY) == WaitStep(400)


@pytest.mark.parametrize(
    ("max_waits", "expected"),
    [(1, WaitStep(400)), (0, StopStep(StopReason.WAITS_EXHAUSTED))],
)
def test_rule_8_released_reservation_blocks_permitted_dispatch(
    max_waits: int, expected: Step
) -> None:
    state = replace(SENT, reservation=ReservationState.RELEASED)
    assert write_permitted(axes_of(state, CONTEXT))
    assert next_step(state, CONTEXT, READY, RunPolicy(400, max_waits)) == expected


@pytest.mark.parametrize(("max_waits", "waits_used"), [(1, 0), (None, 250)])
def test_rule_9_takes_the_next_allowed_wait(max_waits: int | None, waits_used: int) -> None:
    progress = replace(READY, send_paused=True, waits_used=waits_used)
    assert next_step(RUNNING, CONTEXT, progress, RunPolicy(400, max_waits)) == WaitStep(400)


def test_rule_10_stops_after_the_allowed_waits() -> None:
    progress = replace(READY, send_paused=True, waits_used=1)
    assert next_step(RUNNING, CONTEXT, progress, POLICY) == StopStep(StopReason.WAITS_EXHAUSTED)


@pytest.mark.parametrize(
    ("state", "context", "expected"),
    [
        (RUNNING, CONTEXT, DispatchPlan(DecisionKind.DISPATCH)),
        (REJECTED_SEND, REJECTED_CONTEXT, DispatchPlan(DecisionKind.NEW_ATTEMPT)),
        (SENT, CONTEXT, DispatchPlan(DecisionKind.RETRY_SAME_OPERATION_KEY, "op", 150)),
    ],
)
def test_section_5_dispatch_plan_rows(
    state: ActionState, context: TransitionContext, expected: DispatchPlan
) -> None:
    assert dispatch_plan(state, axes_of(state, context)) == expected


def test_section_5_dispatch_plan_requires_write_permission() -> None:
    state = replace(RUNNING, cancellation_requested=True)
    with pytest.raises(NextStepError, match="write permission"):
        dispatch_plan(state, axes_of(state, CONTEXT))


def test_section_5_resend_plan_requires_a_previous_attempt() -> None:
    # Only mixing RUNNING with axes_of(SENT, CONTEXT) requests a resend without an attempt.
    with pytest.raises(NextStepError, match="Resend requires an earlier attempt"):
        dispatch_plan(RUNNING, axes_of(SENT, CONTEXT))


def test_section_5_dispatch_plan_refuses_recovery_disagreement(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def disagree(_context: RecoveryContext) -> RecoveryDecision:
        return RecoveryDecision(DecisionKind.STOP, ReasonCode.NEVER_RETRY_POLICY)

    monkeypatch.setattr(run_loop, "decide_after_attempt", disagree)
    with pytest.raises(NextStepError, match="disagrees with STOP"):
        dispatch_plan(RUNNING, axes_of(RUNNING, CONTEXT))


PROGRESS = RunProgress(False, False, True, "older", False, 4)
PAUSED = replace(PROGRESS, send_paused=True)


@pytest.mark.parametrize(
    ("progress", "step", "applied", "attempt_id", "expected"),
    [
        (
            replace(PAUSED, reconcile_due=True),
            ReconcileStep(10),
            True,
            None,
            RunProgress(True, False, False, "older", True, 4),
        ),
        (
            replace(PAUSED, reconcile_due=True),
            DISPATCH,
            True,
            "a2",
            RunProgress(False, False, False, "a2", True, 4),
        ),
        (PROGRESS, DISPATCH, False, None, RunProgress(False, True, True, "older", True, 4)),
        (
            replace(PAUSED, after_send=False),
            StartSendStep("older"),
            True,
            None,
            RunProgress(False, True, True, None, False, 4),
        ),
        (PROGRESS, StartSendStep("older"), False, None, PROGRESS),
        (
            PROGRESS,
            AbortSendStep("older"),
            True,
            None,
            RunProgress(False, True, True, None, True, 4),
        ),
        (
            PAUSED,
            AbortSendStep("older"),
            False,
            None,
            RunProgress(False, False, True, None, True, 4),
        ),
        (PAUSED, WaitStep(400), True, None, RunProgress(False, True, True, "older", False, 5)),
        (PROGRESS, EvaluateStep(), True, None, PROGRESS),
        (PROGRESS, SealStep(), True, None, PROGRESS),
        (PROGRESS, FinishedStep(ActionResolution.REJECTED), True, None, PROGRESS),
        (PROGRESS, StopStep(StopReason.IN_REVIEW), True, None, PROGRESS),
    ],
)
def test_section_6_progress_rows(
    progress: RunProgress, step: Step, applied: bool, attempt_id: str | None, expected: RunProgress
) -> None:
    assert record_step(progress, step, applied, attempt_id) == expected


def test_section_6_applied_dispatch_requires_the_attempt_id() -> None:
    with pytest.raises(NextStepError, match="attempt id"):
        record_step(RunProgress(), DISPATCH, True)


def test_p5_driver_raises_on_the_step_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    _, driver, requested = configure(FULL_REBOOT, Scenario.REBOOT, ())
    monkeypatch.setattr(driver_module, "_MAX_STEPS", 2)
    with pytest.raises(RuntimeError, match="2-step cap"):
        driver.run(FULL_REBOOT, scenario_payload(requested))


def test_p5_normal_run_finishes_far_below_the_cap(monkeypatch: pytest.MonkeyPatch) -> None:
    _, driver, requested = configure(FULL_REBOOT, Scenario.REBOOT, ())
    steps = 0

    def count_steps(
        state: ActionState, context: TransitionContext, progress: RunProgress, policy: RunPolicy
    ) -> Step:
        nonlocal steps
        steps += 1
        return next_step(state, context, progress, policy)

    monkeypatch.setattr(driver_module, "next_step", count_steps)
    result = driver.run(FULL_REBOOT, scenario_payload(requested))
    assert result.resolution is ActionResolution.VERIFIED
    assert 0 < steps < 20
