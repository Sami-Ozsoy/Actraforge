"""Compare pure action transitions with the week 3 contract."""

import re
from dataclasses import asdict, fields, replace
from enum import StrEnum
from inspect import signature
from pathlib import Path
from typing import get_args

import pytest
from test_evaluation_contract import (
    APPLIED,
    ATTEMPT,
    DEFINITION,
    HASH,
    PAYLOAD,
    PROFILE,
    REJECTED,
    TENANT,
    read,
    record,
)

import actraforge.domain.state_machine as state_machine
from actraforge.domain import (
    AcceptAttestation,
    ActionResolution,
    ActionState,
    AttemptAssessment,
    AttemptOutcome,
    AttemptState,
    Cancellation,
    CanonicalValueError,
    ChannelKind,
    Claim,
    Command,
    DecisionKind,
    EventDetail,
    EventType,
    EvidenceAssertion,
    EvidenceKind,
    EvidenceRecord,
    GoalPair,
    GoalVerification,
    IdempotencyWindow,
    Lifecycle,
    LifecycleEvent,
    MoveToReview,
    NoChangeCode,
    OperatorAttestation,
    PayloadSource,
    Principal,
    PrincipalKind,
    ReasonCode,
    RecordDispatchIntent,
    RecordEvaluation,
    RecordRejection,
    RecordSendAborted,
    RecordSendStarted,
    RefusalCode,
    RejectionReason,
    ReleaseKind,
    RequestCancellation,
    RequestStart,
    ReservationState,
    RetrySafety,
    ReviewReason,
    RiskRelease,
    Seal,
    SendState,
    StateGoal,
    StateMachineError,
    TransitionContext,
    TransitionResult,
    WriteHistoryOutcome,
    admit,
    apply,
    axes_of,
    canonical_object,
    derive_resolution,
    write_permitted,
)
from actraforge.domain import AssessmentBasis as Basis
from actraforge.domain import DeliveryStatus as Delivery
from actraforge.domain.action import (
    definition_hash,
    payload_hash,
    profile_hash,
)
from actraforge.domain.evaluation import (
    EvaluationResult,
)
from actraforge.domain.state_machine import (
    cancellation_of,
    check_state,
    derive_event,
    evaluation_of,
    recorded_conclusions,
)

CONTRACT = (
    Path(__file__).resolve().parents[2] / "docs" / "contracts" / "STATE_MACHINE.md"
).read_text(encoding="utf-8")
CONTEXT = TransitionContext(
    replace(DEFINITION, max_dispatch_latency_ms=12), PROFILE, PAYLOAD, (), 0, 100
)
OPERATOR = Principal(PrincipalKind.OPERATOR, "private-operator-id", TENANT, "private-subject", None)
ACTOR = replace(OPERATOR, kind=PrincipalKind.AGENT, id="private-agent-id")
FOREIGN = replace(OPERATOR, tenant="foreign-tenant")
TOKEN = "private-claim-token"
OTHER = "other-claim-token"
REASON = "private-operator-reason"
ACTION = ATTEMPT.action_id
REJECTION = RejectionReason.POLICY_DENIED
ATTEST = AcceptAttestation(OPERATOR, OperatorAttestation.RISK_ACCEPTED, REASON)
FIRST = RecordDispatchIntent(TOKEN, ATTEMPT)
BEGIN_SEND = RecordSendStarted(TOKEN, ATTEMPT.attempt_id)
ABORT = RecordSendAborted(TOKEN, ATTEMPT.attempt_id)
PENDING = admit(TENANT, ACTION, CONTEXT.definition, PROFILE, PAYLOAD, 100).state
UNSENT = AttemptAssessment(
    Delivery.NO_RESPONSE, AttemptOutcome.UNKNOWN, Basis.NO_CONCLUSIVE_EVIDENCE
)
ABORTED = AttemptAssessment(Delivery.NOT_SENT, AttemptOutcome.NOT_DISPATCHED, Basis.DISPATCH_GUARD)
INTENT = AttemptState(ATTEMPT, SendState.INTENT, UNSENT, None, False, False)
NO_APPLY = AttemptAssessment(
    Delivery.REJECTED, AttemptOutcome.CONFIRMED_NOT_APPLIED, Basis.TRUSTED_EVIDENCE
)
APPLIED_ASSESSMENT = AttemptAssessment(
    Delivery.ACKNOWLEDGED, AttemptOutcome.CONFIRMED_APPLIED, Basis.TRUSTED_EVIDENCE
)
CONFLICT = AttemptAssessment(
    Delivery.NO_RESPONSE, AttemptOutcome.UNKNOWN, Basis.CONFLICTING_EVIDENCE
)


def table(header: str, *, section: str | None = None) -> list[list[str]]:
    """Read the Markdown table below the named header."""
    lines = iter(CONTRACT.splitlines())
    if section is not None:
        assert any(line == section for line in lines), section
    assert any(line.startswith(header) for line in lines), header
    assert next(lines).startswith("| ---"), header
    rows = []
    for line in lines:
        if not line.startswith("|"):
            break
        cells = [field.strip() for field in line.split("|")[1:-1]]
        rows.append(
            [
                cell.strip("`") if cell.count("`") == 2 and cell.endswith("`") else cell
                for cell in cells
            ]
        )
    assert rows, header
    return rows


def members_list(label: str) -> set[str]:
    """Read a contiguous list of enum members after a contract label."""
    start = re.search(rf"^`{label}`[^\n]*:\n", CONTRACT, re.MULTILINE)
    assert start is not None
    text = CONTRACT[start.end() :].split("\n\n", 1)[0]
    return set(re.findall(r"^- `([A-Z_]+)`[;.]", text, re.MULTILINE))


EVENT_ROWS = table("| Event type | Transition |")
REFUSAL_ROWS = {RefusalCode[name]: guard for name, guard in table("| Code | Guard |")}
DISPATCH_GUARDS = {
    guard: tuple(RefusalCode[name] for name in re.findall(r"`([A-Z_]+)`", refusal))
    if "`" in refusal
    else (RefusalCode[refusal],)
    for guard, _, refusal in table("| Guard | Condition | Refusal |", section="### 5.3 Dispatch")
}
EVENT_BY_COMMAND = {
    transition.split()[0].strip("`"): EventType[event]
    for event, transition in EVENT_ROWS
    if transition.split()[0].strip("`") != "RecordEvaluation"
}
LIFECYCLES = tuple(
    Lifecycle[column]
    for column in re.findall(
        r"`([A-Z_]+)`",
        next(line for line in CONTRACT.splitlines() if line.startswith("| Command | `")),
    )
)
AVAILABILITY = {
    (command, lifecycle): cell
    for command, *cells in table("| Command | `PENDING`")
    for lifecycle, cell in zip(LIFECYCLES, cells, strict=True)
}

_DETAIL_NAME = {
    "attempt number": "attempt_number",
    "decision kind": "decision_kind",
    "recovery reason code": "recovery_reason",
    "RejectionReason": "rejection_reason",
    "Cancellation value": "cancellation",
    "ReviewReason": "review_reason",
    "numbers of the attempts aborted": "aborted_attempt_numbers",
    "ReleaseKind": "release_kind",
    "OperatorAttestation": "attestation",
    "post_close_dispute after": "post_close_dispute",
}
DETAIL_FIELDS = {
    EventType[event]: {_DETAIL_NAME[part.strip().replace("`", "")] for part in detail.split(",")}
    for event, detail in table("| Event type | `detail` |")
}


def expected_event(command: Command, before: ActionState) -> EventType:
    """Select the event row for an applied command."""
    name = type(command).__name__
    if isinstance(command, RecordEvaluation):
        for event, transition in EVENT_ROWS:
            if transition.startswith(f"`{name}`") and f"`{before.lifecycle.value}`" in transition:
                return EventType[event]
        pytest.fail(f"Missing event row for {name} in {before.lifecycle}")
    return EVENT_BY_COMMAND[name]


def snapshot(*evidence: EvidenceRecord, at: int = 180) -> TransitionContext:
    """Build an evidence prefix with its commit watermark."""
    return replace(CONTEXT, evidence=evidence, evidence_watermark=len(evidence), runtime_time=at)


def step(
    state: ActionState,
    command: Command,
    code: EventType,
    context: TransitionContext = CONTEXT,
) -> tuple[ActionState, LifecycleEvent]:
    """Require an applied transition and check the shared event contract."""
    result = apply(state, command, context)
    assert result.code is code
    event = result.event
    assert event is not None
    assert event.event_type is expected_event(command, state)
    assert event.sequence == result.state.sequence == state.sequence + 1
    assert event.occurred_at == context.runtime_time
    assert event.lifecycle is result.state.lifecycle
    assert event.reservation is result.state.reservation
    assert event == derive_event(state, result.state, command, context)
    assert result.state.evidence_watermark == context.evidence_watermark
    assert_details(event)
    return result.state, event


def assert_details(event: LifecycleEvent) -> None:
    """Compare the nonempty detail fields with the parsed contract."""
    expected = DETAIL_FIELDS.get(event.event_type)
    assert (event.detail is None) == (expected is None)
    if event.detail is not None:
        assert {
            field for field, value in asdict(event.detail).items() if value is not None
        } == expected


def no_step(
    state: ActionState,
    command: Command,
    code: RefusalCode | NoChangeCode,
    context: TransitionContext = CONTEXT,
) -> None:
    """Require a particular refusal or no-op and preserve object identity."""
    result = apply(state, command, context)
    assert result.code is code
    assert result.state is state
    assert result.event is None


def running() -> ActionState:
    """Advance the admitted action to a claimed run."""
    started, _ = step(PENDING, RequestStart(), EventType.START_REQUESTED)
    state, _ = step(started, Claim(TOKEN), EventType.RUN_CLAIMED)
    return state


def intent() -> ActionState:
    """Record the first dispatch intent."""
    state, _ = step(running(), FIRST, EventType.DISPATCH_INTENT_RECORDED)
    return state


def sending() -> ActionState:
    """Start sending the first operation."""
    state, _ = step(intent(), BEGIN_SEND, EventType.SEND_STARTED)
    return state


def test_contract_enum_members() -> None:
    expected: tuple[tuple[type[StrEnum], set[str]], ...] = (
        (Lifecycle, {lifecycle.name for lifecycle in LIFECYCLES}),
        (EventType, {event for event, _ in EVENT_ROWS}),
        (RefusalCode, {code.name for code in REFUSAL_ROWS}),
        (NoChangeCode, members_list("NoChangeCode")),
        (RejectionReason, members_list("RejectionReason")),
        (ReservationState, {name for name, _ in table("| Member | Leaves by |")}),
        (SendState, {name for name, *_ in table("| Member | Meaning | Leaves by |")}),
        (ReleaseKind, set(re.findall(r"^- `(PLAIN|RISK|NONE)`", CONTRACT, re.MULTILINE))),
        (
            ReviewReason,
            set(re.findall(r"^   - `([A-Z_]+)`:", CONTRACT, re.MULTILINE))
            & {"RUN_LOST", "START_FAILED", "OPERATOR_REQUESTED"},
        ),
    )
    for enum_type, names in expected:
        assert set(enum_type.__members__) == names
        assert all(member.value == member.name for member in enum_type)


def test_dispatch_guard_rows_reference_the_refusal_table() -> None:
    for guard, refusals in DISPATCH_GUARDS.items():
        for refusal in refusals:
            assert guard in REFUSAL_ROWS[refusal].split(", ")


COMMANDS: tuple[Command, ...] = (
    RequestStart(),
    Claim(TOKEN),
    RecordEvaluation(),
    FIRST,
    BEGIN_SEND,
    ABORT,
    RecordRejection(TOKEN, REJECTION),
    RequestCancellation(ACTOR),
    RiskRelease(OPERATOR, REASON),
    MoveToReview(ReviewReason.RUN_LOST, None),
    Seal(TOKEN),
    ATTEST,
)


def test_availability_table() -> None:
    started, _ = step(PENDING, RequestStart(), EventType.START_REQUESTED)
    state = running()
    review, _ = step(state, MoveToReview(ReviewReason.RUN_LOST, None), EventType.MOVED_TO_REVIEW)
    closed, _ = step(review, ATTEST, EventType.ATTESTATION_ACCEPTED)
    states = (PENDING, started, state, review, closed)
    assert {type(command).__name__ for command in COMMANDS} == {
        member.__name__ for member in get_args(Command.__value__)
    }
    assert set(AVAILABILITY) == {
        (type(command).__name__, state.lifecycle) for command in COMMANDS for state in states
    }
    for command in COMMANDS:
        for before in states:
            cell = AVAILABILITY[type(command).__name__, before.lifecycle]
            result = apply(before, command, CONTEXT)
            if cell == "refuse":
                assert result.code is RefusalCode.LIFECYCLE_NOT_ALLOWED
            elif cell == "unchanged":
                assert isinstance(result.code, NoChangeCode)
            else:
                assert cell == "guarded"
                assert result.code is not RefusalCode.LIFECYCLE_NOT_ALLOWED
                continue
            assert result.state is before
            assert result.event is None


def test_admission_and_ac5() -> None:
    admitted = admit(TENANT, ACTION, CONTEXT.definition, PROFILE, PAYLOAD, 38)
    assert admitted.state == PENDING
    assert admitted.state.sequence == 1
    assert admitted.state.evidence_watermark == 0
    assert admitted.state.lifecycle is Lifecycle.PENDING
    assert admitted.state.reservation is ReservationState.RESERVED
    assert admitted.state.verification is GoalVerification.NOT_CHECKED
    assert admitted.state.claim_token is None
    assert admitted.state.rejection is None
    assert admitted.state.sealed is None
    assert admitted.state.attempts == ()
    assert admitted.state.attestation is OperatorAttestation.NONE
    assert not admitted.state.verification_disputed
    assert not admitted.state.cancellation_requested
    assert not admitted.state.post_close_dispute
    assert admitted.state.definition_hash == definition_hash(CONTEXT.definition)
    assert admitted.state.profile_hash == profile_hash(PROFILE)
    assert admitted.state.payload_hash == payload_hash(PAYLOAD)
    assert admitted.event.event_id == '["tenant-a","action",1]'
    assert admitted.event.sequence == 1
    assert admitted.event.event_type is EventType.ACTION_ADMITTED
    assert admitted.event.occurred_at == 38
    assert admitted.event.resolution is ActionResolution.OPEN
    assert_details(admitted.event)

    blind = replace(PROFILE, sources=())
    blind_definition = replace(CONTEXT.definition, write_bumps_state_version=False)
    assert admit(TENANT, ACTION, blind_definition, blind, PAYLOAD, 0).state.verification is (
        GoalVerification.UNVERIFIABLE
    )
    with pytest.raises(StateMachineError, match=r"^AC-5:"):
        admit(TENANT, ACTION, CONTEXT.definition, replace(PROFILE, version=2), PAYLOAD, 38)


def test_admission_rejects_invalid_registered_definition() -> None:
    invalid = replace(CONTEXT.definition, retry_safety=RetrySafety.NEVER_RETRY)
    with pytest.raises(StateMachineError, match=r"^AC-51:"):
        admit(TENANT, ACTION, invalid, PROFILE, PAYLOAD, 100)


def test_admission_rejects_missing_state_goal_pointer_before_it_can_block_closure() -> None:
    goal = StateGoal(CONTEXT.definition.resources[0], (GoalPair("", PayloadSource("/value")),))
    definition = replace(CONTEXT.definition, goal=goal)
    with pytest.raises(StateMachineError, match=r"^§3\.1:.*'/value'"):
        admit(TENANT, ACTION, definition, PROFILE, PAYLOAD, 100)


def test_admission_requires_a_derivable_goal_resource_key() -> None:
    bad_resource = canonical_object((("id", 42),))
    with pytest.raises(StateMachineError, match=r"^AC-30:"):
        admit(TENANT, ACTION, CONTEXT.definition, PROFILE, bad_resource, 100)


def test_sm1_through_sm13() -> None:
    with pytest.raises(StateMachineError, match=r"^SM-1:"):
        replace(PENDING, lifecycle=Lifecycle.CLOSED)
    with pytest.raises(StateMachineError, match=r"^SM-2:"):
        replace(PENDING, lifecycle=Lifecycle.RUNNING)
    with pytest.raises(StateMachineError, match=r"^SM-3:"):
        replace(PENDING, verification=GoalVerification.ALREADY_SATISFIED)
    with pytest.raises(StateMachineError, match=r"^SM-4:"):
        replace(intent(), attempts=(replace(INTENT, record=replace(ATTEMPT, attempt_number=2)),))
    with pytest.raises(StateMachineError, match=r"^SM-5:"):
        replace(intent(), reservation=ReservationState.RESERVED)
    with pytest.raises(StateMachineError, match=r"^SM-6:"):
        replace(PENDING, lifecycle=Lifecycle.CLOSED, sealed=ActionResolution.CANCELLED)
    with pytest.raises(StateMachineError, match=r"^SM-7:"):
        replace(INTENT, send=SendState.ABORTED)
    with pytest.raises(StateMachineError, match=r"^SM-7:"):
        replace(intent(), lifecycle=Lifecycle.REVIEW)
    with pytest.raises(StateMachineError, match=r"^SM-8:"):
        replace(INTENT, send=SendState.SENDING, assessment=NO_APPLY)
    with pytest.raises(StateMachineError, match=r"^SM-9:"):
        replace(INTENT, send=SendState.SENDING, assessment=APPLIED_ASSESSMENT)
    with pytest.raises(StateMachineError, match=r"^SM-10:"):
        replace(running(), verification=GoalVerification.DISPUTED)
    with pytest.raises(StateMachineError, match=r"^SM-11:"):
        replace(running(), attestation=OperatorAttestation.RISK_ACCEPTED)
    with pytest.raises(StateMachineError, match=r"^SM-12:"):
        replace(PENDING, post_close_dispute=True)
    with pytest.raises(StateMachineError, match=r"^SM-13:"):
        check_state(replace(running(), verification=GoalVerification.VERIFIED), CONTEXT)


def test_gd_context_hashes_match_action_hashes() -> None:
    assert CONTEXT.definition_hash == definition_hash(CONTEXT.definition)
    assert CONTEXT.profile_hash == profile_hash(CONTEXT.profile)
    assert CONTEXT.payload_hash == payload_hash(CONTEXT.payload)


def test_gd_context_constructor_excludes_derived_hashes() -> None:
    assert {"definition_hash", "profile_hash", "payload_hash"}.isdisjoint(
        signature(TransitionContext).parameters
    )


def test_gd_context_replace_recomputes_derived_hashes() -> None:
    updated = replace(
        CONTEXT,
        definition=replace(CONTEXT.definition, version=2),
        profile=replace(CONTEXT.profile, version=2),
        payload="updated payload",
    )
    assert updated.definition_hash == definition_hash(updated.definition)
    assert updated.profile_hash == profile_hash(updated.profile)
    assert updated.payload_hash == payload_hash(updated.payload)


def test_guards_gd_gv_availability_claim_and_principal() -> None:
    started, _ = step(PENDING, RequestStart(), EventType.START_REQUESTED)
    watermarked, _ = step(PENDING, RequestStart(), EventType.START_REQUESTED, snapshot(APPLIED))
    for wrong in (
        replace(CONTEXT, definition=replace(CONTEXT.definition, version=2)),
        replace(CONTEXT, profile=replace(PROFILE, version=2)),
        replace(CONTEXT, payload="wrong payload"),
    ):
        no_step(watermarked, FIRST, RefusalCode.DEFINITION_MISMATCH, wrong)
    no_step(watermarked, FIRST, RefusalCode.EVIDENCE_SNAPSHOT_STALE)
    no_step(started, FIRST, RefusalCode.LIFECYCLE_NOT_ALLOWED)
    no_step(started, RequestStart(), NoChangeCode.ALREADY_START_REQUESTED)
    no_step(started, Claim(""), RefusalCode.INVALID_COMMAND)
    state = running()
    no_step(state, RequestStart(), NoChangeCode.LOOKUP_ONLY)
    no_step(state, Claim(TOKEN), NoChangeCode.CLAIM_ALREADY_HELD)
    no_step(state, Claim(OTHER), RefusalCode.CLAIM_HELD_BY_OTHER_RUN)
    no_step(state, replace(FIRST, token=OTHER), RefusalCode.CLAIM_TOKEN_MISMATCH)
    no_step(state, RequestCancellation(FOREIGN), RefusalCode.TENANT_MISMATCH)
    no_step(state, RiskRelease(FOREIGN, ""), RefusalCode.TENANT_MISMATCH)
    no_step(state, RiskRelease(ACTOR, ""), RefusalCode.NOT_AN_OPERATOR)
    no_step(state, RiskRelease(OPERATOR, ""), RefusalCode.REASON_REQUIRED)
    no_step(state, RiskRelease(OPERATOR, REASON), RefusalCode.RESERVATION_NOT_QUARANTINED)


@pytest.mark.parametrize("reason", ["", " \t\n\u2003"])
def test_gp_requires_nonblank_operator_reasons(reason: str) -> None:
    state = sending()
    no_step(state, RiskRelease(OPERATOR, reason), RefusalCode.REASON_REQUIRED)
    no_step(state, replace(ATTEST, reason=reason), RefusalCode.REASON_REQUIRED)


def test_dispatch_guards_and_expiry() -> None:
    state = running()
    pre_holds = read("pre-holds", 90, 90)
    with_goal = snapshot(pre_holds, at=100)
    no_step(state, FIRST, RefusalCode.EVALUATION_NOT_CURRENT, with_goal)
    satisfied, _ = step(state, RecordEvaluation(), EventType.EVALUATION_RECORDED, with_goal)
    no_step(satisfied, FIRST, RefusalCode.WRITE_NOT_PERMITTED, with_goal)
    no_step(state, RecordEvaluation(), NoChangeCode.EVALUATION_UNCHANGED)
    no_step(state, FIRST, RefusalCode.EVALUATION_INPUT_INVALID, snapshot(APPLIED, at=100))
    no_step(state, FIRST, RefusalCode.ATTEMPT_MISMATCH, snapshot(at=101))
    no_step(
        state,
        replace(FIRST, attempt=replace(ATTEMPT, expires_at=151)),
        RefusalCode.ATTEMPT_MISMATCH,
    )
    no_step(
        state,
        replace(FIRST, attempt=replace(ATTEMPT, action_id="foreign-action")),
        RefusalCode.ATTEMPT_MISMATCH,
    )

    aborted, _ = step(intent(), ABORT, EventType.SEND_ABORTED)
    second = replace(ATTEMPT, attempt_id="a2", attempt_number=2)
    no_step(aborted, RecordDispatchIntent(TOKEN, second), RefusalCode.OPERATION_KEY_REUSED)
    no_step(
        aborted,
        RecordDispatchIntent(TOKEN, replace(second, attempt_id=ATTEMPT.attempt_id)),
        RefusalCode.ATTEMPT_MISMATCH,
    )
    no_step(
        aborted,
        RecordDispatchIntent(TOKEN, replace(second, operation_key="next", intent_at=99)),
        RefusalCode.EVALUATION_INPUT_INVALID,
        snapshot(at=99),
    )
    for command in (RecordDispatchIntent(TOKEN, second), Seal(TOKEN), ATTEST):
        # The evaluation would refuse the future intent if G-E ran first.
        (intent_outstanding,) = DISPATCH_GUARDS["G-I"]
        no_step(intent(), command, intent_outstanding, snapshot(at=99))
    no_step(intent(), Seal(OTHER), RefusalCode.CLAIM_TOKEN_MISMATCH, snapshot(at=99))
    no_step(
        intent(),
        replace(ATTEST, attestation=OperatorAttestation.NONE),
        RefusalCode.INVALID_COMMAND,
        snapshot(at=99),
    )
    released, _ = step(intent(), RiskRelease(OPERATOR, REASON), EventType.RESERVATION_RISK_RELEASED)
    no_step(released, FIRST, RefusalCode.RESERVATION_RELEASED)
    no_step(released, BEGIN_SEND, RefusalCode.RESERVATION_RELEASED)
    step(released, ABORT, EventType.SEND_ABORTED)


def test_send_review_cancellation_and_closure_guards() -> None:
    state = running()
    no_step(state, BEGIN_SEND, RefusalCode.SEND_STATE_CONFLICT)
    no_step(state, ABORT, RefusalCode.SEND_STATE_CONFLICT)
    no_step(intent(), replace(BEGIN_SEND, token=OTHER), RefusalCode.CLAIM_TOKEN_MISMATCH)
    no_step(intent(), replace(ABORT, token=OTHER), RefusalCode.CLAIM_TOKEN_MISMATCH)
    no_step(intent(), BEGIN_SEND, RefusalCode.SEND_CUTOFF_PASSED, snapshot(at=111))
    no_step(intent(), BEGIN_SEND, RefusalCode.CLOCK_REGRESSION, snapshot(at=99))
    no_step(intent(), BEGIN_SEND, RefusalCode.EVALUATION_INPUT_INVALID, snapshot(APPLIED, at=100))
    step(intent(), BEGIN_SEND, EventType.SEND_STARTED, snapshot(at=110))
    no_step(sending(), ABORT, RefusalCode.SEND_STATE_CONFLICT)
    cancelled, _ = step(state, RequestCancellation(ACTOR), EventType.CANCELLATION_REQUESTED)
    no_step(cancelled, RequestCancellation(ACTOR), NoChangeCode.CANCELLATION_ALREADY_REQUESTED)
    no_step(cancelled, FIRST, RefusalCode.CANCELLATION_REQUESTED)
    no_step(cancelled, RecordRejection(TOKEN, REJECTION), RefusalCode.CANCELLATION_REQUESTED)
    rejected, _ = step(state, RecordRejection(TOKEN, REJECTION), EventType.REJECTION_RECORDED)
    no_step(rejected, FIRST, RefusalCode.REJECTION_RECORDED)
    no_step(rejected, RecordRejection(TOKEN, REJECTION), RefusalCode.REJECTION_RECORDED)
    no_step(rejected, RequestCancellation(ACTOR), RefusalCode.REJECTION_RECORDED)
    no_step(
        state, MoveToReview(ReviewReason.START_FAILED, None), RefusalCode.REVIEW_REASON_NOT_ALLOWED
    )
    no_step(
        state, MoveToReview(ReviewReason.RUN_LOST, OPERATOR), RefusalCode.REVIEW_REASON_NOT_ALLOWED
    )
    no_step(
        state,
        MoveToReview(ReviewReason.OPERATOR_REQUESTED, None),
        RefusalCode.REVIEW_REASON_NOT_ALLOWED,
    )
    no_step(
        state, MoveToReview(ReviewReason.OPERATOR_REQUESTED, ACTOR), RefusalCode.NOT_AN_OPERATOR
    )
    no_step(
        state, MoveToReview(ReviewReason.OPERATOR_REQUESTED, FOREIGN), RefusalCode.TENANT_MISMATCH
    )
    review, _ = step(
        state, MoveToReview(ReviewReason.OPERATOR_REQUESTED, OPERATOR), EventType.MOVED_TO_REVIEW
    )
    no_step(review, MoveToReview(ReviewReason.START_FAILED, None), NoChangeCode.ALREADY_IN_REVIEW)
    no_step(state, Seal(OTHER), RefusalCode.CLAIM_TOKEN_MISMATCH)
    no_step(state, Seal(TOKEN), RefusalCode.RESOLUTION_NOT_TERMINAL)
    no_step(
        state, replace(ATTEST, attestation=OperatorAttestation.NONE), RefusalCode.INVALID_COMMAND
    )
    no_step(rejected, ATTEST, RefusalCode.RESOLUTION_TERMINAL)
    changed = snapshot(read("pre-holds", 90, 90), at=100)
    no_step(state, Seal(TOKEN), RefusalCode.EVALUATION_NOT_CURRENT, changed)
    no_step(state, ATTEST, RefusalCode.EVALUATION_NOT_CURRENT, changed)
    step(rejected, Seal(TOKEN), EventType.ACTION_SEALED)


def test_evaluation_guards_ea_through_ee(monkeypatch: pytest.MonkeyPatch) -> None:
    state = sending()
    source = snapshot(APPLIED)
    evaluated = evaluation_of(state, source)
    (attempt,) = evaluated.attempts
    with monkeypatch.context() as patch:
        for broken in (
            replace(evaluated, attempts=()),
            replace(evaluated, attempts=(replace(attempt, assessment=ABORTED),)),
        ):
            patch.setattr(
                state_machine, "evaluation_of", lambda _state, _context, result=broken: result
            )
            no_step(state, RecordEvaluation(), RefusalCode.EVALUATION_MISMATCH, source)

    applied_state, _ = step(state, RecordEvaluation(), EventType.EVALUATION_RECORDED, source)
    no_step(
        applied_state,
        RecordEvaluation(),
        RefusalCode.STICKY_CONCLUSION_DROPPED,
        replace(source, evidence=()),
    )
    disputed = replace(state, verification=GoalVerification.DISPUTED, verification_disputed=True)
    with monkeypatch.context() as patch:
        patch.setattr(state_machine, "evaluation_of", lambda _state, _context: evaluated)
        no_step(disputed, RecordEvaluation(), RefusalCode.STICKY_CONCLUSION_DROPPED, source)

    no_step(
        state, RecordEvaluation(), RefusalCode.EVALUATION_INPUT_INVALID, snapshot(APPLIED, at=100)
    )

    with monkeypatch.context() as patch:
        inconsistent = replace(evaluated, verification=GoalVerification.ALREADY_SATISFIED)
        patch.setattr(state_machine, "evaluation_of", lambda _state, _context: inconsistent)
        no_step(state, RecordEvaluation(), RefusalCode.EVALUATION_MISMATCH, source)
    # V-10 is checked by G-S on this forged input state.
    invalid = replace(state, verification=GoalVerification.ALREADY_SATISFIED)
    no_step(invalid, RiskRelease(OPERATOR, REASON), RefusalCode.RESULT_STATE_INVALID, source)


@pytest.mark.parametrize(
    "error", [TypeError("defect"), ValueError("defect"), CanonicalValueError("§5", "defect")]
)
def test_evaluation_defects_propagate(monkeypatch: pytest.MonkeyPatch, error: Exception) -> None:
    def fail(_state: ActionState, _context: TransitionContext) -> None:
        raise error

    state = running()
    monkeypatch.setattr(state_machine, "evaluation_of", fail)
    with pytest.raises(type(error), match="defect"):
        apply(state, RecordEvaluation(), CONTEXT)


def test_intent_records_current_verification_and_allows_send_with_a_fresh_pre_read() -> None:
    context = snapshot(read("pre-dispatch-not-holds", 99, 99, 2), at=100)
    state = running()
    assert evaluation_of(state, context).verification is state.verification
    state, _ = step(state, FIRST, EventType.DISPATCH_INTENT_RECORDED, context)
    assert (
        state.verification
        is evaluation_of(state, context).verification
        is GoalVerification.INCONCLUSIVE
    )
    no_step(state, RecordEvaluation(), NoChangeCode.EVALUATION_UNCHANGED, context)
    step(state, BEGIN_SEND, EventType.SEND_STARTED, context)


@pytest.mark.parametrize("invalid_verification", [False, True])
def test_gs_refuses_intent_when_resulting_evaluation_is_inconsistent(
    monkeypatch: pytest.MonkeyPatch,
    invalid_verification: bool,
) -> None:
    def mismatched(state: ActionState, context: TransitionContext) -> EvaluationResult:
        evaluation = evaluation_of(state, context)
        if not state.attempts:
            return evaluation
        if invalid_verification:
            return replace(evaluation, verification=GoalVerification.DISPUTED)
        return replace(evaluation, attempts=())

    monkeypatch.setattr(state_machine, "evaluation_of", mismatched)
    no_step(running(), FIRST, RefusalCode.RESULT_STATE_INVALID)


def test_state_happy_path() -> None:
    admitted = admit(TENANT, ACTION, CONTEXT.definition, PROFILE, PAYLOAD, 95)
    started, _ = step(admitted.state, RequestStart(), EventType.START_REQUESTED)
    claimed, _ = step(started, Claim(TOKEN), EventType.RUN_CLAIMED)
    no_step(claimed, RecordEvaluation(), NoChangeCode.EVALUATION_UNCHANGED)
    planned, event = step(claimed, FIRST, EventType.DISPATCH_INTENT_RECORDED)
    assert planned.attempts == (INTENT,)
    assert event.detail == EventDetail(1, DecisionKind.DISPATCH, ReasonCode.NO_PRIOR_DISPATCH)
    assert event.resolution is ActionResolution.IN_DOUBT
    sent, event = step(planned, BEGIN_SEND, EventType.SEND_STARTED, snapshot(at=101))
    assert sent.attempts[0].send is SendState.SENDING
    assert event.detail == EventDetail(attempt_number=1)
    observed = snapshot(APPLIED, read("fresh-holds", 175, 175))
    evaluated, event = step(sent, RecordEvaluation(), EventType.EVALUATION_RECORDED, observed)
    assert evaluated.attempts[0].assessment == APPLIED_ASSESSMENT
    assert evaluated.attempts[0].applied_recorded
    assert evaluated.verification is GoalVerification.VERIFIED
    assert event.resolution is ActionResolution.VERIFIED
    sealed, event = step(evaluated, Seal(TOKEN), EventType.ACTION_SEALED, observed)
    assert sealed.sealed is ActionResolution.VERIFIED
    assert sealed.lifecycle is Lifecycle.CLOSED
    assert sealed.reservation is ReservationState.RELEASED
    assert event.detail == EventDetail(release_kind=ReleaseKind.PLAIN)


def test_cancellation_before_dispatch_and_after_send_start() -> None:
    cancelled, event = step(PENDING, RequestCancellation(ACTOR), EventType.CANCELLATION_REQUESTED)
    assert event.detail == EventDetail(cancellation=Cancellation.BEFORE_DISPATCH)
    started, _ = step(cancelled, RequestStart(), EventType.START_REQUESTED)
    claimed, _ = step(started, Claim(TOKEN), EventType.RUN_CLAIMED)
    sealed, event = step(claimed, Seal(TOKEN), EventType.ACTION_SEALED)
    assert sealed.sealed is ActionResolution.CANCELLED
    assert event.detail == EventDetail(release_kind=ReleaseKind.PLAIN)

    sent = sending()
    cancelled, event = step(sent, RequestCancellation(ACTOR), EventType.CANCELLATION_REQUESTED)
    assert event.detail == EventDetail(cancellation=Cancellation.AFTER_POSSIBLE_DISPATCH)
    assert event.resolution is ActionResolution.IN_DOUBT
    assert cancelled.attempts == sent.attempts
    no_step(cancelled, Seal(TOKEN), RefusalCode.RESOLUTION_NOT_TERMINAL)


def test_cancellation_between_intent_and_send_blocks_send_and_seals_after_abort() -> None:
    cancelled, event = step(intent(), RequestCancellation(ACTOR), EventType.CANCELLATION_REQUESTED)
    assert event.detail == EventDetail(cancellation=Cancellation.AFTER_POSSIBLE_DISPATCH)
    no_step(cancelled, BEGIN_SEND, RefusalCode.CANCELLATION_REQUESTED, snapshot(at=99))
    no_step(cancelled, replace(BEGIN_SEND, attempt_id="missing"), RefusalCode.SEND_STATE_CONFLICT)
    no_step(cancelled, FIRST, RefusalCode.CANCELLATION_REQUESTED)
    aborted, event = step(cancelled, ABORT, EventType.SEND_ABORTED)
    assert event.detail == EventDetail(attempt_number=1)
    assert aborted.attempts[0].assessment == ABORTED
    assert cancellation_of(aborted) is Cancellation.BEFORE_DISPATCH
    assert aborted.reservation is ReservationState.QUARANTINED
    sealed, event = step(aborted, Seal(TOKEN), EventType.ACTION_SEALED)
    assert sealed.sealed is ActionResolution.CANCELLED
    assert event.detail == EventDetail(release_kind=ReleaseKind.PLAIN)


def test_rejection_between_intent_and_send_blocks_send() -> None:
    rejected, _ = step(intent(), RecordRejection(TOKEN, REJECTION), EventType.REJECTION_RECORDED)
    no_step(rejected, BEGIN_SEND, RefusalCode.REJECTION_RECORDED, snapshot(at=111))
    no_step(rejected, FIRST, RefusalCode.REJECTION_RECORDED)
    aborted, _ = step(rejected, ABORT, EventType.SEND_ABORTED)
    sealed, event = step(aborted, Seal(TOKEN), EventType.ACTION_SEALED)
    assert sealed.sealed is ActionResolution.REJECTED
    assert event.detail == EventDetail(release_kind=ReleaseKind.PLAIN)


def test_review_on_lost_run_aborts_unsent_attempt() -> None:
    state = intent()
    review, event = step(
        state, MoveToReview(ReviewReason.RUN_LOST, None), EventType.MOVED_TO_REVIEW
    )
    assert event.detail == EventDetail(
        review_reason=ReviewReason.RUN_LOST, aborted_attempt_numbers=(1,)
    )
    assert review.claim_token == state.claim_token == TOKEN
    assert review.lifecycle is Lifecycle.REVIEW
    assert review.attempts[0].send is SendState.ABORTED
    no_step(review, BEGIN_SEND, RefusalCode.LIFECYCLE_NOT_ALLOWED)
    closed, event = step(review, ATTEST, EventType.ATTESTATION_ACCEPTED)
    assert closed.sealed is ActionResolution.CLOSED_BY_OPERATOR
    assert event.detail == EventDetail(
        attestation=OperatorAttestation.RISK_ACCEPTED, release_kind=ReleaseKind.RISK
    )


def test_same_key_retry_and_send_window_boundaries() -> None:
    state = sending()
    resend = replace(ATTEMPT, attempt_id="a2", attempt_number=2, intent_at=183)
    context = snapshot(at=183)
    for incorrect in (
        replace(resend, operation_key="another-key"),
        replace(resend, expires_at=151),
        replace(resend, target_request_hash="v1:sha256:" + "1" * 64),
    ):
        no_step(
            state,
            RecordDispatchIntent(TOKEN, incorrect),
            RefusalCode.RETRY_MUST_REUSE_OPERATION,
            context,
        )
    planned, event = step(
        state, RecordDispatchIntent(TOKEN, resend), EventType.DISPATCH_INTENT_RECORDED, context
    )
    assert event.detail == EventDetail(
        2, DecisionKind.RETRY_SAME_OPERATION_KEY, ReasonCode.UNKNOWN_IDEMPOTENCY_WINDOW_OPEN
    )
    first, retry = [attempt.record for attempt in planned.attempts]
    assert first.operation_key == retry.operation_key == "op"
    assert first.expires_at == retry.expires_at == 150
    assert first.target_request_hash == retry.target_request_hash == HASH
    start = RecordSendStarted(TOKEN, resend.attempt_id)
    sent, _ = step(planned, start, EventType.SEND_STARTED, context)
    assert [attempt.send for attempt in sent.attempts] == [SendState.SENDING, SendState.SENDING]
    no_step(planned, start, RefusalCode.SEND_CUTOFF_PASSED, snapshot(at=184))
    no_step(
        state,
        RecordDispatchIntent(TOKEN, replace(resend, intent_at=220)),
        RefusalCode.WRITE_NOT_PERMITTED,
        snapshot(at=220),
    )


def _plan_resend(budget: int = 3) -> tuple[ActionState, TransitionContext]:
    context = replace(CONTEXT, definition=replace(CONTEXT.definition, attempt_budget=budget))
    pending = admit(TENANT, ACTION, context.definition, PROFILE, PAYLOAD, 100).state
    starting, _ = step(pending, RequestStart(), EventType.START_REQUESTED, context)
    claimed, _ = step(starting, Claim(TOKEN), EventType.RUN_CLAIMED, context)
    planned, _ = step(claimed, FIRST, EventType.DISPATCH_INTENT_RECORDED, context)
    sending, _ = step(planned, BEGIN_SEND, EventType.SEND_STARTED, context)
    resend = replace(ATTEMPT, attempt_id="a2", attempt_number=2, intent_at=105)
    context = replace(context, runtime_time=105)
    planned, event = step(
        sending, RecordDispatchIntent(TOKEN, resend), EventType.DISPATCH_INTENT_RECORDED, context
    )
    assert event.detail == EventDetail(
        2, DecisionKind.RETRY_SAME_OPERATION_KEY, ReasonCode.UNKNOWN_IDEMPOTENCY_WINDOW_OPEN
    )
    return planned, context


@pytest.mark.parametrize(
    ("budget", "refusal"),
    [(3, RefusalCode.RETRY_MUST_REUSE_OPERATION), (2, RefusalCode.WRITE_NOT_PERMITTED)],
)
def test_c4_cancellation_between_resend_intent_and_send_cannot_settle_operation(
    budget: int, refusal: RefusalCode
) -> None:
    planned, context = _plan_resend(budget)
    cancellation = record(
        "early-cancellation",
        EvidenceKind.OPERATION_STATUS,
        EvidenceAssertion.CANCELLED_FINAL,
        earliest=106,
        latest=106,
    )
    context = replace(context, evidence=(cancellation,), evidence_watermark=1, runtime_time=107)
    no_step(planned, RecordEvaluation(), NoChangeCode.EVALUATION_UNCHANGED, context)
    assert planned.attempts[0].assessment.outcome is AttemptOutcome.UNKNOWN
    no_step(planned, Seal(TOKEN), RefusalCode.INTENT_OUTSTANDING, context)

    sent, _ = step(planned, RecordSendStarted(TOKEN, "a2"), EventType.SEND_STARTED, context)
    assert sent.attempts[1].send is SendState.SENDING
    assert all(attempt.assessment.outcome is AttemptOutcome.UNKNOWN for attempt in sent.attempts)
    no_step(sent, RecordEvaluation(), NoChangeCode.EVALUATION_UNCHANGED, context)
    new_operation = replace(
        ATTEMPT,
        attempt_id="a3",
        attempt_number=3,
        operation_key="new",
        intent_at=107,
        expires_at=157,
    )
    no_step(sent, RecordDispatchIntent(TOKEN, new_operation), refusal, context)
    no_step(sent, Seal(TOKEN), RefusalCode.RESOLUTION_NOT_TERMINAL, context)
    assert sent.sealed is None


def test_c4_cancellation_after_arrival_bound_settles_both_sent_attempts() -> None:
    planned, context = _plan_resend()
    sent, _ = step(planned, RecordSendStarted(TOKEN, "a2"), EventType.SEND_STARTED, context)
    # The second intent is at 105, with 12 ms of dispatch latency and 5 ms of clock skew.
    late = snapshot(
        record(
            "late-cancellation",
            EvidenceKind.OPERATION_STATUS,
            EvidenceAssertion.CANCELLED_FINAL,
            earliest=123,
            latest=123,
        ),
        at=123,
    )
    settled, _ = step(sent, RecordEvaluation(), EventType.EVALUATION_RECORDED, late)
    assert [attempt.assessment for attempt in settled.attempts] == [
        AttemptAssessment(
            Delivery.CANCELLED, AttemptOutcome.CONFIRMED_NOT_APPLIED, Basis.TRUSTED_EVIDENCE
        )
    ] * 2


def test_st17_new_operation_can_start_after_guard_7_aborts_a_resend() -> None:
    """ST-17 permits a new key after rejection settles the only sent attempt."""
    planned, _ = _plan_resend()
    rejected = snapshot(
        record(
            "definitive-rejection",
            EvidenceKind.TARGET_RESPONSE,
            EvidenceAssertion.REJECTED_DEFINITIVE,
            earliest=106,
            latest=106,
        ),
        at=107,
    )
    send = RecordSendStarted(TOKEN, "a2")
    no_step(planned, send, RefusalCode.EVALUATION_NOT_CURRENT, rejected)
    recorded, _ = step(planned, RecordEvaluation(), EventType.EVALUATION_RECORDED, rejected)
    assert recorded.attempts[0].assessment == NO_APPLY
    assert recorded.attempts[1].send is SendState.INTENT
    no_step(recorded, send, RefusalCode.WRITE_NOT_PERMITTED, rejected)
    aborted, _ = step(recorded, RecordSendAborted(TOKEN, "a2"), EventType.SEND_ABORTED, rejected)
    axes = axes_of(aborted, rejected)
    assert axes.latest_operation_settled
    assert axes.history is WriteHistoryOutcome.ALL_CONFIRMED_NOT_APPLIED
    assert write_permitted(axes)
    new_operation = replace(
        ATTEMPT,
        attempt_id="a3",
        attempt_number=3,
        operation_key="new",
        intent_at=rejected.runtime_time,
        expires_at=rejected.runtime_time + 50,
    )
    next_intent, event = step(
        aborted,
        RecordDispatchIntent(TOKEN, new_operation),
        EventType.DISPATCH_INTENT_RECORDED,
        rejected,
    )
    assert event.detail == EventDetail(
        3, DecisionKind.NEW_ATTEMPT, ReasonCode.ALL_CONFIRMED_NOT_APPLIED_RETRY_PERMITTED
    )
    assert not axes_of(next_intent, rejected).latest_operation_settled
    step(next_intent, RecordSendStarted(TOKEN, "a3"), EventType.SEND_STARTED, rejected)


def test_st17_settled_resend_blocks_dispatch_intent_while_first_attempt_is_unknown() -> None:
    """ST-17 stops the next intent without resolving the first attempt."""
    planned, context = _plan_resend()
    assert planned.attempts[0].assessment.outcome is AttemptOutcome.UNKNOWN
    sent, _ = step(planned, RecordSendStarted(TOKEN, "a2"), EventType.SEND_STARTED, context)
    rejected = snapshot(
        record(
            "resend-rejected",
            EvidenceKind.TARGET_RESPONSE,
            EvidenceAssertion.REJECTED_DEFINITIVE,
            earliest=106,
            latest=106,
            value="a2",
        ),
        at=107,
    )
    recorded, _ = step(sent, RecordEvaluation(), EventType.EVALUATION_RECORDED, rejected)
    assert [attempt.assessment.outcome for attempt in recorded.attempts] == [
        AttemptOutcome.UNKNOWN,
        AttemptOutcome.CONFIRMED_NOT_APPLIED,
    ]
    axes = axes_of(recorded, rejected)
    assert axes.latest_operation_settled
    assert axes.history is WriteHistoryOutcome.UNKNOWN
    assert axes.idempotency_window is IdempotencyWindow.OPEN
    assert axes.budget_remaining
    assert derive_resolution(axes).resolution is ActionResolution.IN_DOUBT
    assert not write_permitted(axes)
    resend = replace(ATTEMPT, attempt_id="a3", attempt_number=3, intent_at=rejected.runtime_time)
    no_step(
        recorded, RecordDispatchIntent(TOKEN, resend), RefusalCode.WRITE_NOT_PERMITTED, rejected
    )


def test_st17_same_key_intent_is_refused_after_guard_7_aborts_latest_resend() -> None:
    """G-W still stops a resend when the latest attempt was aborted after guard 7 refused it."""
    planned, context = _plan_resend()
    sent, _ = step(planned, RecordSendStarted(TOKEN, "a2"), EventType.SEND_STARTED, context)
    context = replace(context, runtime_time=106)
    third = replace(ATTEMPT, attempt_id="a3", attempt_number=3, intent_at=106)
    planned, event = step(
        sent, RecordDispatchIntent(TOKEN, third), EventType.DISPATCH_INTENT_RECORDED, context
    )
    assert event.detail == EventDetail(
        3, DecisionKind.RETRY_SAME_OPERATION_KEY, ReasonCode.UNKNOWN_IDEMPOTENCY_WINDOW_OPEN
    )
    rejected = snapshot(
        record(
            "resend-rejected-after-third-intent",
            EvidenceKind.TARGET_RESPONSE,
            EvidenceAssertion.REJECTED_DEFINITIVE,
            earliest=107,
            latest=107,
            value="a2",
        ),
        at=107,
    )
    recorded, _ = step(planned, RecordEvaluation(), EventType.EVALUATION_RECORDED, rejected)
    assert recorded.attempts[0].assessment.outcome is AttemptOutcome.UNKNOWN
    assert recorded.attempts[1].assessment == NO_APPLY
    no_step(recorded, RecordSendStarted(TOKEN, "a3"), RefusalCode.WRITE_NOT_PERMITTED, rejected)
    aborted, _ = step(recorded, RecordSendAborted(TOKEN, "a3"), EventType.SEND_ABORTED, rejected)
    assert aborted.attempts[-1].send is SendState.ABORTED
    fourth = replace(third, attempt_id="a4", attempt_number=4, intent_at=rejected.runtime_time)
    no_step(aborted, RecordDispatchIntent(TOKEN, fourth), RefusalCode.WRITE_NOT_PERMITTED, rejected)


def test_st17_can_resend_new_operation_after_earlier_operation_is_rejected() -> None:
    """A definitive rejection only stops resends of the operation it settled."""
    context = snapshot(REJECTED, at=170)
    rejected, _ = step(sending(), RecordEvaluation(), EventType.EVALUATION_RECORDED, context)
    assert rejected.attempts[0].assessment == NO_APPLY
    assert axes_of(rejected, context).history is WriteHistoryOutcome.ALL_CONFIRMED_NOT_APPLIED
    second = replace(
        ATTEMPT,
        attempt_id="a2",
        attempt_number=2,
        operation_key="new-operation",
        intent_at=170,
        expires_at=220,
    )
    planned, event = step(
        rejected, RecordDispatchIntent(TOKEN, second), EventType.DISPATCH_INTENT_RECORDED, context
    )
    assert event.detail == EventDetail(
        2, DecisionKind.NEW_ATTEMPT, ReasonCode.ALL_CONFIRMED_NOT_APPLIED_RETRY_PERMITTED
    )
    sent, _ = step(planned, RecordSendStarted(TOKEN, "a2"), EventType.SEND_STARTED, context)
    assert sent.attempts[1].assessment.outcome is AttemptOutcome.UNKNOWN
    context = replace(context, runtime_time=171)
    axes = axes_of(sent, context)
    assert axes.retry_safety is RetrySafety.IDEMPOTENT_WITH_KEY
    assert axes.idempotency_window is IdempotencyWindow.OPEN
    third = replace(second, attempt_id="a3", attempt_number=3, intent_at=context.runtime_time)
    planned, event = step(
        sent, RecordDispatchIntent(TOKEN, third), EventType.DISPATCH_INTENT_RECORDED, context
    )
    assert event.detail == EventDetail(
        3, DecisionKind.RETRY_SAME_OPERATION_KEY, ReasonCode.UNKNOWN_IDEMPOTENCY_WINDOW_OPEN
    )
    step(planned, RecordSendStarted(TOKEN, "a3"), EventType.SEND_STARTED, context)


def test_new_attempt_after_definitive_rejection() -> None:
    state = sending()
    observed = snapshot(REJECTED, at=170)
    rejected, _ = step(state, RecordEvaluation(), EventType.EVALUATION_RECORDED, observed)
    assert rejected.attempts[0].assessment == NO_APPLY
    assert rejected.attempts[0].not_applied_delivery is Delivery.REJECTED
    assert recorded_conclusions(rejected).not_applied[0].delivery is Delivery.REJECTED
    second = replace(ATTEMPT, attempt_id="a2", attempt_number=2, intent_at=170, expires_at=220)
    no_step(
        rejected, RecordDispatchIntent(TOKEN, second), RefusalCode.OPERATION_KEY_REUSED, observed
    )
    planned, event = step(
        rejected,
        RecordDispatchIntent(TOKEN, replace(second, operation_key="new-operation")),
        EventType.DISPATCH_INTENT_RECORDED,
        observed,
    )
    assert event.detail == EventDetail(
        2, DecisionKind.NEW_ATTEMPT, ReasonCode.ALL_CONFIRMED_NOT_APPLIED_RETRY_PERMITTED
    )
    assert planned.attempts[1].record.operation_key == "new-operation"


def test_x1_requires_operator_closure() -> None:
    observed = snapshot(APPLIED, REJECTED)
    disputed, event = step(sending(), RecordEvaluation(), EventType.EVALUATION_RECORDED, observed)
    assert disputed.attempts[0].conflict_recorded
    assert disputed.attempts[0].assessment == CONFLICT
    assert event.resolution is ActionResolution.DISPUTED
    no_step(disputed, Seal(TOKEN), RefusalCode.RESOLUTION_NOT_TERMINAL, observed)
    closed, event = step(disputed, ATTEST, EventType.ATTESTATION_ACCEPTED, observed)
    assert closed.sealed is ActionResolution.CLOSED_BY_OPERATOR
    assert closed.attempts == disputed.attempts
    assert closed.verification is disputed.verification
    assert event.detail == EventDetail(
        release_kind=ReleaseKind.RISK, attestation=OperatorAttestation.RISK_ACCEPTED
    )


def verified_action() -> tuple[ActionState, TransitionContext]:
    """Build a sealed machine-verified action for late evidence tests."""
    observed = snapshot(APPLIED, read("verified-holds", 175, 175))
    state, _ = step(sending(), RecordEvaluation(), EventType.EVALUATION_RECORDED, observed)
    state, _ = step(state, Seal(TOKEN), EventType.ACTION_SEALED, observed)
    return state, observed


@pytest.mark.parametrize("rule", [1, 2, 3, 4, None])
def test_section_9_post_close_dispute(rule: int | None) -> None:
    before, previous = verified_action()
    if rule == 1:
        late = snapshot(*previous.evidence, REJECTED)
    elif rule == 2:
        late = snapshot(*previous.evidence, read("overlap-disagrees", 175, 175, 2))
    elif rule == 3:
        late = snapshot(*previous.evidence, read("later-disagrees", 185, 185, 2), at=186)
    elif rule == 4:
        initial = snapshot(APPLIED)
        open_state, _ = step(sending(), RecordEvaluation(), EventType.EVALUATION_RECORDED, initial)
        before, _ = step(
            open_state,
            replace(ATTEST, attestation=OperatorAttestation.ATTESTED_GOAL_HOLDS),
            EventType.ATTESTATION_ACCEPTED,
            initial,
        )
        late = snapshot(APPLIED, read("late-not-holds", 175, 175, 2))
    else:
        late = replace(previous, runtime_time=300)
    after, event = step(before, RecordEvaluation(), EventType.LATE_EVALUATION_RECORDED, late)
    assert event.detail == EventDetail(post_close_dispute=rule is not None)
    assert after.post_close_dispute is (rule is not None)
    assert after.sealed is before.sealed is event.resolution
    assert after.lifecycle is Lifecycle.CLOSED
    assert after.reservation is ReservationState.RELEASED
    expected_verification = {
        1: GoalVerification.VERIFIED,
        2: GoalVerification.DISPUTED,
        3: GoalVerification.NOT_SATISFIED,
        4: GoalVerification.NOT_SATISFIED,
        None: GoalVerification.INCONCLUSIVE,
    }
    assert after.verification is expected_verification[rule]
    if rule == 1:
        assert after.attempts[0].conflict_recorded
        assert not after.verification_disputed
    stale = replace(late, runtime_time=400)
    no_step_or_late = apply(after, RecordEvaluation(), stale)
    assert no_step_or_late.state.post_close_dispute is (rule is not None)
    assert no_step_or_late.state.sealed is before.sealed


def test_section_9_operator_attestation_goal_not_met() -> None:
    before, _ = step(
        running(),
        replace(ATTEST, attestation=OperatorAttestation.ATTESTED_GOAL_NOT_MET),
        EventType.ATTESTATION_ACCEPTED,
    )
    after, event = step(
        before,
        RecordEvaluation(),
        EventType.LATE_EVALUATION_RECORDED,
        snapshot(read("before-any-write", 110, 110)),
    )
    assert after.verification is GoalVerification.ALREADY_SATISFIED
    assert event.detail == EventDetail(post_close_dispute=True)


def test_event_shape_validation_and_redaction() -> None:
    state, event = step(
        sending(), RiskRelease(OPERATOR, REASON), EventType.RESERVATION_RISK_RELEASED
    )
    closed, attested = step(state, ATTEST, EventType.ATTESTATION_ACCEPTED)
    assert attested.detail == EventDetail(
        attestation=OperatorAttestation.RISK_ACCEPTED, release_kind=ReleaseKind.NONE
    )
    read_with_payload = read("private-evidence-id", 170, 170)
    _, late = step(
        closed,
        RecordEvaluation(),
        EventType.LATE_EVALUATION_RECORDED,
        snapshot(APPLIED, read_with_payload),
    )
    for item in (event, attested, late):
        values = repr(asdict(item))
        for secret in (
            TOKEN,
            OPERATOR.id,
            OPERATOR.subject,
            REASON,
            "dev-1",
            read_with_payload.evidence_id,
            read_with_payload.content_ref,
            APPLIED.evidence_id,
        ):
            assert secret not in values
    with pytest.raises(StateMachineError, match=r"^§10.2:"):
        replace(event, detail=EventDetail())
    with pytest.raises(StateMachineError, match=r"^§10.2:"):
        replace(attested, detail=None)
    with pytest.raises(StateMachineError, match=r"^§10.2:"):
        replace(attested, detail=EventDetail(release_kind=ReleaseKind.NONE))
    with pytest.raises(StateMachineError, match=r"^§10.2:"):
        replace(attested, event_id="invalid identifier")
    with pytest.raises(StateMachineError, match=r"^§8:"):
        TransitionResult(closed, attested, EventType.ACTION_SEALED)
    with pytest.raises(StateMachineError, match=r"^§8:"):
        TransitionResult(closed, attested, NoChangeCode.LOOKUP_ONLY)
    with pytest.raises(StateMachineError, match=r"^§8:"):
        TransitionResult(closed, None, EventType.ATTESTATION_ACCEPTED)

    escaped = admit('t"en', "a\\ct", CONTEXT.definition, PROFILE, PAYLOAD, 93)
    assert escaped.event.event_id == r'["t\"en","a\\ct",1]'
    assert set(field.name for field in fields(EventDetail)) == set().union(*DETAIL_FIELDS.values())


def test_dispute_recorded_between_intent_and_send_blocks_a_new_operation() -> None:
    # ST-12 and §6 still apply when contrary evidence lands between the two commits.
    initial = snapshot(REJECTED, at=170)
    state, _ = step(sending(), RecordEvaluation(), EventType.EVALUATION_RECORDED, initial)
    next_attempt = replace(
        ATTEMPT,
        attempt_id="a2",
        attempt_number=2,
        operation_key="next",
        intent_at=170,
        expires_at=220,
    )
    planned, _ = step(
        state,
        RecordDispatchIntent(TOKEN, next_attempt),
        EventType.DISPATCH_INTENT_RECORDED,
        initial,
    )
    contradictory = snapshot(REJECTED, APPLIED, at=171)
    send = RecordSendStarted(TOKEN, "a2")
    no_step(planned, send, RefusalCode.EVALUATION_NOT_CURRENT, contradictory)
    disputed, event = step(
        planned,
        RecordEvaluation(),
        EventType.EVALUATION_RECORDED,
        contradictory,
    )
    assert event.resolution is ActionResolution.DISPUTED
    assert disputed.attempts[0].conflict_recorded
    assert disputed.attempts[1].send is SendState.INTENT
    assert recorded_conclusions(disputed).conflicting_attempt_ids == frozenset({"a1"})
    no_step(
        disputed,
        send,
        RefusalCode.WRITE_NOT_PERMITTED,
        contradictory,
    )
    no_step(
        disputed,
        send,
        RefusalCode.WRITE_NOT_PERMITTED,
        replace(contradictory, runtime_time=200),
    )
    aborted, _ = step(
        disputed,
        RecordSendAborted(TOKEN, "a2"),
        EventType.SEND_ABORTED,
        contradictory,
    )
    assert aborted.attempts[1].send is SendState.ABORTED
    closed, _ = step(aborted, ATTEST, EventType.ATTESTATION_ACCEPTED, contradictory)
    assert closed.sealed is ActionResolution.CLOSED_BY_OPERATOR


@pytest.mark.parametrize("verification", [GoalVerification.DISPUTED, GoalVerification.VERIFIED])
def test_goal_conclusion_recorded_after_intent_blocks_send(verification: GoalVerification) -> None:
    holds = read("post-intent-holds", 110, 110)
    evidence = (
        (holds, read("overlapping-not-holds", 110, 110, 2))
        if verification is GoalVerification.DISPUTED
        else (holds,)
    )
    context = snapshot(*evidence, at=110)
    before = intent()
    no_step(before, BEGIN_SEND, RefusalCode.EVALUATION_NOT_CURRENT, context)
    recorded, _ = step(before, RecordEvaluation(), EventType.EVALUATION_RECORDED, context)
    assert recorded.verification is verification
    assert recorded.verification_disputed is (verification is GoalVerification.DISPUTED)
    assert all(
        not attempt.conflict_recorded and not attempt.applied_recorded
        for attempt in recorded.attempts
    )
    no_step(recorded, BEGIN_SEND, RefusalCode.WRITE_NOT_PERMITTED, context)


def test_confirmed_application_after_resend_intent_blocks_send() -> None:
    resend = replace(ATTEMPT, attempt_id="a2", attempt_number=2, intent_at=102)
    planned, _ = step(
        sending(),
        RecordDispatchIntent(TOKEN, resend),
        EventType.DISPATCH_INTENT_RECORDED,
        snapshot(at=102),
    )
    applied = snapshot(
        record(
            "applied-early",
            EvidenceKind.OPERATION_STATUS,
            EvidenceAssertion.APPLIED,
            earliest=104,
            latest=104,
        ),
        at=104,
    )
    send = RecordSendStarted(TOKEN, resend.attempt_id)
    no_step(planned, send, RefusalCode.EVALUATION_NOT_CURRENT, applied)
    state, _ = step(planned, RecordEvaluation(), EventType.EVALUATION_RECORDED, applied)
    assert state.attempts[0].assessment.outcome is AttemptOutcome.CONFIRMED_APPLIED
    assert state.verification is GoalVerification.NOT_CHECKED
    no_step(state, send, RefusalCode.WRITE_NOT_PERMITTED, applied)


def test_c9_later_duplicate_with_earlier_receipt_preserves_closure() -> None:
    first = record(
        "first-push",
        EvidenceKind.OPERATION_STATUS,
        EvidenceAssertion.APPLIED,
        channel=ChannelKind.TARGET_PUSH,
        event_id="e1",
    )
    duplicate = record(
        "duplicate-push",
        EvidenceKind.OPERATION_STATUS,
        EvidenceAssertion.PENDING,
        earliest=105,
        latest=105,
        channel=ChannelKind.TARGET_PUSH,
        event_id="e1",
    )
    applied, _ = step(sending(), RecordEvaluation(), EventType.EVALUATION_RECORDED, snapshot(first))
    replayed = snapshot(first, duplicate)
    no_step(applied, RecordEvaluation(), NoChangeCode.EVALUATION_UNCHANGED, replayed)
    step(applied, ATTEST, EventType.ATTESTATION_ACCEPTED, replayed)

    verified, _ = step(
        applied,
        RecordEvaluation(),
        EventType.EVALUATION_RECORDED,
        snapshot(first, read("goal-holds", 175, 175)),
    )
    complete = snapshot(first, read("goal-holds", 175, 175), duplicate)
    no_step(verified, RecordEvaluation(), NoChangeCode.EVALUATION_UNCHANGED, complete)
    sealed, _ = step(verified, Seal(TOKEN), EventType.ACTION_SEALED, complete)
    assert sealed.sealed is ActionResolution.VERIFIED
