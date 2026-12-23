"""Replay randomized appends and commands through the state-machine invariants."""

from collections import Counter
from dataclasses import replace

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from hypothesis.strategies import DataObject

from actraforge.domain import (
    MISSING,
    UNREPRESENTABLE,
    AcceptAttestation,
    ActionDefinition,
    ActionKind,
    ActionResolution,
    ActionState,
    AssessmentBasis,
    AttemptOutcome,
    AttemptRecord,
    ChannelKind,
    Claim,
    Command,
    ConstantSource,
    Correlation,
    CorrelationKind,
    DeliveryStatus,
    EffectGoal,
    EventType,
    EvidenceAssertion,
    EvidenceKind,
    EvidenceRecord,
    EvidenceSource,
    GoalPair,
    GoalVerification,
    IdCase,
    Lifecycle,
    Missing,
    MoveToReview,
    ObservationWindow,
    OperatorAttestation,
    Principal,
    PrincipalKind,
    ProfileRef,
    ReadSemantics,
    RecordDispatchIntent,
    RecordEvaluation,
    RecordRejection,
    RecordSendAborted,
    RecordSendStarted,
    RefusalCode,
    RejectionReason,
    RequestCancellation,
    RequestStart,
    ReservationState,
    ResourceKey,
    ResourceKind,
    ResourceTemplate,
    RetrySafety,
    ReviewReason,
    RiskRelease,
    Seal,
    SendState,
    SourceDeclaration,
    StateGoal,
    StateValue,
    TargetCapability,
    TargetProfile,
    TenantBinding,
    TransitionContext,
    TransitionResult,
    TrustLevel,
    admit,
    apply,
    axes_of,
    canonical_object,
    derive_resolution,
    write_permitted,
)
from actraforge.domain.state_machine import (
    check_state,
    derive_event,
    evaluation_of,
)

TENANT = "tenant"
ACTION = "action"
HASH = "v1:sha256:" + "f" * 64
RESOURCE = ResourceTemplate("device", "/device")
REF = ProfileRef("test.device", 1)
PAYLOAD = canonical_object((("device", "test-device"),))
OPERATOR = Principal(PrincipalKind.OPERATOR, "operator", TENANT, "operator-subject", None)
ACTOR = Principal(PrincipalKind.SERVICE, "scheduler", TENANT, "service-subject", None)
FOREIGN = replace(OPERATOR, tenant="foreign")
ATTEST = AcceptAttestation(OPERATOR, OperatorAttestation.RISK_ACCEPTED, "accepted risk")
PROFILE = TargetProfile(
    REF.profile_id,
    REF.version,
    "adapter",
    1,
    frozenset(
        {
            TargetCapability.OPERATION_KEY_DEDUP,
            TargetCapability.DEFINITIVE_REJECTION,
            TargetCapability.STATE_READ,
            TargetCapability.EFFECT_EVENTS,
            TargetCapability.OPERATION_STATUS_QUERY,
        }
    ),
    (ResourceKind("device", IdCase.SENSITIVE),),
    (
        SourceDeclaration(
            "source",
            "https://target.invalid",
            "push-key",
            True,
            TenantBinding.ENDPOINT,
            frozenset(
                {EvidenceKind.STATE_READ, EvidenceKind.EFFECT_EVENT, EvidenceKind.OPERATION_STATUS}
            ),
            ReadSemantics.LIVE,
            False,
        ),
    ),
    max_clock_skew_ms=4,
    max_transit_ms=2,
    dedup_window_ms=85,
    operation_key_echo=True,
    status_applied_means_effect=False,
)
DEFINITION = ActionDefinition(
    "test.change",
    1,
    "",
    ActionKind.STATE,
    RetrySafety.IDEMPOTENT_WITH_KEY,
    REF,
    HASH,
    (RESOURCE,),
    StateGoal(RESOURCE, (GoalPair("", ConstantSource(1)),)),
    frozenset({"applied"}),
    frozenset({"rejected"}),
    attempt_budget=3,
    settle_ms=2,
    max_evidence_age_ms=35,
    max_dispatch_latency_ms=12,
    write_bumps_state_version=False,
    command_expiry_ms=None,
)


def _append_evidence(
    data: DataObject, state: ActionState, context: TransitionContext
) -> TransitionContext:
    sent = tuple(attempt.record for attempt in state.attempts if attempt.send is SendState.SENDING)
    originals = tuple(record for record in context.evidence if record.source_event_id is not None)
    variants = ["none"] * 5
    if context.definition.action_kind is ActionKind.STATE:
        variants += ["holds", "not-holds", "unknown"]
    if sent:
        variants += ["accepted", "applied", "rejected", "status"]
        if context.definition.action_kind is ActionKind.EFFECT:
            variants += ["effect"] * 2
    if originals:
        variants.append("duplicate")
    choice = data.draw(st.sampled_from(variants), label="evidence kind")
    if choice == "none":
        return context

    event_id = f"e-{context.evidence_watermark + 1}"
    arrived = context.runtime_time
    if choice == "duplicate":
        original = data.draw(st.sampled_from(originals), label="push to duplicate")
        received = data.draw(st.integers(0, arrived), label="duplicate receipt time")
        duplicate = replace(
            original,
            evidence_id=event_id,
            kind=EvidenceKind.OPERATION_STATUS,
            assertion=EvidenceAssertion.PENDING,
            effect_type=None,
            observed=ObservationWindow(received, received),
            received_at=received,
        )
        return replace(
            context,
            evidence=(*context.evidence, duplicate),
            evidence_watermark=context.evidence_watermark + 1,
        )
    responses = {
        "accepted": EvidenceAssertion.ACCEPTED,
        "applied": EvidenceAssertion.APPLIED,
        "rejected": EvidenceAssertion.REJECTED_DEFINITIVE,
    }
    observed_state: StateValue | Missing
    source_event_id = None
    effect_type = None
    if choice in responses:
        source = EvidenceSource("source", ChannelKind.TARGET_EXCHANGE, True)
        kind = EvidenceKind.TARGET_RESPONSE
        assertion = responses[choice]
        attempt = data.draw(st.sampled_from(sent), label="response attempt")
        correlation = Correlation(CorrelationKind.REQUEST_BOUND, attempt.attempt_id)
        observed_state = MISSING
    elif choice in ("effect", "status"):
        source = EvidenceSource("source", ChannelKind.TARGET_PUSH, True)
        source_event_id = event_id
        attempt = data.draw(st.sampled_from(sent), label="push operation")
        correlation = Correlation(CorrelationKind.OPERATION_KEY, attempt.operation_key)
        observed_state = MISSING
        if choice == "effect":
            assert isinstance(context.definition.goal, EffectGoal)
            kind = EvidenceKind.EFFECT_EVENT
            assertion = EvidenceAssertion.EFFECT_OCCURRED
            effect_type = context.definition.goal.effect_type
        else:
            kind = EvidenceKind.OPERATION_STATUS
            assertion = EvidenceAssertion.APPLIED
    else:
        source = EvidenceSource("source", ChannelKind.TARGET_QUERY, True)
        kind = EvidenceKind.STATE_READ
        assertion = None
        correlation = Correlation(
            CorrelationKind.RESOURCE_KEY, ResourceKey(TENANT, "device", "test-device")
        )
        state_values: dict[str, StateValue] = {
            "holds": 1,
            "not-holds": 2,
            "unknown": UNREPRESENTABLE,
        }
        observed_state = state_values[choice]

    record = EvidenceRecord(
        event_id,
        source_event_id,
        TENANT,
        ACTION,
        source,
        TrustLevel.TRUSTED,
        frozenset(),
        kind,
        correlation,
        assertion,
        observed_state,
        None,
        effect_type,
        ObservationWindow(arrived, arrived),
        arrived,
        HASH,
        event_id,
    )
    return replace(
        context,
        evidence=(*context.evidence, record),
        evidence_watermark=context.evidence_watermark + 1,
    )


def _command(data: DataObject, state: ActionState, context: TransitionContext) -> Command:
    token = state.claim_token or "owner"
    contender = "other" if token == "owner" else "owner"
    actor = data.draw(st.sampled_from((ACTOR, OPERATOR, FOREIGN)), label="principal")
    options: list[Command] = [
        RequestStart(),
        Claim(token),
        Claim(contender),
        RecordEvaluation(),
        RecordRejection(token, RejectionReason.APPROVAL_EXPIRED),
        RequestCancellation(actor),
        RiskRelease(actor, "reason"),
        MoveToReview(ReviewReason.RUN_LOST, None),
        MoveToReview(ReviewReason.START_FAILED, None),
        MoveToReview(ReviewReason.OPERATOR_REQUESTED, actor),
        Seal(token),
        Seal(contender),
        replace(
            ATTEST, operator=actor, attestation=data.draw(st.sampled_from(OperatorAttestation))
        ),
    ]
    if state.lifecycle is Lifecycle.PENDING:
        options += [RequestStart()] * 8
    elif state.lifecycle is Lifecycle.START_REQUESTED:
        options += [Claim(token), Claim(contender)] * 4
    elif state.lifecycle is Lifecycle.RUNNING:
        if state.attempts and state.attempts[-1].send is SendState.INTENT:
            attempt_id = state.attempts[-1].record.attempt_id
            options += [RecordSendStarted(token, attempt_id)] * 24
            options += [RecordSendAborted(token, attempt_id)] * 9
            options += [RecordEvaluation()] * 5 + [RiskRelease(OPERATOR, "accepted risk")] * 5
            return data.draw(st.sampled_from(options), label="command")

        next_number = len(state.attempts) + 1
        attempt = AttemptRecord(
            f"attempt-{next_number}",
            ACTION,
            next_number,
            f"operation-{next_number}",
            context.runtime_time,
            None,
            HASH,
        )
        options += [RecordEvaluation()] * 5 + [RecordDispatchIntent(token, attempt)] * 8
        if state.attempts:
            latest = state.attempts[-1].record
            retry = RecordDispatchIntent(
                token,
                replace(
                    attempt,
                    operation_key=latest.operation_key,
                    target_request_hash=latest.target_request_hash,
                ),
            )
            options += [retry] * 6
            if state.reservation is ReservationState.QUARANTINED:
                options += [RiskRelease(OPERATOR, "accepted risk")] * 12
    else:
        options += [RecordEvaluation()] * 6
    return data.draw(st.sampled_from(options), label="command")


def _check_closure(state: ActionState, context: TransitionContext) -> None:
    if state.lifecycle is Lifecycle.CLOSED:
        return

    def advance(command: Command) -> ActionState:
        result = apply(state, command, context)
        _invariants(state, command, context, result)
        return result.state

    if state.lifecycle is Lifecycle.PENDING:
        state = advance(RequestStart())
    if state.lifecycle is Lifecycle.START_REQUESTED:
        state = advance(MoveToReview(ReviewReason.START_FAILED, None))
    if any(attempt.send is SendState.INTENT for attempt in state.attempts):
        state = advance(MoveToReview(ReviewReason.RUN_LOST, None))
    state = advance(RecordEvaluation())
    closed = advance(Seal(state.claim_token))
    if closed.lifecycle is not Lifecycle.CLOSED:
        closed = advance(ATTEST)
    assert closed.lifecycle is Lifecycle.CLOSED, "ST-13"


def _invariants(
    before: ActionState, command: Command, context: TransitionContext, result: TransitionResult
) -> None:
    after = result.state
    assert result.code not in (
        RefusalCode.RESULT_STATE_INVALID,
        RefusalCode.EVALUATION_INPUT_INVALID,
        RefusalCode.EVALUATION_MISMATCH,
        RefusalCode.STICKY_CONCLUSION_DROPPED,
    ), f"ST-15/ST-16: {result.code}"
    if result.event is None:
        assert after is before, "ST-7"
        assert not isinstance(result.code, EventType), "ST-7"
        return

    moves = {
        Lifecycle.PENDING: {Lifecycle.START_REQUESTED},
        Lifecycle.START_REQUESTED: {Lifecycle.RUNNING, Lifecycle.REVIEW},
        Lifecycle.RUNNING: {Lifecycle.REVIEW, Lifecycle.CLOSED},
        Lifecycle.REVIEW: {Lifecycle.CLOSED},
        Lifecycle.CLOSED: set(),
    }
    reservations = {
        ReservationState.RESERVED: {ReservationState.QUARANTINED, ReservationState.RELEASED},
        ReservationState.QUARANTINED: {ReservationState.RELEASED},
        ReservationState.RELEASED: set(),
    }
    assert after.lifecycle is before.lifecycle or after.lifecycle in moves[before.lifecycle], "ST-1"
    assert (
        after.reservation is before.reservation
        or after.reservation in reservations[before.reservation]
    ), "ST-2"
    if isinstance(command, (RecordDispatchIntent, RecordSendStarted)):
        assert before.reservation is not ReservationState.RELEASED, "ST-2"
    if isinstance(command, RecordDispatchIntent):
        axes = axes_of(before, context)
        assert before.lifecycle is Lifecycle.RUNNING, "ST-3"
        assert before.claim_token == command.token, "ST-3"
        assert not before.cancellation_requested, "ST-3"
        assert before.rejection is None, "ST-3"
        assert write_permitted(axes), "ST-3"
        _check_current(before, context, "ST-3")
        _check_current(after, context, "ST-15")
        start = apply(after, RecordSendStarted(command.token, command.attempt.attempt_id), context)
        assert start.event is not None, f"ST-17: send start returned {start.code}"
    assert before.claim_token is None or after.claim_token == before.claim_token, "ST-4"
    assert len(after.attempts) >= len(before.attempts), "ST-5"
    for old, new in zip(before.attempts, after.attempts, strict=False):
        assert new.record == old.record, "ST-5"
        if old.send is not SendState.INTENT:
            assert new.send is old.send, "ST-5"
        if old.send is SendState.SENDING:
            assert new.assessment.outcome is not AttemptOutcome.NOT_DISPATCHED, "ST-5"
        assert (
            old.not_applied_delivery is None or new.not_applied_delivery is old.not_applied_delivery
        ), "ST-6"
        assert not old.applied_recorded or new.applied_recorded, "ST-6"
        assert not old.conflict_recorded or new.conflict_recorded, "ST-6"
        if old.assessment.outcome in (
            AttemptOutcome.CONFIRMED_APPLIED,
            AttemptOutcome.CONFIRMED_NOT_APPLIED,
        ):
            assert new.assessment.outcome is old.assessment.outcome or (
                new.assessment.outcome is AttemptOutcome.UNKNOWN
                and new.assessment.basis is AssessmentBasis.CONFLICTING_EVIDENCE
            ), "ST-6"
    assert not before.verification_disputed or after.verification_disputed, "ST-6"
    assert result.event.event_type is result.code, "ST-7"
    assert result.event == derive_event(before, after, command, context), "ST-7"
    assert result.event.sequence == after.sequence == before.sequence + 1, "ST-7"
    if isinstance(command, Seal):
        axes = axes_of(before, context)
        assert derive_resolution(axes).resolution is not ActionResolution.DISPUTED, "ST-8"
        assert not (before.cancellation_requested and axes.has_unresolved_attempt), "ST-9"
    if before.sealed is not None:
        assert after.sealed is before.sealed, "ST-1"
        assert after == replace(
            before,
            attempts=after.attempts,
            verification=after.verification,
            verification_disputed=after.verification_disputed,
            post_close_dispute=after.post_close_dispute,
            sequence=after.sequence,
            evidence_watermark=after.evidence_watermark,
        ), "ST-10"
    assert replace(after) == after, "ST-11"
    check_state(after, context)
    if isinstance(command, RecordSendStarted):
        assert not before.cancellation_requested, "§5.3 guard 4"
        assert before.rejection is None, "§5.3 guard 4"
        evaluation = evaluation_of(before, context)
        latest = before.attempts[-1].record
        assert all(
            item.assessment.basis is not AssessmentBasis.CONFLICTING_EVIDENCE
            and item.assessment.outcome is not AttemptOutcome.CONFIRMED_APPLIED
            and (
                attempt.record.operation_key != latest.operation_key
                or item.assessment.outcome is not AttemptOutcome.CONFIRMED_NOT_APPLIED
            )
            for attempt, item in zip(before.attempts, evaluation.attempts, strict=True)
        ), "ST-12"
        assert evaluation.verification not in (
            GoalVerification.DISPUTED,
            GoalVerification.VERIFIED,
            GoalVerification.ALREADY_SATISFIED,
        ), "ST-12"
        for attempt in before.attempts[:-1]:
            if (
                attempt.send is SendState.SENDING
                and attempt.assessment.outcome is AttemptOutcome.UNKNOWN
            ):
                assert attempt.record.operation_key == latest.operation_key, "ST-12"
                assert attempt.record.target_request_hash == latest.target_request_hash, "ST-12"
                assert attempt.record.expires_at == latest.expires_at, "ST-12"
    if after.lifecycle in (Lifecycle.REVIEW, Lifecycle.CLOSED):
        assert all(attempt.send is not SendState.INTENT for attempt in after.attempts), "ST-13"
    assert after.evidence_watermark == context.evidence_watermark >= before.evidence_watermark, (
        "ST-14"
    )


def _check_current(state: ActionState, context: TransitionContext, rule: str) -> None:
    evaluation = evaluation_of(state, context)
    assert evaluation.verification is state.verification, rule
    assert [(item.attempt_id, item.assessment) for item in evaluation.attempts] == [
        (attempt.record.attempt_id, attempt.assessment) for attempt in state.attempts
    ], rule


type Letter = tuple[Command, TransitionContext]


def _describe_path(path: list[Letter]) -> str:
    return " -> ".join(
        f"{command!r} at {context.runtime_time} (watermark {context.evidence_watermark})"
        for command, context in path
    )


def _run_sequence(
    data: DataObject,
    definition: ActionDefinition,
    length: int,
    counts: Counter[EventType],
    post_send_evidence: Counter[EvidenceKind],
) -> None:
    admission = admit(TENANT, ACTION, definition, PROFILE, PAYLOAD, 100)
    state = admission.state
    context = TransitionContext(definition, PROFILE, PAYLOAD, (), 0, 100)
    states: dict[ActionState, list[Letter]] = {state: []}
    contexts = {(context.runtime_time, context.evidence_watermark): context}
    path: list[Letter] = []
    history: list[TransitionResult] = []
    counts[admission.event.event_type] += 1
    _check_closure(state, context)
    for _ in range(length):
        elapsed = data.draw(st.integers(0, 3), label="elapsed time")
        previous_watermark = context.evidence_watermark
        context = _append_evidence(
            data, state, replace(context, runtime_time=context.runtime_time + elapsed)
        )
        if context.evidence_watermark > previous_watermark and any(
            attempt.send is SendState.SENDING for attempt in state.attempts
        ):
            post_send_evidence[context.evidence[-1].kind] += 1
        contexts[context.runtime_time, context.evidence_watermark] = context
        command = _command(data, state, context)
        path.append((command, context))
        try:
            result = apply(state, command, context)
            _invariants(state, command, context, result)
            history.append(result)
            if result.event is not None:
                state = result.state
                counts[result.event.event_type] += 1
                states[state] = path.copy()
                _check_closure(state, context)
        except (AssertionError, ValueError) as error:
            error.add_note(f"Command sequence: {_describe_path(path)}")
            raise

    for state, prefix in states.items():
        for context in contexts.values():
            if context.evidence_watermark < state.evidence_watermark or any(
                attempt.record.intent_at > context.runtime_time for attempt in state.attempts
            ):
                continue
            command = RecordEvaluation()
            try:
                evaluation_of(state, context)
                _invariants(state, command, context, apply(state, command, context))
            except (AssertionError, ValueError) as error:
                error.add_note(f"ST-16 probe: {_describe_path([*prefix, (command, context)])}")
                raise

    replay = admit(TENANT, ACTION, definition, PROFILE, PAYLOAD, 100)
    assert replay == admission
    state = replay.state
    for (command, used_context), expected in zip(path, history, strict=True):
        result = apply(state, command, used_context)
        assert result == expected
        if result.event is None:
            assert result.state is state
        state = result.state


@pytest.mark.parametrize("kind", list(ActionKind))
@pytest.mark.parametrize("safety", list(RetrySafety))
def test_append_only_commands_keep_st1_through_st17_and_replay(
    kind: ActionKind, safety: RetrySafety
) -> None:
    definition = replace(
        DEFINITION,
        action_kind=kind,
        goal=DEFINITION.goal if kind is ActionKind.STATE else EffectGoal("device.restart"),
        retry_safety=safety,
        attempt_budget=1 if safety is RetrySafety.NEVER_RETRY else 3,
    )
    counts: Counter[EventType] = Counter()
    post_send_evidence: Counter[EvidenceKind] = Counter()

    @settings(max_examples=125)
    @given(data=st.data(), length=st.integers(min_value=8, max_value=18))
    def generated(data: DataObject, length: int) -> None:
        _run_sequence(data, definition, length, counts, post_send_evidence)

    generated()
    event_counts = dict(sorted((key.value, value) for key, value in counts.items()))
    evidence_counts = dict(sorted((key.value, value) for key, value in post_send_evidence.items()))
    print(f"property {kind.value}/{safety.value}: {event_counts}, post-send {evidence_counts}")
    assert counts[EventType.SEND_STARTED] > 0
    assert counts[EventType.RESERVATION_RISK_RELEASED] > 0
    assert post_send_evidence[EvidenceKind.TARGET_RESPONSE] > 0
    goal_evidence = (
        EvidenceKind.STATE_READ if kind is ActionKind.STATE else EvidenceKind.EFFECT_EVENT
    )
    assert post_send_evidence[goal_evidence] > 0


@pytest.mark.parametrize("kind", list(ActionKind))
def test_st17_generated_resend_rejection_refuses_a_third_intent(kind: ActionKind) -> None:
    """Reach a rejected resend with an earlier unknown attempt for each action kind."""
    definition = replace(
        DEFINITION,
        action_kind=kind,
        goal=DEFINITION.goal if kind is ActionKind.STATE else EffectGoal("device.restart"),
    )
    refusals: Counter[RefusalCode] = Counter()

    @settings(max_examples=125)
    @given(data=st.data(), resend_delay=st.integers(1, 30), response_delay=st.integers(0, 30))
    def generated(data: DataObject, resend_delay: int, response_delay: int) -> None:
        state = admit(TENANT, ACTION, definition, PROFILE, PAYLOAD, 100).state
        context = TransitionContext(definition, PROFILE, PAYLOAD, (), 0, 100)
        first = AttemptRecord("attempt-1", ACTION, 1, "operation-1", 100, None, HASH)
        second = replace(
            first, attempt_id="attempt-2", attempt_number=2, intent_at=100 + resend_delay
        )
        for command, at in (
            (RequestStart(), 100),
            (Claim("owner"), 100),
            (RecordDispatchIntent("owner", first), first.intent_at),
            (RecordSendStarted("owner", first.attempt_id), first.intent_at),
            (RecordDispatchIntent("owner", second), second.intent_at),
            (RecordSendStarted("owner", second.attempt_id), second.intent_at),
        ):
            context = replace(context, runtime_time=at)
            result = apply(state, command, context)
            _invariants(state, command, context, result)
            assert result.event is not None
            state = result.state

        context = _append_evidence(
            data, state, replace(context, runtime_time=second.intent_at + response_delay)
        )
        evaluation = RecordEvaluation()
        result = apply(state, evaluation, context)
        _invariants(state, evaluation, context, result)
        state = result.state
        if (
            state.attempts[0].assessment.outcome is not AttemptOutcome.UNKNOWN
            or state.attempts[1].assessment.outcome is not AttemptOutcome.CONFIRMED_NOT_APPLIED
            or state.attempts[1].assessment.delivery is not DeliveryStatus.REJECTED
        ):
            return

        third = replace(
            second, attempt_id="attempt-3", attempt_number=3, intent_at=context.runtime_time
        )
        intent = RecordDispatchIntent("owner", third)
        result = apply(state, intent, context)
        _invariants(state, intent, context, result)
        assert result.code is RefusalCode.WRITE_NOT_PERMITTED, "ST-17: G-W must refuse the resend"
        refusals[result.code] += 1

    generated()
    refused = refusals[RefusalCode.WRITE_NOT_PERMITTED]
    print(f"property {kind.value}: {refused} intents refused after a definitive resend rejection")
    assert refused > 0
