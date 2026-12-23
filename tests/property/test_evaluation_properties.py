"""Exercise append-only evidence histories against the Week 3 safety invariants."""

from collections import Counter
from dataclasses import replace

import pytest
from hypothesis import Phase, example, given, settings
from hypothesis import strategies as st
from hypothesis.strategies import DataObject, DrawFn

from actraforge.domain import (
    MISSING,
    ActionAxes,
    ActionDefinition,
    ActionKind,
    AdvisoryReason,
    AttemptRecord,
    Cancellation,
    ChannelKind,
    ConstantSource,
    Correlation,
    CorrelationKind,
    EffectGoal,
    EvidenceRecord,
    EvidenceSource,
    GoalPair,
    IdCase,
    IdempotencyWindow,
    Missing,
    ObservationWindow,
    OperatorAttestation,
    PayloadSource,
    PreDispatchRejection,
    ProfileRef,
    ReadSemantics,
    ResourceKey,
    ResourceKind,
    ResourceTemplate,
    RetrySafety,
    SourceDeclaration,
    StateGoal,
    StateValue,
    TargetProfile,
    TenantBinding,
    WriteHistoryOutcome,
    canonical_object,
)
from actraforge.domain import AssessmentBasis as Basis
from actraforge.domain import AttemptOutcome as Outcome
from actraforge.domain import DeliveryStatus as Delivery
from actraforge.domain import EvidenceAssertion as Assertion
from actraforge.domain import EvidenceKind as Kind
from actraforge.domain import GoalVerification as Verification
from actraforge.domain import TargetCapability as Capability
from actraforge.domain import TrustLevel as Trust
from actraforge.domain.action import (
    goal_verifiable,
)
from actraforge.domain.evaluation import (
    EvaluationInput,
    RecordedConclusions,
    RecordedNotApplied,
    evaluate,
)

TENANT = "tenant"
ACTION = "action"
HASH = "v1:sha256:" + "0" * 64
RESOURCE = ResourceTemplate("device", "/id")
REF = ProfileRef("test.device", 1)
EFFECT = EffectGoal("device.reboot")
GOAL_LINK = Correlation(CorrelationKind.RESOURCE_KEY, ResourceKey(TENANT, "device", "dev-1"))
TARGET = SourceDeclaration(
    "target",
    "https://device.invalid",
    "key",
    True,
    TenantBinding.ENDPOINT,
    frozenset(Kind),
    ReadSemantics.SNAPSHOT,
    True,
)
PROFILE = TargetProfile(
    REF.profile_id,
    REF.version,
    "adapter",
    1,
    frozenset(
        {
            Capability.OPERATION_KEY_DEDUP,
            Capability.OPERATION_STATUS_QUERY,
            Capability.DEFINITIVE_REJECTION,
            Capability.TARGET_CANCELLATION,
            Capability.COMMAND_EXPIRY,
            Capability.STATE_READ,
            Capability.EFFECT_EVENTS,
        }
    ),
    (ResourceKind("device", IdCase.SENSITIVE),),
    (TARGET, replace(TARGET, source_id="peer", state_versioned=False)),
    max_clock_skew_ms=3,
    max_transit_ms=2,
    dedup_window_ms=200,
    operation_key_echo=True,
    status_applied_means_effect=True,
)
STATE_DEFINITION = ActionDefinition(
    "test.configure",
    1,
    "Configure a device.",
    ActionKind.STATE,
    RetrySafety.IDEMPOTENT_WITH_KEY,
    REF,
    HASH,
    (RESOURCE,),
    StateGoal(RESOURCE, (GoalPair("", ConstantSource(1)),)),
    frozenset({"applied"}),
    frozenset({"invalid"}),
    attempt_budget=3,
    settle_ms=3,
    max_evidence_age_ms=60,
    max_dispatch_latency_ms=5,
    write_bumps_state_version=True,
    command_expiry_ms=25,
)
EFFECT_DEFINITION = replace(
    STATE_DEFINITION,
    action_kind=ActionKind.EFFECT,
    goal=EFFECT,
    retry_safety=RetrySafety.NEVER_RETRY,
    attempt_budget=1,
    write_bumps_state_version=False,
)
SIGNALS: dict[Kind, tuple[Assertion | None, ...]] = {
    Kind.TARGET_RESPONSE: (
        Assertion.ACCEPTED,
        Assertion.QUEUED,
        Assertion.APPLIED,
        Assertion.REJECTED_DEFINITIVE,
        Assertion.REJECTED_OTHER,
        Assertion.NO_USABLE_RESPONSE,
    ),
    Kind.DELIVERY_SIGNAL: (Assertion.QUEUED, Assertion.DELIVERED, Assertion.EXPIRED),
    Kind.OPERATION_STATUS: (
        Assertion.APPLIED,
        Assertion.PENDING,
        Assertion.CANCELLED_FINAL,
        Assertion.NEVER_EXECUTED,
        Assertion.EXPIRED,
        Assertion.NOT_FOUND,
    ),
    Kind.EFFECT_EVENT: (Assertion.EFFECT_OCCURRED,),
    Kind.STATE_READ: (None,),
}


@st.composite
def evidence_records(
    draw: DrawFn,
    attempts: tuple[AttemptRecord, ...],
    evidence_id: str,
    min_receipt: int,
    max_receipt: int,
    *,
    channel: ChannelKind | None = None,
    tenant: str | None = None,
    trust: Trust | None = None,
) -> EvidenceRecord:
    kinds = tuple(
        kind
        for kind in Kind
        if channel is not ChannelKind.TARGET_PUSH or kind is not Kind.TARGET_RESPONSE
    )
    kind = draw(st.sampled_from(kinds))
    assertion = draw(st.sampled_from(SIGNALS[kind]))
    if channel is None:
        channel = (
            ChannelKind.TARGET_EXCHANGE
            if kind is Kind.TARGET_RESPONSE
            else draw(st.sampled_from((ChannelKind.TARGET_QUERY, ChannelKind.TARGET_PUSH)))
        )
    links = tuple(
        link
        for link in CorrelationKind
        if link is not CorrelationKind.REQUEST_BOUND or channel is ChannelKind.TARGET_EXCHANGE
    )
    link = draw(st.sampled_from(links))
    if tenant is None:
        tenant = draw(st.sampled_from((TENANT, TENANT, "foreign")))
    if trust is None:
        trust = draw(st.sampled_from((Trust.TRUSTED, Trust.TRUSTED, Trust.ADVISORY)))
    attempt = draw(st.sampled_from(attempts)) if attempts else None
    value: str | ResourceKey | None
    match link:
        case CorrelationKind.REQUEST_BOUND:
            attempt_id = attempt.attempt_id if attempt is not None else "unlinked"
            value = draw(st.sampled_from((attempt_id, attempt_id, "unlinked")))
        case CorrelationKind.OPERATION_KEY:
            operation_key = attempt.operation_key if attempt is not None else "unlinked"
            value = draw(st.sampled_from((operation_key, operation_key, "unlinked")))
        case CorrelationKind.RESOURCE_KEY:
            device = draw(st.sampled_from(("dev-1", "dev-1", "other")))
            value = ResourceKey(tenant, "device", device)
        case CorrelationKind.NONE:
            value = None
    receipt = draw(st.integers(min_receipt, max_receipt))
    latest = draw(st.integers(0, receipt))
    earliest = draw(st.one_of(st.none(), st.integers(max(0, latest - 8), latest)))
    event_id = None
    if channel is ChannelKind.TARGET_PUSH:
        event_id = draw(st.sampled_from((None, None, "event-1", "event-2")))
    is_read = kind is Kind.STATE_READ
    state: StateValue | Missing = (
        draw(st.one_of(st.integers(1, 2), st.just("unknown"))) if is_read else MISSING
    )
    version = draw(st.sampled_from((None, 0, 1, 2))) if is_read else None
    effect = (
        draw(st.sampled_from((EFFECT.effect_type, "device.other")))
        if kind is Kind.EFFECT_EVENT
        else None
    )
    return EvidenceRecord(
        evidence_id,
        event_id,
        tenant,
        None,
        EvidenceSource(draw(st.sampled_from(("target", "target", "peer"))), channel, True),
        trust,
        frozenset() if trust is Trust.TRUSTED else frozenset({AdvisoryReason.NOT_AUTHORITATIVE}),
        kind,
        Correlation(link, value),
        assertion,
        state,
        version,
        effect,
        ObservationWindow(earliest, latest),
        receipt,
        HASH,
        f"content/{evidence_id}",
    )


@st.composite
def snapshots(
    draw: DrawFn, definition: ActionDefinition | None = None, *, require_attempt: bool = False
) -> EvaluationInput:
    if definition is None:
        definition = draw(st.sampled_from((STATE_DEFINITION, EFFECT_DEFINITION)))
    profile = PROFILE
    if definition.action_kind is ActionKind.EFFECT and draw(st.integers(0, 7)) == 0:
        profile = replace(
            PROFILE,
            capabilities=PROFILE.capabilities - {Capability.EFFECT_EVENTS},
            status_applied_means_effect=False,
            sources=tuple(
                replace(source, authoritative_for=source.authoritative_for - {Kind.EFFECT_EVENT})
                for source in PROFILE.sources
            ),
        )
    count = draw(st.sampled_from((1, 1, 1, 2, 3) if require_attempt else (0, 1, 1, 1, 2, 3)))
    first_intents: dict[str, int] = {}
    attempts = []
    intent = draw(st.integers(20, 45))
    for index in range(count):
        key = draw(st.sampled_from(("op-1", "op-2")))
        deadline = first_intents.setdefault(key, intent) + 25
        attempts.append(AttemptRecord(f"a{index}", ACTION, index + 1, key, intent, deadline, HASH))
        intent += draw(st.integers(1, 15))
    dispositions = {attempt.attempt_id: draw(st.integers(0, 7)) for attempt in attempts}
    aborted = frozenset(key for key, value in dispositions.items() if value == 0)
    unsent = frozenset(key for key, value in dispositions.items() if value == 1)
    sent = tuple(attempt for attempt in attempts if dispositions[attempt.attempt_id] >= 2)
    recorded = tuple(
        RecordedNotApplied(
            attempt.attempt_id,
            draw(st.sampled_from((Delivery.REJECTED, Delivery.CANCELLED, Delivery.EXPIRED))),
        )
        for attempt in sent
        if draw(st.integers(0, 7)) == 0
    )
    conflicts = frozenset(attempt.attempt_id for attempt in sent if draw(st.integers(0, 11)) == 0)
    runtime_time = draw(st.integers(115, 135))
    if attempts:
        records = draw(snapshot_records(tuple(attempts), runtime_time, definition))
    else:
        records = (draw(fresh_read("pre-dispatch", runtime_time)),)
    return EvaluationInput(
        TENANT,
        ACTION,
        definition,
        profile,
        canonical_object((("id", "dev-1"),)),
        tuple(attempts),
        aborted,
        unsent,
        records,
        RecordedConclusions(recorded, conflicts, draw(st.integers(0, 11)) == 0),
        runtime_time,
    )


def _query_record(
    evidence_id: str,
    kind: Kind,
    assertion: Assertion | None,
    correlation: Correlation,
    start: int,
    end: int,
    *,
    state: StateValue | Missing = MISSING,
    version: int | None = None,
    effect_type: str | None = None,
) -> EvidenceRecord:
    return EvidenceRecord(
        evidence_id,
        None,
        TENANT,
        ACTION,
        EvidenceSource(TARGET.source_id, ChannelKind.TARGET_QUERY, True),
        Trust.TRUSTED,
        frozenset(),
        kind,
        correlation,
        assertion,
        state,
        version,
        effect_type,
        ObservationWindow(start, end),
        end,
        HASH,
        f"content/{evidence_id}",
    )


@st.composite
def fresh_read(draw: DrawFn, evidence_id: str, runtime_time: int) -> EvidenceRecord:
    at = draw(st.integers(runtime_time - 20, runtime_time - 3))
    state = draw(st.one_of(st.integers(1, 2), st.just("unknown")))
    return _query_record(evidence_id, Kind.STATE_READ, None, GOAL_LINK, at, at, state=state)


@st.composite
def snapshot_records(
    draw: DrawFn,
    attempts: tuple[AttemptRecord, ...],
    runtime_time: int,
    definition: ActionDefinition,
) -> tuple[EvidenceRecord, ...]:
    mode = draw(
        st.sampled_from(
            (
                "mixed",
                "mixed",
                "mixed",
                "response",
                "effect",
                "status",
                "apply-and-cancel",
                "reads-hold",
                "reads-not-hold",
                "reads-undetermined",
                "overlap",
                "version-pair",
            )
        )
    )
    chosen = draw(st.sampled_from(attempts))
    op = Correlation(CorrelationKind.OPERATION_KEY, chosen.operation_key)
    first = min(a.intent_at for a in attempts if a.operation_key == chosen.operation_key)
    last_for_operation = max(
        a.intent_at for a in attempts if a.operation_key == chosen.operation_key
    )
    arrival_bound = (
        last_for_operation + definition.max_dispatch_latency_ms + PROFILE.max_clock_skew_ms
    )
    last = max(a.intent_at for a in attempts)
    latest = runtime_time - 3
    assert chosen.expires_at is not None
    after_deadline = max(last, chosen.expires_at + PROFILE.max_clock_skew_ms) + 1
    if mode == "response":
        assertion = draw(st.sampled_from(SIGNALS[Kind.TARGET_RESPONSE][:-1]))
        assert assertion is not None
        return (
            _response(
                "response", chosen.attempt_id, assertion, draw(st.integers(last + 1, latest))
            ),
        )
    if mode == "effect":
        at = draw(st.integers(last + 1, latest))
        effect_type = draw(st.sampled_from((EFFECT.effect_type, "device.other")))
        return (
            _query_record(
                "effect",
                Kind.EFFECT_EVENT,
                Assertion.EFFECT_OCCURRED,
                op,
                at,
                at,
                effect_type=effect_type,
            ),
        )
    if mode == "status":
        assertion = draw(
            st.sampled_from(
                (Assertion.CANCELLED_FINAL, Assertion.NEVER_EXECUTED, Assertion.APPLIED)
            )
        )
        at = draw(st.integers(max(after_deadline, arrival_bound + 1), latest))
        return (_query_record("status", Kind.OPERATION_STATUS, assertion, op, at, at),)
    if mode == "apply-and-cancel":
        at = draw(st.integers(max(last + 1, arrival_bound), latest - 1))
        return (
            _query_record("applied", Kind.OPERATION_STATUS, Assertion.APPLIED, op, at, at),
            _query_record(
                "cancelled", Kind.OPERATION_STATUS, Assertion.CANCELLED_FINAL, op, at + 1, at + 1
            ),
        )
    if mode == "version-pair":
        version = draw(st.integers(0, 12))
        before = draw(st.integers(0, first - 1))
        after = draw(st.integers(after_deadline, latest))
        return (
            _query_record(
                "baseline",
                Kind.STATE_READ,
                None,
                GOAL_LINK,
                before,
                before,
                state=2,
                version=version,
            ),
            _query_record(
                "after", Kind.STATE_READ, None, GOAL_LINK, after, after, state=2, version=version
            ),
        )
    read_states: dict[str, StateValue] = {
        "reads-hold": 1,
        "reads-not-hold": 2,
        "reads-undetermined": "unknown",
        "overlap": 1,
    }
    if mode in read_states:
        start = draw(st.integers(max(last + definition.settle_ms, runtime_time - 20), latest - 2))
        state = read_states[mode]
        return (
            _query_record(
                "read-a", Kind.STATE_READ, None, GOAL_LINK, start, start + 1, state=state
            ),
            _query_record(
                "read-b",
                Kind.STATE_READ,
                None,
                GOAL_LINK,
                start + draw(st.integers(0, 1)),
                start + 2,
                state=2 if mode == "overlap" else state,
            ),
        )
    return tuple(
        draw(evidence_records(attempts, f"e{index}", 0, latest))
        for index in range(draw(st.integers(0, 8)))
    )


def _append_time(inp: EvaluationInput) -> int:
    return max((record.received_at for record in inp.evidence), default=0) + 1


@pytest.mark.parametrize(
    "definition", [STATE_DEFINITION, EFFECT_DEFINITION], ids=["state", "effect"]
)
@given(data=st.data())
def test_aa0_unsent_attempts_ignore_all_evidence(
    definition: ActionDefinition, data: DataObject
) -> None:
    inp = data.draw(snapshots(definition))
    added = data.draw(evidence_records(inp.attempts, "added", _append_time(inp), inp.runtime_time))
    for candidate in (inp, replace(inp, evidence=(*inp.evidence, added))):
        result = evaluate(candidate)
        for attempt in result.attempts:
            if attempt.attempt_id in inp.unsent_attempt_ids:
                assert attempt.row == "AA-0"
                assert attempt.assessment.delivery is Delivery.NO_RESPONSE
                assert attempt.assessment.outcome is Outcome.UNKNOWN
                assert attempt.assessment.basis is Basis.NO_CONCLUSIVE_EVIDENCE
                assert attempt.evidence_ids == ()


@given(inp=snapshots(), data=st.data())
def test_permutation_invariance(inp: EvaluationInput, data: DataObject) -> None:
    # C-9 is the only ordering rule. Give pushes unique source event IDs.
    inp = replace(
        inp,
        evidence=tuple(
            replace(record, source_event_id=record.evidence_id)
            if record.source_event_id is not None
            else record
            for record in inp.evidence
        ),
    )
    permuted = replace(
        inp,
        attempts=tuple(data.draw(st.permutations(inp.attempts))),
        evidence=tuple(data.draw(st.permutations(inp.evidence))),
        recorded=replace(
            inp.recorded, not_applied=tuple(data.draw(st.permutations(inp.recorded.not_applied)))
        ),
    )
    assert evaluate(permuted) == evaluate(inp)


@given(inp=snapshots(), data=st.data())
def test_inv12_adding_advisory_evidence_cannot_change_evaluation(
    inp: EvaluationInput, data: DataObject
) -> None:
    added = data.draw(
        evidence_records(
            inp.attempts,
            "advisory",
            _append_time(inp),
            inp.runtime_time,
            tenant=TENANT,
            trust=Trust.ADVISORY,
        )
    )
    assert evaluate(replace(inp, evidence=(*inp.evidence, added))) == evaluate(inp)


@given(inp=snapshots(), data=st.data())
def test_c12_adding_foreign_evidence_cannot_change_evaluation(
    inp: EvaluationInput, data: DataObject
) -> None:
    added = data.draw(
        evidence_records(
            inp.attempts,
            "foreign",
            _append_time(inp),
            inp.runtime_time,
            tenant="foreign",
            trust=Trust.TRUSTED,
        )
    )
    assert evaluate(replace(inp, evidence=(*inp.evidence, added))) == evaluate(inp)


@pytest.mark.parametrize("earlier_receipt", [False, True])
@given(inp=snapshots(), data=st.data())
def test_c9_later_duplicate_cannot_change_evaluation(
    earlier_receipt: bool, inp: EvaluationInput, data: DataObject
) -> None:
    first = data.draw(
        evidence_records(
            inp.attempts,
            "first",
            _append_time(inp),
            inp.runtime_time - 1,
            channel=ChannelKind.TARGET_PUSH,
            tenant=TENANT,
            trust=Trust.TRUSTED,
        )
    )
    first = replace(first, source_event_id="replayed-event")
    later = data.draw(
        evidence_records(
            inp.attempts,
            "duplicate",
            0 if earlier_receipt else first.received_at + 1,
            first.received_at - 1 if earlier_receipt else inp.runtime_time,
            channel=ChannelKind.TARGET_PUSH,
            tenant=TENANT,
            trust=Trust.TRUSTED,
        )
    )
    later = replace(later, source=first.source, source_event_id=first.source_event_id)
    baseline = replace(inp, evidence=(*inp.evidence, first))
    assert evaluate(replace(baseline, evidence=(*baseline.evidence, later))) == evaluate(baseline)


@given(inp=snapshots(), data=st.data())
def test_sticky_conclusions_are_monotone(inp: EvaluationInput, data: DataObject) -> None:
    before = evaluate(inp)
    sticky = {record.attempt_id: record for record in inp.recorded.not_applied}
    for attempt in before.attempts:
        if attempt.assessment.outcome is Outcome.CONFIRMED_NOT_APPLIED:
            sticky[attempt.attempt_id] = RecordedNotApplied(
                attempt.attempt_id, attempt.assessment.delivery
            )
    disputed = before.verification is Verification.DISPUTED
    conflicts = frozenset(
        attempt.attempt_id
        for attempt in before.attempts
        if attempt.assessment.basis is Basis.CONFLICTING_EVIDENCE
    )
    recorded = RecordedConclusions(
        tuple(sticky.values()), conflicts, inp.recorded.verification_disputed or disputed
    )
    later_time = inp.runtime_time + data.draw(st.integers(5, 100))
    appended = tuple(
        data.draw(
            evidence_records(
                inp.attempts,
                f"new-{n}",
                inp.runtime_time + n,
                inp.runtime_time + n,
                tenant=TENANT,
                trust=Trust.TRUSTED,
            )
        )
        for n in range(1, data.draw(st.integers(1, 5)))
    )
    later_input = replace(
        inp,
        runtime_time=later_time,
        evidence=(*inp.evidence, *appended),
        recorded=recorded,
    )
    for candidate in (later_input, replace(later_input, evidence=appended)):
        result = evaluate(candidate)
        for attempt in result.attempts:
            if attempt.attempt_id in conflicts:
                assert attempt.row == "AA-2"
            if attempt.attempt_id in sticky:
                assert attempt.assessment.outcome is Outcome.CONFIRMED_NOT_APPLIED or (
                    attempt.assessment.outcome is Outcome.UNKNOWN
                    and attempt.assessment.basis is Basis.CONFLICTING_EVIDENCE
                )
        if disputed:
            assert result.verification is Verification.DISPUTED


def _response(
    evidence_id: str, attempt_id: str, assertion: Assertion, received_at: int
) -> EvidenceRecord:
    return EvidenceRecord(
        evidence_id,
        None,
        TENANT,
        ACTION,
        EvidenceSource(TARGET.source_id, ChannelKind.TARGET_EXCHANGE, True),
        Trust.TRUSTED,
        frozenset(),
        Kind.TARGET_RESPONSE,
        Correlation(CorrelationKind.REQUEST_BOUND, attempt_id),
        assertion,
        MISSING,
        None,
        None,
        ObservationWindow(received_at, received_at),
        received_at,
        HASH,
        f"content/{evidence_id}",
    )


@given(inp=snapshots(require_attempt=True), data=st.data())
def test_x1_conflicting_attempt_cannot_be_confirmed_by_later_evidence(
    inp: EvaluationInput, data: DataObject
) -> None:
    attempt_id = data.draw(st.sampled_from(tuple(attempt.attempt_id for attempt in inp.attempts)))
    applied = _response("appended-applied", attempt_id, Assertion.APPLIED, inp.runtime_time - 2)
    rejected = _response(
        "appended-rejected", attempt_id, Assertion.REJECTED_DEFINITIVE, inp.runtime_time - 1
    )
    baseline = replace(
        inp,
        aborted_attempt_ids=inp.aborted_attempt_ids - {attempt_id},
        unsent_attempt_ids=inp.unsent_attempt_ids - {attempt_id},
        evidence=(*inp.evidence, applied, rejected),
    )
    before = evaluate(baseline)
    assert any(
        item.attempt_id == attempt_id and item.assessment.basis is Basis.CONFLICTING_EVIDENCE
        for item in before.attempts
    )
    added = data.draw(
        evidence_records(
            inp.attempts,
            "added",
            inp.runtime_time,
            inp.runtime_time,
            tenant=TENANT,
            trust=Trust.TRUSTED,
        )
    )
    after = evaluate(replace(baseline, evidence=(*baseline.evidence, added)))
    for original, current in zip(before.attempts, after.attempts, strict=True):
        if original.assessment.basis is Basis.CONFLICTING_EVIDENCE:
            assert current.assessment.outcome is Outcome.UNKNOWN
            assert current.assessment.basis is Basis.CONFLICTING_EVIDENCE


def _eligible(inp: EvaluationInput) -> list[EvidenceRecord]:
    """Select the original trusted ingestions for the independent witness checks."""
    records = []
    first: dict[tuple[str, str], EvidenceRecord] = {}
    for record in inp.evidence:
        if record.tenant_id != TENANT or record.trust is not Trust.TRUSTED:
            continue
        if record.source_event_id is None:
            records.append(record)
            continue
        key = (record.source.source_id, record.source_event_id)
        first.setdefault(key, record)
    return records + list(first.values())


def _not_applied_has_witness(inp: EvaluationInput, attempt: AttemptRecord) -> bool:
    if any(item.attempt_id == attempt.attempt_id for item in inp.recorded.not_applied):
        return True
    linked_request = Correlation(CorrelationKind.REQUEST_BOUND, attempt.attempt_id)
    linked_operation = Correlation(CorrelationKind.OPERATION_KEY, attempt.operation_key)
    operation = [item for item in inp.attempts if item.operation_key == attempt.operation_key]
    first_intent = min(item.intent_at for item in operation)
    last_intent = max(item.intent_at for item in operation)
    skew = inp.profile.max_clock_skew_ms
    arrival_bound = last_intent + inp.definition.max_dispatch_latency_ms + skew
    records = _eligible(inp)
    if any(
        record.kind is Kind.TARGET_RESPONSE
        and record.assertion is Assertion.REJECTED_DEFINITIVE
        and record.correlation == linked_request
        for record in records
    ):
        return True
    assert attempt.expires_at is not None
    deadline = attempt.expires_at + skew
    for record in records:
        start = record.observed.earliest
        if record.kind is not Kind.OPERATION_STATUS or record.correlation != linked_operation:
            continue
        if start is None or start <= arrival_bound:
            continue
        if record.assertion is Assertion.CANCELLED_FINAL:
            return True
        if (
            record.assertion is Assertion.NEVER_EXECUTED
            and inp.runtime_time >= deadline
            and start > deadline
        ):
            return True
    if inp.definition.action_kind is ActionKind.EFFECT or inp.runtime_time < deadline:
        return False
    reads = [
        record
        for record in records
        if record.kind is Kind.STATE_READ
        and record.correlation
        == Correlation(CorrelationKind.RESOURCE_KEY, ResourceKey(TENANT, "device", "dev-1"))
        and record.source.source_id == "target"
        and record.state_version is not None
    ]
    return any(
        before.observed.latest < first_intent
        and after.observed.earliest is not None
        and after.observed.earliest > deadline
        and before.state_version == after.state_version
        for before in reads
        for after in reads
    )


@pytest.mark.parametrize(
    "definition", [STATE_DEFINITION, EFFECT_DEFINITION], ids=["state", "effect"]
)
@given(data=st.data())
def test_inv04_confirmed_non_application_has_a_valid_witness(
    definition: ActionDefinition, data: DataObject
) -> None:
    inp = data.draw(snapshots(definition))
    attempts = {attempt.attempt_id: attempt for attempt in inp.attempts}
    for assessment in evaluate(inp).attempts:
        if assessment.assessment.outcome is Outcome.CONFIRMED_NOT_APPLIED:
            assert _not_applied_has_witness(inp, attempts[assessment.attempt_id])


@given(inp=snapshots(), data=st.data())
def test_section_7_evaluation_is_total_for_valid_snapshots(
    inp: EvaluationInput, data: DataObject
) -> None:
    goal = inp.definition.goal
    if isinstance(goal, StateGoal):
        expected = data.draw(
            st.one_of(st.none(), st.booleans(), st.integers(-10_000, 10_000), st.just((1,)))
        )
        goal = replace(goal, pairs=(GoalPair("", PayloadSource("/expected")),))
        inp = replace(
            inp,
            definition=replace(inp.definition, goal=goal),
            payload=canonical_object((("id", "dev-1"), ("expected", expected))),
        )
    additional = tuple(
        data.draw(evidence_records(inp.attempts, f"extra-{index}", 0, inp.runtime_time))
        for index in range(data.draw(st.integers(0, 5)))
    )
    evaluate(replace(inp, evidence=(*inp.evidence, *additional)))


def _reference_point(inp: EvaluationInput, records: list[EvidenceRecord]) -> int | None:
    dispatched = [a for a in inp.attempts if a.attempt_id not in inp.aborted_attempt_ids]
    if not dispatched:
        return None
    sent_keys = {a.operation_key for a in dispatched if a.attempt_id not in inp.unsent_attempt_ids}
    applied = [
        record
        for record in records
        if record.assertion in (Assertion.APPLIED, Assertion.EFFECT_OCCURRED)
    ]
    times = [a.intent_at for a in inp.attempts]
    for key in sent_keys:
        # Under C-3, key-correlated applied records reach every attempt of the operation.
        # A request-bound applied record tied to an aborted attempt also reaches its sent siblings.
        links = {
            Correlation(CorrelationKind.REQUEST_BOUND, a.attempt_id)
            for a in inp.attempts
            if a.operation_key == key and a.attempt_id not in inp.unsent_attempt_ids
        }
        if inp.profile.operation_key_echo:
            links.add(Correlation(CorrelationKind.OPERATION_KEY, key))
        confirmations = [
            record.observed.latest for record in applied if record.correlation in links
        ]
        if confirmations:
            times.append(min(confirmations))
    return max(times) + inp.definition.settle_ms


def _repeated_confirmation_snapshot(
    confirmation_times: list[int], *, state: int = 1
) -> EvaluationInput:
    operation_key = "op-1"
    operation = Correlation(CorrelationKind.OPERATION_KEY, operation_key)
    attempts = (
        AttemptRecord("a0", ACTION, 1, operation_key, 40, 65, HASH),
        AttemptRecord("a1", ACTION, 2, operation_key, 50, 65, HASH),
    )
    # Keep ingestion order independent of observation time.
    confirmations = tuple(
        replace(
            _query_record(
                f"status-{index}", Kind.OPERATION_STATUS, Assertion.APPLIED, operation, at, at
            ),
            received_at=100,
        )
        for index, at in enumerate(confirmation_times)
    )
    read_at = min(confirmation_times) + STATE_DEFINITION.settle_ms
    read = replace(
        _query_record("read", Kind.STATE_READ, None, GOAL_LINK, read_at, read_at, state=state),
        received_at=110,
    )
    return EvaluationInput(
        TENANT,
        ACTION,
        STATE_DEFINITION,
        PROFILE,
        canonical_object((("id", "dev-1"),)),
        attempts,
        frozenset(),
        frozenset(),
        (*confirmations, read),
        RecordedConclusions((), frozenset(), False),
        110,
    )


@st.composite
def _repeated_confirmation_snapshots(draw: DrawFn) -> EvaluationInput:
    primary_times = draw(st.lists(st.integers(65, 85), min_size=2, max_size=4, unique=True))
    inp = _repeated_confirmation_snapshot(primary_times, state=draw(st.integers(1, 2)))
    primary_key = inp.attempts[0].operation_key
    other = AttemptRecord("other", ACTION, 3, "op-2", 51, 76, HASH)
    unsent = AttemptRecord("unsent", ACTION, 4, primary_key, 52, 65, HASH)
    sibling = draw(st.sampled_from((inp.attempts[0], other)))
    aborted = replace(sibling, attempt_id="aborted", attempt_number=5, intent_at=53)
    never_sent = AttemptRecord("never-sent", ACTION, 6, "op-3", 54, 79, HASH)

    other_times = draw(st.lists(st.integers(60, 90), min_size=2, max_size=3, unique=True))
    never_sent_times = draw(st.lists(st.integers(91, 99), min_size=2, max_size=3, unique=True))
    confirmations = (
        *(
            _query_record(
                f"{attempt.operation_key}-{index}",
                Kind.OPERATION_STATUS,
                Assertion.APPLIED,
                Correlation(CorrelationKind.OPERATION_KEY, attempt.operation_key),
                at,
                at,
            )
            for attempt, times in ((other, other_times), (never_sent, never_sent_times))
            for index, at in enumerate(times)
        ),
        _response(
            "unsent-response", unsent.attempt_id, Assertion.APPLIED, draw(st.integers(55, 59))
        ),
        _response(
            "aborted-response", aborted.attempt_id, Assertion.APPLIED, draw(st.integers(60, 90))
        ),
    )
    # The unsent response can precede the genuine confirmations. The never-sent operation's
    # statuses come later than any confirmation of a sent operation.
    aborted_ids = {aborted.attempt_id}
    unsent_ids = {unsent.attempt_id}
    (aborted_ids if draw(st.booleans()) else unsent_ids).add(never_sent.attempt_id)
    return replace(
        inp,
        attempts=(*inp.attempts, other, unsent, aborted, never_sent),
        aborted_attempt_ids=frozenset(aborted_ids),
        unsent_attempt_ids=frozenset(unsent_ids),
        evidence=(
            *inp.evidence[:-1],
            *(replace(record, received_at=100) for record in confirmations),
            inp.evidence[-1],
        ),
    )


@given(
    inp=st.one_of(
        snapshots(STATE_DEFINITION),
        _repeated_confirmation_snapshots(),
    )
)
@example(inp=_repeated_confirmation_snapshot([60, 80]))
@example(inp=_repeated_confirmation_snapshot([85, 60, 75], state=2))
@settings(max_examples=300)
def test_g3_g5_g6_have_latest_fresh_verification_witnesses(inp: EvaluationInput) -> None:
    """EVIDENCE_MODEL §6.2 uses the earliest confirmation of each operation."""
    result = evaluate(inp)
    records = _eligible(inp)
    reference = _reference_point(inp, records)
    assert result.reference_point == reference
    fresh = [
        record
        for record in records
        if record.kind is Kind.STATE_READ
        and record.correlation == GOAL_LINK
        and (start := record.observed.earliest) is not None
        and inp.runtime_time - start <= inp.definition.max_evidence_age_ms
        and (reference is None or start >= reference)
    ]
    latest = [
        record
        for record in fresh
        if not any(
            other.observed.earliest is not None and record.observed.latest < other.observed.earliest
            for other in fresh
        )
    ]
    if result.verification_row in ("G-1", "G-2"):
        return
    expected_row = None
    if latest and all(type(record.state) is int and record.state == 1 for record in latest):
        expected_row = "G-3" if reference is None else "G-5"
    elif (
        reference is not None
        and latest
        and all(type(record.state) is int and record.state != 1 for record in latest)
    ):
        expected_row = "G-6"
    if expected_row is None:
        assert result.verification_row not in ("G-3", "G-5", "G-6")
    else:
        assert result.verification_row == expected_row
        assert result.verification_evidence_ids == tuple(sorted(r.evidence_id for r in latest))


def test_snapshot_generator_exercises_every_contract_row_and_contradiction() -> None:
    hits: Counter[str] = Counter()

    @given(inp=snapshots())
    @settings(max_examples=2000, phases=(Phase.generate,), derandomize=True)
    def sample(inp: EvaluationInput) -> None:
        result = evaluate(inp)
        hits.update(attempt.row for attempt in result.attempts)
        hits.update((result.verification_row, *result.contradictions))
        if any(
            attempt.row == "AA-2" and {"applied", "cancelled"} <= set(attempt.evidence_ids)
            for attempt in result.attempts
        ):
            hits.update(("X-1 current applied/cancelled",))

    sample()
    print("2000 snapshots: " + ", ".join(f"{row}={count}" for row, count in sorted(hits.items())))
    expected = {
        *(f"AA-{i}" for i in range(8)),
        "AA-RECORDED",
        *(f"G-{i}" for i in range(1, 9)),
        "X-1",
        "X-2",
        "X-1 current applied/cancelled",
    }
    assert set(hits) == expected


@pytest.mark.parametrize(
    "definition", [STATE_DEFINITION, EFFECT_DEFINITION], ids=["state", "effect"]
)
@given(data=st.data())
def test_action_axes_accept_evaluation_and_actions_without_dispatch_cannot_verify(
    definition: ActionDefinition, data: DataObject
) -> None:
    inp = data.draw(snapshots(definition))
    result = evaluate(inp)
    no_dispatch = result.history is WriteHistoryOutcome.NO_WRITE_DISPATCHED
    if no_dispatch:
        assert result.verification not in (
            Verification.VERIFIED,
            Verification.NOT_SATISFIED,
            Verification.INCONCLUSIVE,
        )
    retry_safety = inp.definition.retry_safety
    window = (
        IdempotencyWindow.UNKNOWN
        if retry_safety is RetrySafety.IDEMPOTENT_WITH_KEY
        and result.history is WriteHistoryOutcome.UNKNOWN
        else IdempotencyWindow.NOT_APPLICABLE
    )
    attempts = sorted(inp.attempts, key=lambda attempt: attempt.attempt_number)
    ActionAxes(
        action_kind=inp.definition.action_kind,
        retry_safety=retry_safety,
        idempotency_window=window,
        goal_verifiable=goal_verifiable(inp.definition, inp.profile),
        attestation=OperatorAttestation.NONE,
        rejection=PreDispatchRejection.NONE,
        cancellation=Cancellation.NONE,
        verification=result.verification,
        history=result.history,
        has_unresolved_attempt=result.has_unresolved_attempt,
        has_conflicting_attempt=result.has_conflicting_attempt,
        latest_operation_settled=any(
            attempt.operation_key == attempts[-1].operation_key
            and evaluated.assessment.outcome is Outcome.CONFIRMED_NOT_APPLIED
            for attempt, evaluated in zip(attempts, result.attempts, strict=True)
        ),
        budget_remaining=no_dispatch or retry_safety is not RetrySafety.NEVER_RETRY,
    )
