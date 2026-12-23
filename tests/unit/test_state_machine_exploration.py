"""Bounded breadth-first exploration of the state machine and closure paths."""

from collections import Counter, deque
from dataclasses import dataclass, replace
from time import perf_counter

import pytest
from test_evaluation_contract import (
    APPLIED,
    ATTEMPT,
    EFFECT,
    EFFECT_DEFINITION,
    REJECTED,
    TENANT,
    read,
    record,
)
from test_state_machine_contract import (
    ABORT,
    ACTION,
    ACTOR,
    ATTEST,
    AVAILABILITY,
    BEGIN_SEND,
    CONTEXT,
    EVENT_ROWS,
    OPERATOR,
    REASON,
    REJECTION,
    TOKEN,
    assert_details,
    expected_event,
)

from actraforge.domain import (
    UNREPRESENTABLE,
    AcceptAttestation,
    ActionDefinition,
    ActionResolution,
    ActionState,
    AssessmentBasis,
    AttemptOutcome,
    ChannelKind,
    Claim,
    Command,
    DecisionKind,
    DeliveryStatus,
    EventType,
    EvidenceAssertion,
    EvidenceKind,
    EvidenceRecord,
    GoalVerification,
    Lifecycle,
    MoveToReview,
    NoChangeCode,
    OperatorAttestation,
    RecordDispatchIntent,
    RecordEvaluation,
    RecordRejection,
    RecordSendAborted,
    RecordSendStarted,
    RefusalCode,
    RequestCancellation,
    RequestStart,
    ReservationState,
    RetrySafety,
    ReviewReason,
    RiskRelease,
    Seal,
    SendState,
    TargetProfile,
    TransitionContext,
    TransitionResult,
    admit,
    apply,
    axes_of,
    derive_resolution,
    is_terminal,
    write_permitted,
)
from actraforge.domain.state_machine import (
    check_state,
    derive_event,
    evaluation_of,
)

DEPTH = 10
REVIEW = MoveToReview(ReviewReason.RUN_LOST, None)
ATTEST_HOLDS = replace(ATTEST, attestation=OperatorAttestation.ATTESTED_GOAL_HOLDS)
BASE_COMMANDS: tuple[Command, ...] = (
    RequestStart(),
    Claim(TOKEN),
    MoveToReview(ReviewReason.START_FAILED, None),
    RequestCancellation(ACTOR),
    RecordRejection(TOKEN, REJECTION),
    REVIEW,
    RiskRelease(OPERATOR, REASON),
)
POLL_AND_CLOSE: tuple[Command, ...] = (RecordEvaluation(), Seal(TOKEN), ATTEST)

type Letter = tuple[Command, TransitionContext]


@dataclass(frozen=True, slots=True)
class Frame:
    """Add evidence to a lane and pair its snapshot with a fixed command set."""

    at: int
    append: tuple[EvidenceRecord, ...] = ()
    commands: tuple[Command, ...] = ()


@dataclass(frozen=True, slots=True)
class Exploration:
    """Explore separate finite snapshot histories for one admitted definition and profile."""

    definition: ActionDefinition
    profile: TargetProfile
    lanes: tuple[tuple[Frame, ...], ...]
    required: frozenset[str]


def _intent(number: int, key: str, at: int, expires_at: int = 150) -> RecordDispatchIntent:
    return RecordDispatchIntent(
        TOKEN,
        replace(
            ATTEMPT,
            attempt_id=f"a{number}",
            attempt_number=number,
            operation_key=key,
            intent_at=at,
            expires_at=expires_at,
        ),
    )


FIRST = Frame(
    100, commands=(*BASE_COMMANDS, _intent(1, ATTEMPT.operation_key, 100), BEGIN_SEND, ABORT)
)
SECOND_SEND = RecordSendStarted(TOKEN, "a2")
SECOND_ABORT = RecordSendAborted(TOKEN, "a2")
THIRD_SEND = RecordSendStarted(TOKEN, "a3")
THIRD_ABORT = RecordSendAborted(TOKEN, "a3")
SECOND_REJECTED = record(
    "resend-rejected",
    EvidenceKind.TARGET_RESPONSE,
    EvidenceAssertion.REJECTED_DEFINITIVE,
    earliest=109,
    latest=109,
    value="a2",
)
FIRST_REJECTED = record(
    "first-rejected",
    EvidenceKind.TARGET_RESPONSE,
    EvidenceAssertion.REJECTED_DEFINITIVE,
    earliest=110,
    latest=110,
)
REPLAYED_PUSH = record(
    "original-push",
    EvidenceKind.OPERATION_STATUS,
    EvidenceAssertion.APPLIED,
    channel=ChannelKind.TARGET_PUSH,
    event_id="e1",
)
REPLAY_EARLIER = record(
    "backdated-duplicate",
    EvidenceKind.OPERATION_STATUS,
    EvidenceAssertion.PENDING,
    earliest=105,
    latest=105,
    channel=ChannelKind.TARGET_PUSH,
    event_id="e1",
)
REPLAY_LATER = replace(
    REPLAY_EARLIER,
    evidence_id="later-duplicate",
    received_at=161,
    assertion=EvidenceAssertion.CANCELLED_FINAL,
    observed=replace(REPLAY_EARLIER.observed, earliest=161, latest=161),
)
STATE_EVENTS = frozenset(f"event/{event}" for event, _ in EVENT_ROWS)
STATE = Exploration(
    replace(CONTEXT.definition, settle_ms=8),
    CONTEXT.profile,
    (
        (
            FIRST,
            Frame(106, commands=(_intent(2, "op", 106), SECOND_SEND, SECOND_ABORT)),
            Frame(108, commands=(_intent(3, "op", 108), THIRD_SEND)),
            Frame(
                109,
                (SECOND_REJECTED,),
                (_intent(3, "op", 109), THIRD_SEND, THIRD_ABORT, _intent(4, "op", 109)),
            ),
            Frame(110, (FIRST_REJECTED,), (SECOND_SEND, SECOND_ABORT, _intent(3, "new", 110, 160))),
            Frame(120, commands=(BEGIN_SEND,)),
        ),
        (
            FIRST,
            Frame(110, (FIRST_REJECTED,), (_intent(2, "new", 110, 160), SECOND_SEND)),
            Frame(111, commands=(_intent(3, "new", 111, 160), THIRD_SEND)),
        ),
        (FIRST, Frame(101, (read("pre-holds", 99, 99),), (BEGIN_SEND,))),
        (
            FIRST,
            Frame(108, (read("after-intent-holds", 108, 108),), (BEGIN_SEND, ABORT)),
            # The read windows overlap and both records arrive before the send cutoff at 110.
            Frame(
                109,
                (replace(read("after-intent-conflict", 108, 108, 2), received_at=109),),
                (BEGIN_SEND, ABORT),
            ),
        ),
        (
            FIRST,
            Frame(160, (REPLAYED_PUSH,), (BEGIN_SEND, ATTEST_HOLDS)),
            Frame(161, (REPLAY_EARLIER, REPLAY_LATER)),
            Frame(175, (read("confirmed-goal", 175, 175),)),
            Frame(176, (read("later-goal-not-met", 176, 176, 2),)),
            Frame(177, (read("undetermined-goal", 177, 177, UNREPRESENTABLE),)),
        ),
        (
            FIRST,
            Frame(110, (read("after-intent-not-holds", 110, 110, 2),), (BEGIN_SEND, ABORT)),
            Frame(
                111, (read("after-intent-unknown", 111, 111, UNREPRESENTABLE),), (BEGIN_SEND, ABORT)
            ),
        ),
    ),
    STATE_EVENTS
    | {
        "decision/DISPATCH",
        "decision/RETRY_SAME_OPERATION_KEY",
        "budget/exhausted",
        "send/same_operation",
        "send/refused_write_not_permitted",
        "intent/refused_after_resend_rejection",
        "intent/refused_after_guard_7_aborts_same_key_resend",
        "decision/new_operation_after_guard_7_abort",
        "decision/resend_new_operation_after_earlier_rejection",
        "sealed/VERIFIED",
        "sealed/APPLIED_GOAL_NOT_MET",
        "sealed/ALREADY_SATISFIED",
        "sealed/CANCELLED",
        "sealed/REJECTED",
        "sealed/CLOSED_BY_OPERATOR",
        "verification/VERIFIED",
        "verification/NOT_SATISFIED",
        "verification/ALREADY_SATISFIED",
        "verification/DISPUTED",
        "post_close/2",
        "post_close/3",
        "post_close/4",
        "refusal/EVIDENCE_SNAPSHOT_STALE",
        "refusal/SEND_CUTOFF_PASSED",
        "refusal/INTENT_OUTSTANDING",
    },
)
RECONCILE = Exploration(
    replace(CONTEXT.definition, retry_safety=RetrySafety.RECONCILE_FIRST),
    CONTEXT.profile,
    (
        (
            FIRST,
            Frame(
                170,
                (REJECTED,),
                (_intent(2, "new", 170, 220), SECOND_SEND, RequestCancellation(ACTOR)),
            ),
            Frame(171, (APPLIED,), (SECOND_SEND, RecordSendAborted(TOKEN, "a2"))),
        ),
    ),
    frozenset(
        {
            "event/SEND_STARTED",
            "decision/NEW_ATTEMPT",
            "send/new_operation",
            "sealed/NOT_APPLIED",
            "post_close/1",
            "send/contrary_evidence",
        }
    ),
)
NEVER_RETRY = replace(
    EFFECT_DEFINITION,
    retry_safety=RetrySafety.NEVER_RETRY,
    attempt_budget=1,
    max_dispatch_latency_ms=12,
)
EFFECT_ACTION = Exploration(
    NEVER_RETRY,
    CONTEXT.profile,
    ((FIRST, Frame(160, (EFFECT,)), Frame(161, (REJECTED,))),),
    frozenset(
        {"event/SEND_STARTED", "budget/exhausted", "sealed/VERIFIED", "verification/DISPUTED"}
    ),
)
BLIND_EFFECT = Exploration(
    NEVER_RETRY,
    replace(CONTEXT.profile, sources=()),
    ((FIRST, Frame(160, (APPLIED,))),),
    frozenset({"event/SEND_STARTED", "sealed/APPLIED_UNVERIFIED"}),
)

LIFECYCLE_MOVES = {
    (Lifecycle.PENDING, Lifecycle.START_REQUESTED): (RequestStart,),
    (Lifecycle.START_REQUESTED, Lifecycle.RUNNING): (Claim,),
    (Lifecycle.START_REQUESTED, Lifecycle.REVIEW): (MoveToReview,),
    (Lifecycle.RUNNING, Lifecycle.REVIEW): (MoveToReview,),
    (Lifecycle.RUNNING, Lifecycle.CLOSED): (Seal, AcceptAttestation),
    (Lifecycle.REVIEW, Lifecycle.CLOSED): (Seal, AcceptAttestation),
}
RESERVATION_MOVES = {
    (ReservationState.RESERVED, ReservationState.QUARANTINED),
    (ReservationState.RESERVED, ReservationState.RELEASED),
    (ReservationState.QUARANTINED, ReservationState.RELEASED),
}
SEND_MOVES = {(SendState.INTENT, SendState.SENDING), (SendState.INTENT, SendState.ABORTED)}


def _has_intent(state: ActionState) -> bool:
    return any(attempt.send is SendState.INTENT for attempt in state.attempts)


def _check_state(state: ActionState, context: TransitionContext) -> None:
    check_state(state, context)  # ST-11, SM-13
    assert replace(state) == state  # ST-11, SM-1 through SM-12
    if state.lifecycle in (Lifecycle.REVIEW, Lifecycle.CLOSED):
        assert not _has_intent(state), "ST-13: intent in review or closed"


def _check_current(state: ActionState, context: TransitionContext, rule: str) -> None:
    evaluation = evaluation_of(state, context)
    assert evaluation.verification is state.verification, rule
    assert [(item.attempt_id, item.assessment) for item in evaluation.attempts] == [
        (attempt.record.attempt_id, attempt.assessment) for attempt in state.attempts
    ], rule


def _check_transition(
    before: ActionState, command: Command, context: TransitionContext, result: TransitionResult
) -> None:
    after = result.state
    event = result.event
    if context.evidence_watermark >= before.evidence_watermark:
        availability = AVAILABILITY[type(command).__name__, before.lifecycle]
        assert (result.code is RefusalCode.LIFECYCLE_NOT_ALLOWED) == (availability == "refuse")
        if availability == "unchanged":
            assert isinstance(result.code, NoChangeCode)
    assert result.code not in (
        RefusalCode.RESULT_STATE_INVALID,
        RefusalCode.EVALUATION_MISMATCH,
        RefusalCode.STICKY_CONCLUSION_DROPPED,
    ), f"ST-15/ST-16: {result.code}"
    if all(attempt.record.intent_at <= context.runtime_time for attempt in before.attempts):
        assert result.code is not RefusalCode.EVALUATION_INPUT_INVALID, "ST-16"
    if event is None:
        assert after is before, "ST-7: refused or unchanged command mutated the state"
        assert not isinstance(result.code, EventType)
        return
    if before.lifecycle is not after.lifecycle:
        assert isinstance(command, LIFECYCLE_MOVES[before.lifecycle, after.lifecycle]), "ST-1"
    if before.sealed is not None:
        assert after.sealed is before.sealed, "ST-1"
        assert after.lifecycle is Lifecycle.CLOSED, "ST-1"
        assert after == replace(
            before,
            attempts=after.attempts,
            verification=after.verification,
            verification_disputed=after.verification_disputed,
            post_close_dispute=after.post_close_dispute,
            sequence=after.sequence,
            evidence_watermark=after.evidence_watermark,
        ), "ST-10"
    if before.reservation is not after.reservation:
        assert (before.reservation, after.reservation) in RESERVATION_MOVES, "ST-2"
    if isinstance(command, (RecordDispatchIntent, RecordSendStarted)):
        assert before.reservation is not ReservationState.RELEASED, "ST-2"
    if isinstance(command, RecordDispatchIntent):
        assert before.lifecycle is Lifecycle.RUNNING, "ST-3"
        assert command.token == before.claim_token, "ST-3"
        assert not before.cancellation_requested, "ST-3"
        assert before.rejection is None, "ST-3"
        _check_current(before, context, "ST-3")
        _check_current(after, context, "ST-15")
        assert write_permitted(axes_of(before, context)), "ST-3"
        start = apply(after, RecordSendStarted(command.token, command.attempt.attempt_id), context)
        assert start.event is not None, f"ST-17: send start returned {start.code}"
    if before.claim_token is not None:
        assert after.claim_token == before.claim_token, "ST-4"

    assert len(after.attempts) == len(before.attempts) + isinstance(command, RecordDispatchIntent)
    for old, new in zip(before.attempts, after.attempts[: len(before.attempts)], strict=True):
        assert old.record == new.record, "ST-5"
        if old.send is not new.send:
            assert (old.send, new.send) in SEND_MOVES, "ST-5"
        if old.send is SendState.SENDING:
            assert new.assessment.outcome is not AttemptOutcome.NOT_DISPATCHED, "ST-5"
        if old.not_applied_delivery is not None:
            assert new.not_applied_delivery is old.not_applied_delivery, "ST-6"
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
    assert not before.post_close_dispute or after.post_close_dispute

    assert event.sequence == after.sequence == before.sequence + 1, "ST-7"
    assert event.event_type is result.code is expected_event(command, before), "ST-7"
    assert event == derive_event(before, after, command, context), "ST-7"
    assert_details(event)
    if isinstance(command, Seal):
        axes = axes_of(before, context)
        assert derive_resolution(axes).resolution is not ActionResolution.DISPUTED, "ST-8"
        assert not (before.cancellation_requested and axes.has_unresolved_attempt), "ST-9"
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
                assert latest.operation_key == attempt.record.operation_key, "ST-12"
                assert latest.target_request_hash == attempt.record.target_request_hash, "ST-12"
                assert latest.expires_at == attempt.record.expires_at, "ST-12"
    assert after.evidence_watermark == context.evidence_watermark >= before.evidence_watermark, (
        "ST-14"
    )


def _check_closure(state: ActionState, context: TransitionContext) -> None:
    """Witness ST-13 using only the permitted closure commands."""
    if state.lifecycle is Lifecycle.CLOSED:
        return

    path: list[Letter] = []

    def advance(command: Command) -> ActionState:
        path.append((command, context))
        try:
            result = apply(state, command, context)
            _check_transition(state, command, context, result)
            return result.state
        except (AssertionError, ValueError) as error:
            error.add_note(f"ST-13 witness: {describe_path(tuple(path))}")
            raise

    if state.lifecycle is Lifecycle.PENDING:
        state = advance(RequestStart())
    if state.lifecycle is Lifecycle.START_REQUESTED:
        state = advance(MoveToReview(ReviewReason.START_FAILED, None))
    if _has_intent(state):
        state = advance(REVIEW)
    state = advance(RecordEvaluation())
    closed = advance(Seal(state.claim_token))
    if closed.lifecycle is not Lifecycle.CLOSED:
        closed = advance(ATTEST)
    assert closed.lifecycle is Lifecycle.CLOSED, (
        f"ST-13: no closure after {describe_path(tuple(path))}"
    )


def _check_snapshot(state: ActionState, context: TransitionContext) -> None:
    """ST-16 applies to every append-only, time-valid snapshot in the lane."""
    if context.evidence_watermark < state.evidence_watermark or any(
        attempt.record.intent_at > context.runtime_time for attempt in state.attempts
    ):
        return
    command = RecordEvaluation()
    try:
        evaluation_of(state, context)
        _check_transition(state, command, context, apply(state, command, context))
    except (AssertionError, ValueError) as error:
        error.add_note(f"ST-16 probe: {describe_path(((command, context),))}")
        raise


def describe_path(path: tuple[Letter, ...]) -> str:
    """Show the commands, times and evidence prefixes that led to a failure."""
    return " -> ".join(
        f"{type(command).__name__}({command!r}) at {context.runtime_time} "
        f"(evidence {[record.evidence_id for record in context.evidence]})"
        for command, context in path
    )


def _count(
    counts: Counter[str], before: ActionState, letter: Letter, result: TransitionResult
) -> None:
    command, context = letter
    after = result.state
    if isinstance(result.code, RefusalCode):
        counts[f"refusal/{result.code.value}"] += 1
        if (
            isinstance(command, RecordSendStarted)
            and result.code is RefusalCode.WRITE_NOT_PERMITTED
        ):
            counts["send/refused_write_not_permitted"] += 1
        if (
            isinstance(command, RecordSendStarted)
            and result.code is RefusalCode.EVALUATION_NOT_CURRENT
            and context.evidence_watermark > before.evidence_watermark
            and evaluation_of(before, context).has_conflicting_attempt
        ):
            counts["send/contrary_evidence"] += 1
        if (
            isinstance(command, RecordDispatchIntent)
            and result.code is RefusalCode.WRITE_NOT_PERMITTED
            and len(before.attempts) >= 2
        ):
            latest = before.attempts[-1]
            if (
                latest.assessment.delivery is DeliveryStatus.REJECTED
                and latest.assessment.outcome is AttemptOutcome.CONFIRMED_NOT_APPLIED
                and any(
                    attempt.record.operation_key == latest.record.operation_key
                    and attempt.assessment.outcome is AttemptOutcome.UNKNOWN
                    for attempt in before.attempts[:-1]
                )
            ):
                counts["intent/refused_after_resend_rejection"] += 1
        return
    event = result.event
    if event is None:
        return
    counts[f"event/{event.event_type.value}"] += 1
    if isinstance(command, RecordSendStarted):
        sent = [item.record for item in before.attempts if item.send is SendState.SENDING]
        if sent:
            key = before.attempts[-1].record.operation_key
            kind = (
                "same_operation"
                if any(item.operation_key == key for item in sent)
                else "new_operation"
            )
            counts[f"send/{kind}"] += 1
    if event.detail and event.detail.decision_kind is not None:
        counts[f"decision/{event.detail.decision_kind.value}"] += 1
        if (
            isinstance(command, RecordDispatchIntent)
            and event.detail.decision_kind is DecisionKind.RETRY_SAME_OPERATION_KEY
            and before.attempts[-1].send is SendState.SENDING
            and before.attempts[-1].assessment.outcome is AttemptOutcome.UNKNOWN
            and any(
                item.record.operation_key != command.attempt.operation_key
                and item.assessment.delivery is DeliveryStatus.REJECTED
                and item.assessment.outcome is AttemptOutcome.CONFIRMED_NOT_APPLIED
                for item in before.attempts[:-1]
            )
        ):
            # ST-17 already checked that the send start applied in this context.
            counts["decision/resend_new_operation_after_earlier_rejection"] += 1
    if before.sealed is None and after.sealed is not None:
        counts[f"sealed/{after.sealed.value}"] += 1
    if before.verification is not after.verification:
        counts[f"verification/{after.verification.value}"] += 1
    if isinstance(command, RecordDispatchIntent) and not axes_of(after, context).budget_remaining:
        counts["budget/exhausted"] += 1
    if before.sealed is None or before.post_close_dispute:
        return

    # Exercise each §9 trigger independently, so one rule cannot mask a missing one.
    derived = derive_resolution(axes_of(after, context)).resolution
    changed = before.verification is not after.verification
    rules = (
        any(
            not old.conflict_recorded and new.conflict_recorded
            for old, new in zip(before.attempts, after.attempts, strict=True)
        ),
        changed and after.verification is GoalVerification.DISPUTED,
        before.sealed is not ActionResolution.CLOSED_BY_OPERATOR
        and is_terminal(derived)
        and derived is not before.sealed,
        before.sealed is ActionResolution.CLOSED_BY_OPERATOR
        and changed
        and (
            (
                after.attestation is OperatorAttestation.ATTESTED_GOAL_HOLDS
                and after.verification is GoalVerification.NOT_SATISFIED
            )
            or (
                after.attestation is OperatorAttestation.ATTESTED_GOAL_NOT_MET
                and after.verification
                in (GoalVerification.VERIFIED, GoalVerification.ALREADY_SATISFIED)
            )
        ),
    )
    assert after.post_close_dispute == any(rules), "§9"
    if sum(rules) == 1:
        counts[f"post_close/{rules.index(True) + 1}"] += 1


def _check_after_guard_7_abort(
    before: ActionState,
    command: RecordSendAborted,
    context: TransitionContext,
    after: ActionState,
    alphabet: list[Letter],
    counts: Counter[str],
) -> None:
    start = RecordSendStarted(command.token, command.attempt_id)
    if apply(before, start, context).code is not RefusalCode.WRITE_NOT_PERMITTED:
        return
    for intent, intent_context in alphabet:
        if (
            not isinstance(intent, RecordDispatchIntent)
            or intent_context != context
            or intent.attempt.attempt_number != len(after.attempts) + 1
        ):
            continue
        result = apply(after, intent, context)
        _check_transition(after, intent, context, result)
        if (
            result.code is RefusalCode.WRITE_NOT_PERMITTED
            and len(after.attempts) == 3
            and all(
                item.record.operation_key == intent.attempt.operation_key for item in after.attempts
            )
            and after.attempts[0].assessment.outcome is AttemptOutcome.UNKNOWN
            and after.attempts[1].assessment.delivery is DeliveryStatus.REJECTED
            and after.attempts[1].assessment.outcome is AttemptOutcome.CONFIRMED_NOT_APPLIED
        ):
            counts["intent/refused_after_guard_7_aborts_same_key_resend"] += 1
        if (
            result.event is not None
            and result.event.detail is not None
            and result.event.detail.decision_kind is DecisionKind.NEW_ATTEMPT
        ):
            counts["decision/new_operation_after_guard_7_abort"] += 1


def _explore(case: Exploration, lane: tuple[Frame, ...], counts: Counter[str]) -> int:
    evidence: tuple[EvidenceRecord, ...] = ()
    contexts: list[TransitionContext] = []
    alphabet: list[Letter] = []
    for frame in lane:
        evidence += frame.append
        context = TransitionContext(
            case.definition, case.profile, CONTEXT.payload, evidence, len(evidence), frame.at
        )
        contexts.append(context)
        alphabet.extend((command, context) for command in (*frame.commands, *POLL_AND_CLOSE))
    initial = admit(
        TENANT, ACTION, case.definition, case.profile, CONTEXT.payload, contexts[0].runtime_time
    )
    counts[f"event/{initial.event.event_type.value}"] += 1
    seen = {initial.state}
    queue: deque[tuple[ActionState, tuple[Letter, ...]]] = deque([(initial.state, ())])
    while queue:
        before, path = queue.popleft()
        state_context = path[-1][1] if path else contexts[0]
        try:
            _check_state(before, state_context)
            for context in contexts:
                _check_snapshot(before, context)
            # An earlier clock reading on a command with no time guard can follow an intent.
            # Reuse the same snapshot for closure at a time valid for all recorded attempts.
            closure_time = max(
                (state_context.runtime_time, *(item.record.intent_at for item in before.attempts))
            )
            _check_closure(before, replace(state_context, runtime_time=closure_time))
            if len(path) == DEPTH:
                continue
            for letter in alphabet:
                command, context = letter
                try:
                    result = apply(before, command, context)
                    _check_transition(before, command, context, result)
                    _count(counts, before, letter, result)
                    if isinstance(command, RecordSendAborted) and result.event is not None:
                        _check_after_guard_7_abort(
                            before, command, context, result.state, alphabet, counts
                        )
                except (AssertionError, ValueError) as error:
                    error.add_note(f"Command sequence: {describe_path((*path, letter))}")
                    raise
                # §10.4: event numbering does not decide transitions.
                if result.event is None:
                    continue
                key = replace(result.state, sequence=1)
                if key not in seen:
                    seen.add(key)
                    queue.append((result.state, (*path, letter)))
        except (AssertionError, ValueError) as error:
            error.add_note(f"Reachable state after: {describe_path(path)}")
            raise
    return len(seen)


@pytest.mark.parametrize(
    "case",
    [STATE, RECONCILE, EFFECT_ACTION, BLIND_EFFECT],
    ids=[
        "state-idempotent",
        "state-reconcile-first",
        "effect-never-retry",
        "effect-never-retry-blind",
    ],
)
def test_explore_st1_through_st17(case: Exploration) -> None:
    begin = perf_counter()
    counts: Counter[str] = Counter()
    states = [_explore(case, lane, counts) for lane in case.lanes]
    print(
        f"{case.definition.action_kind.value}/{case.definition.retry_safety.value} "
        f"depth={DEPTH}, states per lane={states}, total={sum(states)}, "
        f"{perf_counter() - begin:.3f}s"
    )
    print({key: value for key, value in sorted(counts.items()) if not key.startswith("refusal/")})
    assert not (case.required - counts.keys())
