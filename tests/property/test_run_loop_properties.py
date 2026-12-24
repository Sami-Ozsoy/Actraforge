"""Check RUN_LOOP P-1 through P-4 over directed and generated histories."""

from collections import Counter
from dataclasses import replace
from itertools import product

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.strategies import DataObject
from test_state_machine_properties import (
    ACTION,
    DEFINITION,
    HASH,
    OPERATOR,
    PAYLOAD,
    PROFILE,
    TENANT,
    _append_evidence,
    _command,
)

from actraforge.domain import (
    MISSING,
    AbortSendStep,
    ActionKind,
    ActionState,
    AttemptOutcome,
    AttemptRecord,
    ChannelKind,
    Claim,
    Command,
    Correlation,
    CorrelationKind,
    DecisionKind,
    DispatchStep,
    EffectGoal,
    EvaluateStep,
    EvidenceAssertion,
    EvidenceKind,
    EvidenceRecord,
    EvidenceSource,
    FinishedStep,
    Lifecycle,
    NextStepError,
    NoChangeCode,
    ObservationWindow,
    ReconcileStep,
    RecordDispatchIntent,
    RecordEvaluation,
    RecordSendAborted,
    RecordSendStarted,
    RefusalCode,
    RequestStart,
    ReservationState,
    ResourceKey,
    RetrySafety,
    RiskRelease,
    RunPolicy,
    RunProgress,
    Seal,
    SealStep,
    SendState,
    StartSendStep,
    StopReason,
    StopStep,
    TransitionContext,
    TrustLevel,
    WaitStep,
    admit,
    apply,
    axes_of,
    next_step,
    write_permitted,
)

# RUN_LOOP §4 rule 3.3 lists the only refusals that abort a pending send.
_ABORT_REFUSALS = frozenset(
    {
        RefusalCode.RESERVATION_RELEASED,
        RefusalCode.CANCELLATION_REQUESTED,
        RefusalCode.REJECTION_RECORDED,
        RefusalCode.WRITE_NOT_PERMITTED,
        RefusalCode.SEND_CUTOFF_PASSED,
    }
)
_TOKEN = "owner"


def _check_properties(
    state: ActionState,
    context: TransitionContext,
    progress: RunProgress,
    policy: RunPolicy,
    coverage: Counter[str],
) -> None:
    if state.lifecycle in (Lifecycle.PENDING, Lifecycle.START_REQUESTED):
        with pytest.raises(NextStepError, match="claimed"):
            next_step(state, context, progress, policy)
        return

    token = state.claim_token
    try:
        step = next_step(state, context, progress, policy)
    except NextStepError:
        # Rule 3.4 raises for send-start refusals outside rule 3.3.
        assert state.lifecycle is Lifecycle.RUNNING
        assert token is not None
        assert state.attempts
        latest = state.attempts[-1]
        assert latest.send is SendState.INTENT
        assert latest.record.attempt_id == progress.pending_send
        assert apply(state, RecordEvaluation(), context).event is None
        result = apply(state, RecordSendStarted(token, latest.record.attempt_id), context)
        assert result.event is None
        assert isinstance(result.code, RefusalCode)
        assert result.code not in _ABORT_REFUSALS
        coverage["3.4: raises"] += 1
        return

    assert isinstance(step, FinishedStep) == (state.lifecycle is Lifecycle.CLOSED), "P-4"
    assert (step == StopStep(StopReason.IN_REVIEW)) == (state.lifecycle is Lifecycle.REVIEW), "P-4"
    if isinstance(step, FinishedStep):
        assert step.resolution is state.sealed, "P-4"

    if (
        state.lifecycle is Lifecycle.RUNNING
        and progress.reconcile_due
        and not isinstance(step, ReconcileStep)
        and (not state.attempts or state.attempts[-1].send is not SendState.INTENT)
    ):
        assert progress.after_send
        assert policy.resend_before_reconcile
        assert state.attempts
        assert state.attempts[-1].assessment.outcome is AttemptOutcome.UNKNOWN
        assert write_permitted(axes_of(state, context))
        coverage["5: skipped reconciliation"] += 1

    match step:
        case EvaluateStep():
            assert apply(state, RecordEvaluation(), context).event is not None, "P-1"
        case SealStep():
            assert apply(state, Seal(token), context).event is not None, "P-1"
        case StartSendStep(attempt_id):
            assert token is not None
            result = apply(state, RecordSendStarted(token, attempt_id), context)
            assert result.event is not None, "P-1"
            latest = state.attempts[-1]
            assert attempt_id == progress.pending_send == latest.record.attempt_id, "P-3"
            assert latest.send is SendState.INTENT, "P-3"
            coverage["3.2: start send"] += 1
        case AbortSendStep(attempt_id):
            assert token is not None
            result = apply(state, RecordSendAborted(token, attempt_id), context)
            assert result.event is not None, "P-1"
            if progress.pending_send == attempt_id:
                start = apply(state, RecordSendStarted(token, attempt_id), context)
                assert start.event is None
                assert isinstance(start.code, RefusalCode)
                assert start.code in _ABORT_REFUSALS
                coverage[f"3.3: {start.code}"] += 1
            else:
                coverage["3.5: orphan intent"] += 1
        case DispatchStep(plan):
            assert write_permitted(axes_of(state, context)), "P-2"
            assert state.reservation is not ReservationState.RELEASED, "P-2"
            assert all(attempt.send is not SendState.INTENT for attempt in state.attempts), "P-2"
            evaluation = apply(state, RecordEvaluation(), context)
            assert evaluation.code is NoChangeCode.EVALUATION_UNCHANGED, "P-2"
            assert apply(state, Seal(token), context).event is None, "P-2"
            if plan.kind is DecisionKind.RETRY_SAME_OPERATION_KEY:
                previous = state.attempts[-1].record
                assert (plan.operation_key, plan.expires_at) == (
                    previous.operation_key,
                    previous.expires_at,
                ), "P-2"
            coverage[plan.kind.value] += 1
        case WaitStep() | StopStep(StopReason.WAITS_EXHAUSTED):
            if step == StopStep(StopReason.WAITS_EXHAUSTED):
                coverage["WAITS_EXHAUSTED"] += 1
            if write_permitted(axes_of(state, context)):
                released = state.reservation is ReservationState.RELEASED
                assert progress.send_paused or released
                if progress.send_paused and not released:
                    coverage["8: paused"] += 1
                if released and not progress.send_paused:
                    coverage["8: released"] += 1


def _check_history(
    kind: ActionKind, safety: RetrySafety, data: DataObject, length: int, coverage: Counter[str]
) -> None:
    definition = replace(
        DEFINITION,
        action_kind=kind,
        goal=DEFINITION.goal if kind is ActionKind.STATE else EffectGoal("device.restart"),
        retry_safety=safety,
        attempt_budget=1 if safety is RetrySafety.NEVER_RETRY else 3,
    )
    context = TransitionContext(definition, PROFILE, PAYLOAD, (), 0, 100)
    state = admit(TENANT, ACTION, definition, PROFILE, PAYLOAD, context.runtime_time).state
    policy = data.draw(
        st.builds(RunPolicy, st.integers(0, 20), st.none() | st.integers(0, 5), st.booleans())
    )
    for _ in range(length):
        elapsed = data.draw(st.integers(0, 3), label="elapsed time")
        context = _append_evidence(
            data, state, replace(context, runtime_time=context.runtime_time + elapsed)
        )
        pending_ids = [None, "another-attempt", *(a.record.attempt_id for a in state.attempts)]
        progress = data.draw(
            st.builds(
                RunProgress,
                st.booleans(),
                st.booleans(),
                st.booleans(),
                st.sampled_from(pending_ids),
                st.booleans(),
                st.integers(0, 10),
            )
        )
        _check_properties(state, context, progress, policy, coverage)
        state = apply(state, _command(data, state, context), context).state
        _check_properties(state, context, progress, policy, coverage)


def _applied(state: ActionState, command: Command, context: TransitionContext) -> ActionState:
    result = apply(state, command, context)
    assert result.event is not None, f"{type(command).__name__}: {result.code}"
    return result.state


def _claimed_state(context: TransitionContext) -> ActionState:
    state = admit(TENANT, ACTION, context.definition, PROFILE, PAYLOAD, context.runtime_time).state
    state = _applied(state, RequestStart(), context)
    return _applied(state, Claim(_TOKEN), context)


def _check_directed_histories(coverage: Counter[str]) -> None:
    context = TransitionContext(DEFINITION, PROFILE, PAYLOAD, (), 0, 100)
    running = _claimed_state(context)
    ready = RunProgress(observed=True, reconcile_due=False)
    policy = RunPolicy(max_waits=0, resend_before_reconcile=True)
    _check_properties(running, context, ready, policy, coverage)
    _check_properties(running, context, replace(ready, send_paused=True), policy, coverage)

    attempt = AttemptRecord("attempt-1", ACTION, 1, "operation-1", context.runtime_time, None, HASH)
    intent = _applied(running, RecordDispatchIntent(_TOKEN, attempt), context)
    pending = replace(ready, pending_send=attempt.attempt_id)
    _check_properties(intent, context, pending, policy, coverage)
    _check_properties(intent, context, ready, policy, coverage)
    cutoff = attempt.intent_at + DEFINITION.max_dispatch_latency_ms - PROFILE.max_transit_ms
    _check_properties(intent, replace(context, runtime_time=cutoff + 1), pending, policy, coverage)
    regressed = replace(context, runtime_time=attempt.intent_at - 1)
    _check_properties(intent, regressed, pending, policy, coverage)

    risk_release = RiskRelease(OPERATOR, "accepted risk")
    released_intent = _applied(intent, risk_release, context)
    _check_properties(released_intent, context, pending, policy, coverage)

    # Ingest a trusted read after the intent that shows the goal already holds.
    observed_at = attempt.intent_at + DEFINITION.settle_ms + 1
    window = ObservationWindow(observed_at, observed_at)
    resource = ResourceKey(TENANT, "device", "test-device")
    holds = EvidenceRecord(
        evidence_id="post-intent-read",
        source_event_id=None,
        tenant_id=TENANT,
        action_id=ACTION,
        source=EvidenceSource("source", ChannelKind.TARGET_QUERY, True),
        trust=TrustLevel.TRUSTED,
        advisory_reasons=frozenset(),
        kind=EvidenceKind.STATE_READ,
        correlation=Correlation(CorrelationKind.RESOURCE_KEY, resource),
        assertion=None,
        state=1,
        state_version=None,
        effect_type=None,
        observed=window,
        received_at=observed_at,
        content_hash=HASH,
        content_ref="post-intent-read",
    )
    after_read = replace(context, evidence=(holds,), evidence_watermark=1, runtime_time=observed_at)
    evaluated_intent = _applied(intent, RecordEvaluation(), after_read)
    _check_properties(evaluated_intent, after_read, pending, policy, coverage)

    # Branch from the same intent with a send that initially has an unknown outcome.
    sent = _applied(intent, RecordSendStarted(_TOKEN, attempt.attempt_id), context)
    _check_properties(sent, context, RunProgress(observed=True, after_send=True), policy, coverage)
    released_send = _applied(sent, risk_release, context)
    _check_properties(released_send, context, ready, policy, coverage)

    rejected = EvidenceRecord(
        evidence_id="definitive-rejection",
        source_event_id=None,
        tenant_id=TENANT,
        action_id=ACTION,
        source=EvidenceSource("source", ChannelKind.TARGET_EXCHANGE, True),
        trust=TrustLevel.TRUSTED,
        advisory_reasons=frozenset(),
        kind=EvidenceKind.TARGET_RESPONSE,
        correlation=Correlation(CorrelationKind.REQUEST_BOUND, attempt.attempt_id),
        assertion=EvidenceAssertion.REJECTED_DEFINITIVE,
        state=MISSING,
        state_version=None,
        effect_type=None,
        observed=window,
        received_at=observed_at,
        content_hash=HASH,
        content_ref="definitive-rejection",
    )
    after_rejection = replace(
        context, evidence=(rejected,), evidence_watermark=1, runtime_time=observed_at
    )
    evaluated_send = _applied(sent, RecordEvaluation(), after_rejection)
    assert evaluated_send.attempts[-1].assessment.outcome is AttemptOutcome.CONFIRMED_NOT_APPLIED
    _check_properties(evaluated_send, after_rejection, ready, policy, coverage)


def _check_send_history(data: DataObject, delay: int, coverage: Counter[str]) -> None:
    # Give the cutoff and definitive rejection paths a real intent in every example.
    definition = replace(DEFINITION, retry_safety=RetrySafety.RECONCILE_FIRST)
    context = TransitionContext(definition, PROFILE, PAYLOAD, (), 0, 100)
    state = _claimed_state(context)
    attempt = AttemptRecord("attempt-1", ACTION, 1, "operation-1", context.runtime_time, None, HASH)
    state = _applied(state, RecordDispatchIntent(_TOKEN, attempt), context)

    ready = RunProgress(observed=True, reconcile_due=False)
    later = replace(context, runtime_time=context.runtime_time + delay)
    pending = replace(ready, pending_send=attempt.attempt_id)
    _check_properties(state, later, pending, RunPolicy(), coverage)

    sent = _applied(state, RecordSendStarted(_TOKEN, attempt.attempt_id), context)
    observed = _append_evidence(data, sent, later)
    evaluated = apply(sent, RecordEvaluation(), observed)
    _check_properties(evaluated.state, observed, ready, RunPolicy(), coverage)


def test_p1_through_p4_over_generated_histories() -> None:
    coverage: Counter[str] = Counter()
    required = (
        "DISPATCH",
        "NEW_ATTEMPT",
        "RETRY_SAME_OPERATION_KEY",
        "3.2: start send",
        "3.3: WRITE_NOT_PERMITTED",
        "3.3: SEND_CUTOFF_PASSED",
        "3.3: RESERVATION_RELEASED",
        "3.4: raises",
        "3.5: orphan intent",
        "5: skipped reconciliation",
        "8: paused",
        "8: released",
        "WAITS_EXHAUSTED",
    )
    _check_directed_histories(coverage)
    missed = [name for name in required if coverage[name] < 1]
    assert not missed, f"Missing directed coverage: {missed}. {coverage}"

    @settings(max_examples=100, deadline=None)
    @given(data=st.data(), length=st.integers(8, 18))
    def check(kind: ActionKind, safety: RetrySafety, data: DataObject, length: int) -> None:
        _check_history(kind, safety, data, length, coverage)

    for kind, safety in product(ActionKind, RetrySafety):
        check(kind, safety)

    @settings(max_examples=30, deadline=None)
    @given(data=st.data(), delay=st.integers(0, DEFINITION.max_dispatch_latency_ms * 2))
    def check_send(data: DataObject, delay: int) -> None:
        _check_send_history(data, delay, coverage)

    check_send()

    counts = {name: coverage[name] for name in required}
    print(f"Run-loop coverage: {counts}")
