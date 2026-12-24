"""Restate the Week 3 evidence decision rows and safety rules in fixtures."""

import ast
import re
from collections.abc import Sequence
from dataclasses import fields, replace
from itertools import product
from pathlib import Path
from typing import TypedDict, cast

import pytest

from actraforge.domain import (
    MISSING,
    ActionDefinition,
    ActionKind,
    AdvisoryReason,
    AttemptRecord,
    Attribution,
    CanonicalValue,
    ConstantSource,
    Correlation,
    EffectGoal,
    EvidenceRecord,
    EvidenceRuleError,
    EvidenceSource,
    GoalPair,
    IdCase,
    ObservationWindow,
    PayloadSource,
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
    derive_attribution,
    validate_definition,
    validate_profile,
)
from actraforge.domain import AssessmentBasis as Basis
from actraforge.domain import AttemptOutcome as Outcome
from actraforge.domain import (
    ChannelKind as Channel,
)
from actraforge.domain import (
    CorrelationKind as Link,
)
from actraforge.domain import DeliveryStatus as Delivery
from actraforge.domain import EvidenceAssertion as Assertion
from actraforge.domain import EvidenceKind as Kind
from actraforge.domain import GoalVerification as Verification
from actraforge.domain import TargetCapability as Capability
from actraforge.domain import TrustLevel as Trust
from actraforge.domain.evaluation import (
    EvaluationError,
    EvaluationInput,
    RecordedConclusions,
    RecordedNotApplied,
    evaluate,
    is_before,
    is_fresh,
    latest_reads,
)

ROOT = Path(__file__).resolve().parents[2]
CONTRACT_PATH = ROOT / "docs" / "contracts" / "EVIDENCE_MODEL.md"
EVALUATION_PATH = ROOT / "src" / "actraforge" / "domain" / "evaluation.py"

HASH = "v1:sha256:" + "0" * 64
REF = ProfileRef("acme.device", 1)
RESOURCE = ResourceTemplate("device", "/id")
STATE_GOAL = StateGoal(RESOURCE, (GoalPair("", ConstantSource(1)),))
EFFECT_GOAL = EffectGoal("device.restart")
PAYLOAD: CanonicalValue = canonical_object((("id", "dev-1"),))
TENANT = "tenant-a"
GOAL_KEY = ResourceKey(TENANT, "device", "dev-1")
ATTEMPT = AttemptRecord("a1", "action", 1, "op", 100, 150, HASH)
RESEND = replace(ATTEMPT, attempt_id="a2", attempt_number=2, intent_at=130)
SOURCE = SourceDeclaration(
    "target",
    "https://device.invalid",
    "key-ref",
    True,
    TenantBinding.ENDPOINT,
    frozenset(Kind),
    ReadSemantics.LIVE,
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
            Capability.DEFINITIVE_REJECTION,
            Capability.TARGET_CANCELLATION,
            Capability.COMMAND_EXPIRY,
            Capability.STATE_READ,
            Capability.OPERATION_STATUS_QUERY,
            Capability.EFFECT_EVENTS,
        }
    ),
    (ResourceKind("device", IdCase.SENSITIVE),),
    (SOURCE,),
    max_clock_skew_ms=5,
    max_transit_ms=2,
    dedup_window_ms=100,
    operation_key_echo=True,
    status_applied_means_effect=False,
)
DEFINITION = ActionDefinition(
    "device.set_config",
    1,
    "Set the device configuration.",
    ActionKind.STATE,
    RetrySafety.IDEMPOTENT_WITH_KEY,
    REF,
    HASH,
    (RESOURCE,),
    STATE_GOAL,
    frozenset({"applied"}),
    frozenset({"SCHEMA_INVALID"}),
    attempt_budget=3,
    settle_ms=10,
    max_evidence_age_ms=80,
    max_dispatch_latency_ms=3,
    write_bumps_state_version=True,
    command_expiry_ms=50,
)
EFFECT_DEFINITION = replace(
    DEFINITION, action_kind=ActionKind.EFFECT, goal=EFFECT_GOAL, write_bumps_state_version=False
)
EMPTY_RECORDED = RecordedConclusions((), frozenset(), False)

Axes = tuple[Delivery, Outcome, Basis]
VALID_AXES: set[Axes] = {
    (Delivery.NOT_SENT, Outcome.NOT_DISPATCHED, Basis.DISPATCH_GUARD),
    *(
        (status, Outcome.CONFIRMED_NOT_APPLIED, Basis.TRUSTED_EVIDENCE)
        for status in (Delivery.REJECTED, Delivery.CANCELLED, Delivery.EXPIRED)
    ),
    *(
        (status, Outcome.CONFIRMED_APPLIED, Basis.TRUSTED_EVIDENCE)
        for status in (
            Delivery.NO_RESPONSE,
            Delivery.ACKNOWLEDGED,
            Delivery.QUEUED,
            Delivery.DELIVERED,
            Delivery.EXPIRED,
        )
    ),
    *(
        (status, Outcome.UNKNOWN, basis)
        for status in (
            Delivery.NO_RESPONSE,
            Delivery.ACKNOWLEDGED,
            Delivery.QUEUED,
            Delivery.DELIVERED,
            Delivery.REJECTED,
            Delivery.CANCELLED,
            Delivery.EXPIRED,
        )
        for basis in (Basis.NO_CONCLUSIVE_EVIDENCE, Basis.CONFLICTING_EVIDENCE)
    ),
}


def snapshot(
    *evidence: EvidenceRecord,
    attempts: tuple[AttemptRecord, ...] = (ATTEMPT,),
    aborted: frozenset[str] = frozenset(),
    unsent: frozenset[str] = frozenset(),
    recorded: RecordedConclusions = EMPTY_RECORDED,
    definition: ActionDefinition = DEFINITION,
    profile: TargetProfile = PROFILE,
    runtime_time: int = 200,
) -> EvaluationInput:
    return EvaluationInput(
        tenant_id=TENANT,
        action_id="action",
        definition=definition,
        profile=profile,
        payload=PAYLOAD,
        attempts=attempts,
        aborted_attempt_ids=aborted,
        unsent_attempt_ids=unsent,
        evidence=evidence,
        recorded=recorded,
        runtime_time=runtime_time,
    )


def record(
    evidence_id: str,
    kind: Kind,
    assertion: Assertion | None,
    *,
    earliest: int | None = 160,
    latest: int = 160,
    received_at: int | None = None,
    channel: Channel | None = None,
    link: Link | None = None,
    value: str | ResourceKey | None = None,
    trust: Trust = Trust.TRUSTED,
    tenant: str = TENANT,
    event_id: str | None = None,
    state: StateValue = 1,
    version: int | None = None,
    effect: str = EFFECT_GOAL.effect_type,
    source_id: str = SOURCE.source_id,
) -> EvidenceRecord:
    allowed_channels = (
        {Channel.TARGET_EXCHANGE}
        if kind is Kind.TARGET_RESPONSE
        else {Channel.TARGET_QUERY, Channel.TARGET_PUSH}
    )
    if channel is None:
        channel = Channel.TARGET_EXCHANGE if kind is Kind.TARGET_RESPONSE else Channel.TARGET_QUERY
    if link is None:
        if kind is Kind.TARGET_RESPONSE:
            link = Link.REQUEST_BOUND
        elif kind is Kind.STATE_READ:
            link = Link.RESOURCE_KEY
        else:
            link = Link.OPERATION_KEY
    if value is None:
        default_values: dict[Link, str | ResourceKey | None] = {
            Link.REQUEST_BOUND: ATTEMPT.attempt_id,
            Link.OPERATION_KEY: ATTEMPT.operation_key,
            Link.RESOURCE_KEY: replace(GOAL_KEY, tenant_id=tenant),
            Link.NONE: None,
        }
        value = default_values[link]
    reasons = set()
    if trust is Trust.ADVISORY:
        reasons.add(AdvisoryReason.NOT_ADAPTER_INGESTED)
        if channel not in allowed_channels:
            reasons.add(AdvisoryReason.CHANNEL_NOT_ALLOWED)
    return EvidenceRecord(
        evidence_id,
        event_id,
        tenant,
        "stale-action-link" if link is not Link.NONE else None,
        EvidenceSource(source_id, channel, True),
        trust,
        frozenset(reasons),
        kind,
        Correlation(link, value),
        assertion,
        state if kind is Kind.STATE_READ else MISSING,
        version,
        effect if kind is Kind.EFFECT_EVENT else None,
        ObservationWindow(earliest, latest),
        latest if received_at is None else received_at,
        HASH,
        f"content/{evidence_id}",
    )


def read(
    evidence_id: str,
    start: int | None,
    end: int,
    state: StateValue = 1,
    *,
    version: int | None = None,
) -> EvidenceRecord:
    return record(
        evidence_id, Kind.STATE_READ, None, earliest=start, latest=end, state=state, version=version
    )


APPLIED = record("applied", Kind.TARGET_RESPONSE, Assertion.APPLIED)
REJECTED = record("rejected", Kind.TARGET_RESPONSE, Assertion.REJECTED_DEFINITIVE)
CANCELLED = record("cancelled", Kind.OPERATION_STATUS, Assertion.CANCELLED_FINAL)
NEVER_EXECUTED = record("absent", Kind.OPERATION_STATUS, Assertion.NEVER_EXECUTED)
EFFECT = record("effect", Kind.EFFECT_EVENT, Assertion.EFFECT_OCCURRED)
ACK = record("ack", Kind.TARGET_RESPONSE, Assertion.ACCEPTED)
DELIVERED = record("delivered", Kind.DELIVERY_SIGNAL, Assertion.DELIVERED)
HOLDS = read("holds", 120, 120)
NOT_HOLDS = read("not-holds", 120, 120, 2)
BEFORE = read("baseline", 90, 90, 2, version=1)
AFTER = read("later", 156, 156, 2, version=1)


def test_fixtures_satisfy_registration_contract() -> None:
    assert validate_profile(PROFILE) == ()
    assert validate_definition(DEFINITION, PROFILE) == ()
    assert validate_definition(EFFECT_DEFINITION, PROFILE) == ()


ATTEMPT_CASES: list[tuple[EvaluationInput, str, Axes, tuple[str, ...]]] = [
    (
        snapshot(
            APPLIED,
            REJECTED,
            record("queued", Kind.TARGET_RESPONSE, Assertion.QUEUED),
            record(
                "request-delivered",
                Kind.DELIVERY_SIGNAL,
                Assertion.DELIVERED,
                channel=Channel.TARGET_EXCHANGE,
                link=Link.REQUEST_BOUND,
                trust=Trust.ADVISORY,
            ),
            unsent=frozenset({"a1"}),
        ),
        "AA-0",
        (Delivery.NO_RESPONSE, Outcome.UNKNOWN, Basis.NO_CONCLUSIVE_EVIDENCE),
        (),
    ),
    (
        snapshot(aborted=frozenset({"a1"})),
        "AA-1",
        (Delivery.NOT_SENT, Outcome.NOT_DISPATCHED, Basis.DISPATCH_GUARD),
        (),
    ),
    (
        snapshot(APPLIED, REJECTED),
        "AA-2",
        (Delivery.NO_RESPONSE, Outcome.UNKNOWN, Basis.CONFLICTING_EVIDENCE),
        ("applied", "rejected"),
    ),
    (
        snapshot(APPLIED),
        "AA-3",
        (Delivery.ACKNOWLEDGED, Outcome.CONFIRMED_APPLIED, Basis.TRUSTED_EVIDENCE),
        ("applied",),
    ),
    (
        snapshot(REJECTED),
        "AA-4",
        (Delivery.REJECTED, Outcome.CONFIRMED_NOT_APPLIED, Basis.TRUSTED_EVIDENCE),
        ("rejected",),
    ),
    (
        snapshot(CANCELLED),
        "AA-5",
        (Delivery.CANCELLED, Outcome.CONFIRMED_NOT_APPLIED, Basis.TRUSTED_EVIDENCE),
        ("cancelled",),
    ),
    (
        snapshot(NEVER_EXECUTED),
        "AA-6",
        (Delivery.EXPIRED, Outcome.CONFIRMED_NOT_APPLIED, Basis.TRUSTED_EVIDENCE),
        ("absent",),
    ),
    (
        snapshot(ACK),
        "AA-7",
        (Delivery.ACKNOWLEDGED, Outcome.UNKNOWN, Basis.NO_CONCLUSIVE_EVIDENCE),
        ("ack",),
    ),
    (
        snapshot(
            recorded=RecordedConclusions(
                (RecordedNotApplied("a1", Delivery.CANCELLED),), frozenset(), False
            )
        ),
        "AA-RECORDED",
        (Delivery.CANCELLED, Outcome.CONFIRMED_NOT_APPLIED, Basis.TRUSTED_EVIDENCE),
        (),
    ),
]


@pytest.mark.parametrize(
    ("inp", "row", "expected", "ids"),
    ATTEMPT_CASES,
    ids=[row for _, row, _, _ in ATTEMPT_CASES],
)
def test_attempt_rows(inp: EvaluationInput, row: str, expected: Axes, ids: tuple[str, ...]) -> None:
    (attempt,) = evaluate(inp).attempts
    assessment = attempt.assessment
    assert attempt.row == row
    assert (assessment.delivery, assessment.outcome, assessment.basis) == expected
    assert attempt.evidence_ids == ids
    assert len(VALID_AXES) == 23
    assert expected in VALID_AXES


VERIFICATION_CASES: list[tuple[EvaluationInput, str, Verification, tuple[str, ...]]] = [
    (
        snapshot(
            profile=replace(PROFILE, capabilities=PROFILE.capabilities - {Capability.STATE_READ}),
            recorded=RecordedConclusions((), frozenset(), True),
        ),
        "G-1",
        Verification.UNVERIFIABLE,
        (),
    ),
    (snapshot(HOLDS, NOT_HOLDS), "G-2", Verification.DISPUTED, ("holds", "not-holds")),
    (snapshot(HOLDS, attempts=()), "G-3", Verification.ALREADY_SATISFIED, ("holds",)),
    (snapshot(EFFECT, definition=EFFECT_DEFINITION), "G-4", Verification.VERIFIED, ("effect",)),
    (snapshot(HOLDS), "G-5", Verification.VERIFIED, ("holds",)),
    (snapshot(NOT_HOLDS), "G-6", Verification.NOT_SATISFIED, ("not-holds",)),
    (snapshot(read("pre", 105, 105)), "G-7", Verification.INCONCLUSIVE, ("pre",)),
    (snapshot(), "G-8", Verification.NOT_CHECKED, ()),
]


@pytest.mark.parametrize(
    ("inp", "row", "expected", "ids"),
    VERIFICATION_CASES,
    ids=[row for _, row, _, _ in VERIFICATION_CASES],
)
def test_verification_rows(
    inp: EvaluationInput, row: str, expected: Verification, ids: tuple[str, ...]
) -> None:
    result = evaluate(inp)
    assert result.verification is expected
    assert result.verification_row == row
    assert result.verification_evidence_ids == ids


def _parse_contract_rows(source: str, section: str, header: str, prefix: str) -> set[str]:
    lines = iter(source.splitlines())
    for line in lines:
        if line == section:
            break
    else:
        raise ValueError(f"Missing section {section!r}")

    for line in lines:
        if line.startswith(header):
            break
        if line.startswith("#"):
            raise ValueError(f"Missing table in {section!r}")
    else:
        raise ValueError(f"Missing table in {section!r}")

    if not next(lines, "").startswith("| --- |"):
        raise ValueError(f"Missing table separator in {section!r}")

    rows: set[str] = set()
    for line in lines:
        if not line.startswith("|"):
            break
        row = line.split("|", 2)[1].strip()
        if re.fullmatch(rf"{prefix}-(?:[0-9]+|[A-Z]+)", row) is None or row in rows:
            raise ValueError(f"Invalid or duplicate row ID {row!r} in {section!r}")
        rows.add(row)
    return rows


def test_evaluation_rows_match_the_published_contract_tables() -> None:
    contract = CONTRACT_PATH.read_text(encoding="utf-8")
    attempt_rows = _parse_contract_rows(
        contract, "### 7.1 Attempt assessment", "| # | Evidence present", "AA"
    )
    verification_rows = _parse_contract_rows(
        contract, "### 7.2 Goal verification", "| # | Condition", "G"
    )
    source = ast.parse(EVALUATION_PATH.read_text(encoding="utf-8"))
    implemented_rows = {
        node.value
        for node in ast.walk(source)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and re.fullmatch(r"(?:AA|G)-[\w-]+", node.value)
    }
    assert implemented_rows == attempt_rows | verification_rows
    assert {
        attempt.row for inp, _, _, _ in ATTEMPT_CASES for attempt in evaluate(inp).attempts
    } == attempt_rows
    assert {
        evaluate(inp).verification_row for inp, _, _, _ in VERIFICATION_CASES
    } == verification_rows


def test_observation_order_freshness_and_maximal_reads() -> None:
    old = read("old", None, 10)
    first = read("a", 11, 20)
    touching = read("b", 20, 25, "undetermined")
    unknown_start = read("c", None, 22)
    assert is_before(old.observed, first.observed)
    assert not is_before(first.observed, touching.observed)
    assert not is_before(first.observed, unknown_start.observed)
    assert is_fresh(window=first.observed, runtime_time=91, max_age_ms=80)
    assert not is_fresh(first.observed, 92, 80)
    assert not is_fresh(unknown_start.observed, 22, 80)
    assert latest_reads((touching, old, unknown_start, first)) == (first, touching, unknown_start)
    assert latest_reads(()) == ()
    assert fields(EvaluationInput)[-1].name == "runtime_time"
    assert snapshot(runtime_time=123).runtime_time == 123


@pytest.mark.parametrize("bad_reads", [None, {HOLDS}, (None,)])
def test_latest_reads_requires_a_sequence_of_evidence(bad_reads: object) -> None:
    with pytest.raises(TypeError, match=r"^reads"):
        latest_reads(cast(Sequence[EvidenceRecord], bad_reads))


def test_inv12_advisory_changes_no_axis_and_does_not_mask_trusted_replay() -> None:
    trusted = record(
        "applied-push",
        Kind.OPERATION_STATUS,
        Assertion.APPLIED,
        channel=Channel.TARGET_PUSH,
        event_id="shared",
    )
    earlier_advisory = record(
        "ignored",
        Kind.OPERATION_STATUS,
        Assertion.CANCELLED_FINAL,
        channel=Channel.TARGET_PUSH,
        event_id="shared",
        latest=159,
        earliest=159,
        trust=Trust.ADVISORY,
    )
    advisory_read = replace(
        NOT_HOLDS,
        trust=Trust.ADVISORY,
        advisory_reasons=frozenset({AdvisoryReason.NOT_AUTHORITATIVE}),
    )
    assert evaluate(snapshot(earlier_advisory, trusted, advisory_read)) == evaluate(
        snapshot(trusted)
    )


def test_c7_goal_evidence_never_confirms_attempt_or_attributes() -> None:
    result = evaluate(snapshot(HOLDS))
    assert result.attempts[0].assessment.outcome is Outcome.UNKNOWN
    assert result.verification is Verification.VERIFIED
    assert derive_attribution(result.verification, result.history) is Attribution.UNATTRIBUTED


@pytest.mark.parametrize(
    ("kind", "assertion"),
    [
        (Kind.TARGET_RESPONSE, Assertion.REJECTED_OTHER),
        (Kind.TARGET_RESPONSE, Assertion.NO_USABLE_RESPONSE),
        (Kind.OPERATION_STATUS, Assertion.NOT_FOUND),
        (Kind.OPERATION_STATUS, Assertion.EXPIRED),
        (Kind.DELIVERY_SIGNAL, Assertion.EXPIRED),
    ],
)
def test_inv04_other_signals_never_prove_non_application(kind: Kind, assertion: Assertion) -> None:
    assessment = evaluate(snapshot(record("signal", kind, assertion))).attempts[0]
    assert assessment.row == "AA-7"
    assert assessment.assessment.delivery is Delivery.NO_RESPONSE
    assert assessment.assessment.outcome is Outcome.UNKNOWN


def test_inv04_goal_not_holds_alone_never_proves_non_application() -> None:
    result = evaluate(snapshot(NOT_HOLDS))
    assert result.verification is Verification.NOT_SATISFIED
    assert result.attempts[0].assessment.outcome is Outcome.UNKNOWN


@pytest.mark.parametrize(
    ("start", "row"), [(None, "AA-7"), (130, "AA-7"), (138, "AA-7"), (139, "AA-5")]
)
def test_c4_cancelled_final_must_start_after_latest_possible_arrival(
    start: int | None, row: str
) -> None:
    # The latest intent is at 130, with 3 ms of dispatch latency and 5 ms of clock skew.
    evidence = replace(CANCELLED, observed=ObservationWindow(start, 160))
    result = evaluate(snapshot(evidence, attempts=(ATTEMPT, RESEND)))
    assert tuple(attempt.row for attempt in result.attempts) == (row, row)


def test_c4_rejection_is_only_for_its_own_request() -> None:
    assert evaluate(snapshot(REJECTED, attempts=(ATTEMPT, RESEND))).attempts[1].row == "AA-7"
    wrong = replace(REJECTED, correlation=Correlation(Link.REQUEST_BOUND, "unknown-attempt"))
    keyed = replace(REJECTED, correlation=Correlation(Link.OPERATION_KEY, ATTEMPT.operation_key))
    for evidence in (wrong, keyed):
        assert evaluate(snapshot(evidence, attempts=(ATTEMPT, RESEND))) == evaluate(
            snapshot(attempts=(ATTEMPT, RESEND))
        )


@pytest.mark.parametrize(
    ("evidence", "missing"),
    [(REJECTED, Capability.DEFINITIVE_REJECTION), (CANCELLED, Capability.TARGET_CANCELLATION)],
)
def test_aa4_aa5_require_target_capability(evidence: EvidenceRecord, missing: Capability) -> None:
    definition = replace(DEFINITION, definitive_rejection_codes=frozenset())
    profile = replace(PROFILE, capabilities=PROFILE.capabilities - {missing})
    result = evaluate(snapshot(evidence, definition=definition, profile=profile))
    assert result.attempts[0].row == "AA-7"
    assert result.attempts[0].assessment.outcome is Outcome.UNKNOWN


def test_aa4_through_aa6_have_first_match_priority() -> None:
    for evidence, row, ids in (
        ((REJECTED, CANCELLED, NEVER_EXECUTED), "AA-4", ("rejected",)),
        ((CANCELLED, NEVER_EXECUTED), "AA-5", ("cancelled",)),
    ):
        attempt = evaluate(snapshot(*evidence)).attempts[0]
        assert (attempt.row, attempt.evidence_ids) == (row, ids)


def test_c9_first_ingested_duplicate_wins_before_correlation() -> None:
    first = record(
        "a",
        Kind.OPERATION_STATUS,
        Assertion.CANCELLED_FINAL,
        channel=Channel.TARGET_PUSH,
        event_id="shared",
        link=Link.NONE,
    )
    earlier_receipt = record(
        "z",
        Kind.OPERATION_STATUS,
        Assertion.APPLIED,
        earliest=105,
        latest=105,
        channel=Channel.TARGET_PUSH,
        event_id="shared",
    )
    later_receipt = replace(earlier_receipt, evidence_id="0", received_at=161)
    independent = replace(
        earlier_receipt,
        evidence_id="independent",
        source=replace(earlier_receipt.source, source_id="other"),
    )
    assert evaluate(snapshot(first, earlier_receipt, later_receipt)) == evaluate(snapshot(first))
    assert evaluate(snapshot(earlier_receipt, later_receipt, first)) == evaluate(
        snapshot(earlier_receipt)
    )
    assert evaluate(snapshot(first, independent)).attempts[0].row == "AA-3"


@pytest.mark.parametrize("first", [APPLIED, REJECTED], ids=["applied-first", "rejected-first"])
def test_x1_arrival_order_does_not_resolve_conflicting_evidence(first: EvidenceRecord) -> None:
    other = REJECTED if first is APPLIED else APPLIED
    result = evaluate(
        snapshot(first, replace(other, received_at=161), definition=EFFECT_DEFINITION)
    )
    assert result == evaluate(snapshot(APPLIED, REJECTED, definition=EFFECT_DEFINITION))
    assert result.contradictions == ("X-1",)
    assert result.history is WriteHistoryOutcome.UNKNOWN
    assert result.has_unresolved_attempt
    assert result.has_conflicting_attempt
    assert result.attempts[0].row == "AA-2"
    assert result.verification_row == "G-2"
    assert result.verification_evidence_ids == ("applied", "rejected")


@pytest.mark.parametrize(
    ("non_application", "definition", "verification"),
    [
        (CANCELLED, EFFECT_DEFINITION, Verification.DISPUTED),
        (NEVER_EXECUTED, DEFINITION, Verification.NOT_CHECKED),
    ],
)
def test_c3_e7_any_operation_effect_conflicts_with_non_application(
    non_application: EvidenceRecord, definition: ActionDefinition, verification: Verification
) -> None:
    other_effect = replace(EFFECT, effect_type="device.shutdown")
    result = evaluate(snapshot(other_effect, non_application, definition=definition))
    assert result.attempts[0].row == "AA-2"
    assert result.contradictions == ("X-1",)
    assert result.verification is verification
    assert result.reference_point == other_effect.observed.latest + definition.settle_ms
    if definition.action_kind is ActionKind.EFFECT:
        assert result.verification_evidence_ids == ("cancelled", "effect")


@pytest.mark.parametrize(
    ("evidence", "attempts", "expected"),
    [
        (read("stale", 119, 130), (), Verification.NOT_CHECKED),
        (read("stale", 119, 130, 2), (ATTEMPT,), Verification.INCONCLUSIVE),
        (read("early", 109, 115), (ATTEMPT,), Verification.INCONCLUSIVE),
        (read("early", 109, 115, 2), (ATTEMPT,), Verification.INCONCLUSIVE),
        (read("unknown-time", None, 130), (), Verification.NOT_CHECKED),
        (APPLIED, (ATTEMPT,), Verification.NOT_CHECKED),
    ],
)
def test_inv01_unqualified_reads_and_write_responses_do_not_verify(
    evidence: EvidenceRecord, attempts: tuple[AttemptRecord, ...], expected: Verification
) -> None:
    assert evaluate(snapshot(evidence, attempts=attempts)).verification is expected


def test_inv01_state_in_write_exchange_is_advisory() -> None:
    echo = record(
        "echo", Kind.STATE_READ, None, channel=Channel.TARGET_EXCHANGE, trust=Trust.ADVISORY
    )
    assert evaluate(snapshot(echo)) == evaluate(snapshot())


def test_read_ending_at_first_intent_is_outside_pre_dispatch_set() -> None:
    earlier = read("earlier", 98, 99)
    at_intent = read("at-intent", 99, 100, 2)
    result = evaluate(snapshot(earlier, at_intent, runtime_time=160))
    assert result.contradictions == ()
    assert result.verification_row == "G-7"
    assert result.verification_evidence_ids == ("at-intent", "earlier")


@pytest.mark.parametrize(
    ("attempts", "expected", "blocked"),
    [
        ((), Verification.ALREADY_SATISFIED, Verification.NOT_CHECKED),
        ((ATTEMPT,), Verification.VERIFIED, Verification.INCONCLUSIVE),
    ],
)
def test_latest_reads_only_and_newer_undetermined_blocks_positive_goal(
    attempts: tuple[AttemptRecord, ...], expected: Verification, blocked: Verification
) -> None:
    earlier = read("earlier", 130, 130, 2)
    later = read("later", 140, 140)
    undetermined = read("undetermined", 150, 152, "uncomparable")
    assert evaluate(snapshot(earlier, later, attempts=attempts)).verification is expected
    assert (
        evaluate(snapshot(earlier, later, undetermined, attempts=attempts)).verification is blocked
    )
    assert evaluate(snapshot(later, undetermined, attempts=attempts)).contradictions == ()


def test_latest_read_can_establish_not_satisfied_after_an_ordered_change() -> None:
    result = evaluate(snapshot(HOLDS, read("changed", 121, 121, 2)))
    assert result.verification_row == "G-6"
    assert result.contradictions == ()


@pytest.mark.parametrize("value", [1, 2])
def test_no_dispatched_attempt_has_no_reference_point_or_post_dispatch_goal(value: int) -> None:
    result = evaluate(snapshot(read("read", 160, 160, value), aborted=frozenset({"a1"})))
    assert result.reference_point is None
    assert result.history is WriteHistoryOutcome.NO_WRITE_DISPATCHED
    assert result.verification_row == ("G-3" if value == 1 else "G-8")


def test_x2_checks_non_maximal_reads_in_both_sets() -> None:
    before_holds = read("before-holds", 92, 95)
    before_not = read("before-not", 95, 97, 2)
    newest = read("newest", 98, 98)
    pre_dispatch = evaluate(snapshot(before_holds, before_not, newest, runtime_time=160))
    post_reference = evaluate(snapshot(HOLDS, NOT_HOLDS, read("newest", 130, 130)))
    for result in (pre_dispatch, post_reference):
        assert result.verification_row == "G-2"
        assert result.contradictions == ("X-2",)
    assert pre_dispatch.verification_evidence_ids == ("before-holds", "before-not")
    assert post_reference.verification_evidence_ids == ("holds", "not-holds")
    assert evaluate(snapshot(read("pre", 99, 99, 2), HOLDS, runtime_time=160)).contradictions == ()


def test_g1_still_reports_both_current_contradictions() -> None:
    profile = replace(PROFILE, capabilities=PROFILE.capabilities - {Capability.STATE_READ})
    result = evaluate(
        snapshot(APPLIED, REJECTED, read("yes", 170, 170), read("no", 170, 170, 2), profile=profile)
    )
    assert result.verification_row == "G-1"
    assert result.verification is Verification.UNVERIFIABLE
    assert result.contradictions == ("X-1", "X-2")


def test_recorded_not_applied_and_dispute_survive_staleness() -> None:
    baseline = read("baseline", 90, 95, version=1)
    after = read("after", 160, 160, version=1)
    conflict = read("conflict", 159, 161, 2)
    inp = snapshot(baseline, after, conflict)
    earlier = evaluate(inp)
    assert earlier.attempts[0].row == "AA-6"
    assert earlier.verification is Verification.DISPUTED
    sticky = RecordedConclusions((RecordedNotApplied("a1", Delivery.EXPIRED),), frozenset(), True)
    later = evaluate(snapshot(*inp.evidence, runtime_time=300, recorded=sticky))
    assert later.attempts[0].row == "AA-6"
    assert later.verification is Verification.DISPUTED
    assert later.contradictions == ()
    recorded_only = evaluate(snapshot(recorded=sticky))
    assert recorded_only.attempts[0].row == "AA-RECORDED"
    assert recorded_only.verification_row == "G-2"
    assert recorded_only.verification_evidence_ids == ()
    new_applied = replace(APPLIED, received_at=301)
    recorded_conflict = evaluate(snapshot(new_applied, runtime_time=301, recorded=sticky))
    assert recorded_conflict.attempts[0].row == "AA-2"
    assert recorded_conflict.contradictions == ("X-1",)


@pytest.mark.parametrize("evidence", [(), (DELIVERED,), (APPLIED,), (REJECTED,)])
def test_recorded_conflict_is_aa2_with_aa7_delivery(evidence: tuple[EvidenceRecord, ...]) -> None:
    recorded = RecordedConclusions((), frozenset({"a1"}), False)
    result = evaluate(snapshot(*evidence, recorded=recorded, definition=EFFECT_DEFINITION))
    attempt = result.attempts[0]
    assert attempt.row == "AA-2"
    assert attempt.assessment.outcome is Outcome.UNKNOWN
    assert attempt.assessment.basis is Basis.CONFLICTING_EVIDENCE
    assert attempt.assessment.delivery is (
        Delivery.DELIVERED if DELIVERED in evidence else Delivery.NO_RESPONSE
    )
    assert result.contradictions == ("X-1",)
    assert result.verification_row == "G-2"
    assert result.verification_evidence_ids == ()


def test_aa6_unchanged_version_proves_expiry_without_freshness() -> None:
    result = evaluate(snapshot(BEFORE, AFTER, runtime_time=500))
    assert result.attempts[0].row == "AA-6"
    assert result.attempts[0].evidence_ids == ("baseline", "later")
    assert result.verification_row == "G-7"


def test_aa6_state_version_path_requires_state_action_and_version_bump() -> None:
    for definition in (EFFECT_DEFINITION, replace(DEFINITION, write_bumps_state_version=False)):
        assert evaluate(snapshot(BEFORE, AFTER, definition=definition)).attempts[0].row == "AA-7"


def test_aa6_does_not_apply_before_expiry_plus_skew_or_at_its_observation_boundary() -> None:
    at_boundary = read("later", 155, 155, version=1)
    before_margin = read("later", 154, 154, version=1)
    assert evaluate(snapshot(BEFORE, before_margin, runtime_time=154)).attempts[0].row == "AA-7"
    assert evaluate(snapshot(BEFORE, at_boundary, runtime_time=155)).attempts[0].row == "AA-7"


@pytest.mark.parametrize(
    ("baseline", "later", "profile"),
    [
        (BEFORE, replace(AFTER, state_version=2), PROFILE),
        (BEFORE, replace(AFTER, state_version=None), PROFILE),
        (read("baseline", 99, 100, version=1), AFTER, PROFILE),
        (
            BEFORE,
            replace(AFTER, source=replace(AFTER.source, source_id="other")),
            replace(PROFILE, sources=(SOURCE, replace(SOURCE, source_id="other"))),
        ),
        (
            BEFORE,
            AFTER,
            replace(
                PROFILE,
                sources=(
                    replace(SOURCE, state_versioned=False),
                    replace(SOURCE, source_id="other"),
                ),
            ),
        ),
    ],
)
def test_aa6_requires_the_same_declared_counter(
    baseline: EvidenceRecord, later: EvidenceRecord, profile: TargetProfile
) -> None:
    assert evaluate(snapshot(baseline, later, profile=profile)).attempts[0].row == "AA-7"


def test_aa6_never_executed_requires_status_capability() -> None:
    no_status = replace(
        PROFILE, capabilities=PROFILE.capabilities - {Capability.OPERATION_STATUS_QUERY}
    )
    assert evaluate(snapshot(NEVER_EXECUTED, profile=no_status)).attempts[0].row == "AA-7"


@pytest.mark.parametrize(
    ("intent_at", "start", "row"),
    [
        (130, 155, "AA-7"),
        (130, 156, "AA-6"),
        (160, None, "AA-7"),
        (160, 161, "AA-7"),
        (160, 168, "AA-7"),
        (160, 169, "AA-6"),
    ],
)
def test_c4_aa6_never_executed_requires_observation_after_deadline_and_arrival(
    intent_at: int, start: int | None, row: str
) -> None:
    resend = replace(RESEND, intent_at=intent_at)
    evidence = replace(NEVER_EXECUTED, observed=ObservationWindow(start, 169), received_at=169)
    result = evaluate(snapshot(evidence, attempts=(ATTEMPT, resend)))
    assert tuple(attempt.row for attempt in result.attempts) == (row, row)


@pytest.mark.parametrize(
    ("evidence", "outcome"),
    [
        (
            record("uncorrelated", Kind.EFFECT_EVENT, Assertion.EFFECT_OCCURRED, link=Link.NONE),
            Outcome.UNKNOWN,
        ),
        (
            record("wrong-key", Kind.EFFECT_EVENT, Assertion.EFFECT_OCCURRED, value="unrelated"),
            Outcome.UNKNOWN,
        ),
        (replace(EFFECT, effect_type="device.shutdown"), Outcome.CONFIRMED_APPLIED),
        (APPLIED, Outcome.CONFIRMED_APPLIED),
    ],
)
def test_c8_effect_needs_a_linked_matching_effect_or_declared_status(
    evidence: EvidenceRecord, outcome: Outcome
) -> None:
    result = evaluate(snapshot(evidence, definition=EFFECT_DEFINITION))
    assert result.verification_row == "G-8"
    assert result.attempts[0].assessment.outcome is outcome


def test_c8_declared_applied_operation_status_verifies_effect_without_freshness() -> None:
    status = record("status", Kind.OPERATION_STATUS, Assertion.APPLIED, earliest=None)
    inp = snapshot(status, definition=EFFECT_DEFINITION, runtime_time=10_000)
    assert evaluate(inp).verification_row == "G-8"
    verified = evaluate(replace(inp, profile=replace(PROFILE, status_applied_means_effect=True)))
    assert verified.verification_row == "G-4"
    assert verified.verification_evidence_ids == ("status",)


def test_g4_effect_on_aborted_operation_cannot_verify_a_separate_application() -> None:
    aborted = replace(RESEND, operation_key="aborted", expires_at=180)
    effect = replace(EFFECT, correlation=Correlation(Link.OPERATION_KEY, "aborted"))
    result = evaluate(
        snapshot(
            APPLIED,
            effect,
            attempts=(ATTEMPT, aborted),
            aborted=frozenset({aborted.attempt_id}),
            definition=EFFECT_DEFINITION,
        )
    )
    assert result.history is WriteHistoryOutcome.CONFIRMED_APPLIED
    assert result.verification_row == "G-7"
    assert result.verification is Verification.INCONCLUSIVE
    assert result.verification_evidence_ids == ("effect",)


def test_g4_names_only_goal_evidence_for_the_confirmed_operation() -> None:
    separate = replace(RESEND, operation_key="aborted", expires_at=180)
    other_operation = replace(
        EFFECT, evidence_id="aborted-effect", correlation=Correlation(Link.OPERATION_KEY, "aborted")
    )
    status = record("status", Kind.OPERATION_STATUS, Assertion.APPLIED)
    result = evaluate(
        snapshot(
            APPLIED,
            EFFECT,
            status,
            other_operation,
            replace(EFFECT, evidence_id="wrong-type", effect_type="device.shutdown"),
            attempts=(ATTEMPT, separate),
            aborted=frozenset({"a2"}),
            definition=EFFECT_DEFINITION,
            profile=replace(PROFILE, status_applied_means_effect=True),
        )
    )
    assert result.verification_row == "G-4"
    assert result.verification_evidence_ids == ("effect", "status")


@pytest.mark.parametrize("link", [Link.REQUEST_BOUND, Link.OPERATION_KEY, Link.RESOURCE_KEY])
def test_c12_other_tenant_records_do_not_correlate(link: Link) -> None:
    kinds = {
        Link.REQUEST_BOUND: (Kind.TARGET_RESPONSE, Assertion.APPLIED),
        Link.OPERATION_KEY: (Kind.OPERATION_STATUS, Assertion.APPLIED),
        Link.RESOURCE_KEY: (Kind.STATE_READ, None),
    }
    kind, assertion = kinds[link]
    evidence = record("other-tenant", kind, assertion, link=link, tenant="tenant-b")
    assert evaluate(snapshot(evidence)) == evaluate(snapshot())


def test_c2_operation_key_echo_is_required_for_operation_key_correlation() -> None:
    no_echo = replace(PROFILE, operation_key_echo=False)
    evidence = record("status", Kind.OPERATION_STATUS, Assertion.APPLIED)
    assert evaluate(snapshot(evidence, profile=no_echo)) == evaluate(snapshot(profile=no_echo))
    assert evaluate(snapshot(APPLIED, profile=no_echo)).attempts[0].row == "AA-3"


def test_c5_delivery_uses_latest_maximal_signals_and_highest_non_aborted_attempt() -> None:
    queued = record("queued", Kind.DELIVERY_SIGNAL, Assertion.QUEUED, earliest=141, latest=150)
    delivered = record(
        "delivered", Kind.DELIVERY_SIGNAL, Assertion.DELIVERED, earliest=150, latest=155
    )
    pending = record("pending", Kind.OPERATION_STATUS, Assertion.PENDING, earliest=156, latest=156)
    abort = replace(RESEND, attempt_id="a3", attempt_number=3, intent_at=190)
    attempts = (abort, ATTEMPT, RESEND)
    inp = snapshot(ACK, queued, delivered, attempts=attempts, aborted=frozenset({"a3"}))
    results = evaluate(inp).attempts
    assert [(item.attempt_id, item.assessment.delivery, item.evidence_ids) for item in results] == [
        ("a1", Delivery.ACKNOWLEDGED, ("ack",)),
        ("a2", Delivery.DELIVERED, ("delivered",)),
        ("a3", Delivery.NOT_SENT, ()),
    ]
    later = evaluate(replace(inp, evidence=(*inp.evidence, pending))).attempts[1]
    assert (later.assessment.delivery, later.evidence_ids) == (Delivery.QUEUED, ("pending",))
    unknown_start = replace(pending, observed=ObservationWindow(None, 156))
    assert evaluate(replace(inp, evidence=(*inp.evidence, unknown_start))).attempts[1] == results[1]


@pytest.mark.parametrize(
    ("evidence", "row", "delivery", "ids"),
    [
        pytest.param((DELIVERED,), "AA-7", Delivery.DELIVERED, ("delivered",), id="key-delivery"),
        pytest.param(
            (DELIVERED, record("status", Kind.OPERATION_STATUS, Assertion.APPLIED)),
            "AA-3",
            Delivery.DELIVERED,
            ("delivered", "status"),
            id="key-applied",
        ),
        pytest.param(
            (replace(CANCELLED, observed=ObservationWindow(139, 139)),),
            "AA-5",
            Delivery.CANCELLED,
            ("cancelled",),
            id="cancellation-after-resend-arrival-bound",
        ),
        pytest.param(
            (replace(CANCELLED, observed=ObservationWindow(138, 138)),),
            "AA-7",
            Delivery.NO_RESPONSE,
            (),
            id="cancellation-at-unsent-resend-arrival-bound",
        ),
        pytest.param(
            (replace(CANCELLED, observed=ObservationWindow(120, 120)),),
            "AA-7",
            Delivery.NO_RESPONSE,
            (),
            id="cancellation-between-intents",
        ),
        pytest.param(
            (replace(APPLIED, correlation=Correlation(Link.REQUEST_BOUND, "a2")),),
            "AA-7",
            Delivery.NO_RESPONSE,
            (),
            id="response-bound-to-unsent",
        ),
    ],
)
def test_c3_c4_c5_with_an_unsent_resend(
    evidence: tuple[EvidenceRecord, ...], row: str, delivery: Delivery, ids: tuple[str, ...]
) -> None:
    inp = snapshot(*evidence, attempts=(RESEND, ATTEMPT), unsent=frozenset({"a2"}))
    result = evaluate(inp)
    sent, unsent = result.attempts
    assert (sent.attempt_id, sent.row, sent.assessment.delivery, sent.evidence_ids) == (
        "a1",
        row,
        delivery,
        ids,
    )
    assert (unsent.attempt_id, unsent.row, unsent.evidence_ids) == ("a2", "AA-0", ())
    assert result.has_unresolved_attempt
    assert result.history is (
        WriteHistoryOutcome.CONFIRMED_APPLIED if row == "AA-3" else WriteHistoryOutcome.UNKNOWN
    )


def test_c5_key_delivery_has_no_recipient_when_only_attempt_is_unsent() -> None:
    inp = snapshot(unsent=frozenset({"a1"}))
    result = evaluate(replace(inp, evidence=(DELIVERED,)))
    assert result == evaluate(inp)
    assert result.attempts[0].row == "AA-0"
    assert result.history is WriteHistoryOutcome.UNKNOWN
    assert result.reference_point == 110


def test_aa6_baseline_must_precede_first_intent_even_if_unsent() -> None:
    inp = snapshot(BEFORE, AFTER, attempts=(ATTEMPT, RESEND), unsent=frozenset({"a1"}))
    assert tuple(attempt.row for attempt in evaluate(inp).attempts) == ("AA-0", "AA-6")
    between_intents = read("between", 110, 110, 2, version=1)
    later_baseline = replace(inp, evidence=(between_intents, AFTER))
    assert tuple(attempt.row for attempt in evaluate(later_baseline).attempts) == ("AA-0", "AA-7")


def test_unsent_intents_count_for_first_dispatch_and_reference_point() -> None:
    inp = snapshot(HOLDS, attempts=(ATTEMPT, RESEND), unsent=frozenset({"a2"}))
    result = evaluate(inp)
    assert result.reference_point == 140
    assert result.verification_row == "G-7"

    # These overlapping reads are between the intents and outside both read sets.
    result = evaluate(
        replace(inp, evidence=(HOLDS, NOT_HOLDS), unsent_attempt_ids=frozenset({"a1"}))
    )
    assert result.verification_row == "G-7"
    assert result.contradictions == ()


EARLY_CONFIRMATION = replace(APPLIED, observed=ObservationWindow(145, 150), received_at=150)
LATE_CONFIRMATION = record(
    "status-applied", Kind.OPERATION_STATUS, Assertion.APPLIED, earliest=185, latest=190
)


def test_reference_uses_first_confirmation_and_allows_g5_after_settle() -> None:
    result = evaluate(snapshot(EARLY_CONFIRMATION, LATE_CONFIRMATION, read("post", 170, 175)))
    assert result.reference_point == 160
    assert result.verification_row == "G-5"


def test_reference_uses_late_confirmation_when_it_is_the_only_one() -> None:
    result = evaluate(snapshot(LATE_CONFIRMATION, read("post", 170, 175)))
    assert result.reference_point == 200
    assert result.verification_row == "G-7"


def test_reference_uses_first_confirmation_by_observation_even_if_ingested_later() -> None:
    in_order = evaluate(snapshot(EARLY_CONFIRMATION, LATE_CONFIRMATION))
    late_ingestion = replace(EARLY_CONFIRMATION, received_at=195)
    out_of_order = evaluate(snapshot(LATE_CONFIRMATION, late_ingestion))
    assert in_order.reference_point == out_of_order.reference_point == 160


def test_reference_uses_latest_of_the_operations_first_confirmations() -> None:
    second = replace(RESEND, operation_key="second", expires_at=180)
    second_early = record(
        "second-response",
        Kind.TARGET_RESPONSE,
        Assertion.APPLIED,
        value=second.attempt_id,
        earliest=175,
        latest=180,
    )
    second_late = record(
        "second-status",
        Kind.OPERATION_STATUS,
        Assertion.APPLIED,
        value=second.operation_key,
        earliest=185,
        latest=195,
    )
    result = evaluate(
        snapshot(
            EARLY_CONFIRMATION,
            second_early,
            LATE_CONFIRMATION,
            second_late,
            attempts=(ATTEMPT, second),
        )
    )
    assert result.reference_point == 190


def test_reference_includes_aborted_intent_after_first_confirmation() -> None:
    aborted = replace(RESEND, operation_key="aborted", intent_at=175, expires_at=225)
    result = evaluate(
        snapshot(
            EARLY_CONFIRMATION,
            LATE_CONFIRMATION,
            attempts=(ATTEMPT, aborted),
            aborted=frozenset({aborted.attempt_id}),
        )
    )
    assert result.attempts[1].row == "AA-1"
    assert result.reference_point == 185


def test_reference_uses_first_confirmation_of_a_conflicting_aa2_operation() -> None:
    result = evaluate(snapshot(EARLY_CONFIRMATION, REJECTED, LATE_CONFIRMATION))
    assert result.attempts[0].row == "AA-2"
    assert result.reference_point == 160


def test_reference_uses_aborted_intents_and_conflicting_applied_observations() -> None:
    separate = replace(RESEND, operation_key="separate", intent_at=165, expires_at=215)
    report = record(
        "separate-applied",
        Kind.TARGET_RESPONSE,
        Assertion.APPLIED,
        value=separate.attempt_id,
        earliest=175,
        latest=175,
    )
    aborted = replace(
        separate,
        attempt_id="a3",
        attempt_number=3,
        operation_key="aborted",
        intent_at=182,
        expires_at=232,
    )
    late_conflicted = replace(APPLIED, observed=ObservationWindow(184, 184), received_at=184)
    inp = snapshot(
        late_conflicted,
        REJECTED,
        report,
        read("post", 192, 192),
        runtime_time=200,
        attempts=(aborted, ATTEMPT, separate),
        aborted=frozenset({"a3"}),
    )
    result = evaluate(inp)
    assert result.reference_point == 194
    assert result.history is WriteHistoryOutcome.CONFIRMED_APPLIED
    assert result.has_unresolved_attempt
    assert result.has_conflicting_attempt
    assert result.verification_row == "G-7"
    without_conflict_record = replace(inp, evidence=(REJECTED, report, read("post", 192, 192)))
    assert evaluate(without_conflict_record).reference_point == 192
    assert evaluate(without_conflict_record).verification_row == "G-5"


@pytest.mark.parametrize("aborted", [True, False])
def test_reference_excludes_an_application_linked_to_only_aborted_or_unsent_attempts(
    aborted: bool,
) -> None:
    separate = replace(RESEND, operation_key="unsent", expires_at=180)
    effect = replace(EFFECT, correlation=Correlation(Link.OPERATION_KEY, separate.operation_key))
    ids = frozenset({separate.attempt_id})
    result = evaluate(
        snapshot(
            effect,
            attempts=(ATTEMPT, separate),
            aborted=ids if aborted else frozenset(),
            unsent=frozenset() if aborted else ids,
        )
    )
    assert result.reference_point == 140


def test_c3_request_bound_application_covers_the_whole_operation() -> None:
    result = evaluate(snapshot(APPLIED, attempts=(ATTEMPT, RESEND)))
    assert [attempt.row for attempt in result.attempts] == ["AA-3", "AA-3"]
    assert [attempt.evidence_ids for attempt in result.attempts] == [("applied",), ("applied",)]


class InputChanges(TypedDict, total=False):
    profile: TargetProfile
    attempts: tuple[AttemptRecord, ...]
    definition: ActionDefinition
    aborted_attempt_ids: frozenset[str]
    unsent_attempt_ids: frozenset[str]
    recorded: RecordedConclusions
    evidence: tuple[EvidenceRecord, ...]
    payload: CanonicalValue
    runtime_time: int


@pytest.mark.parametrize(
    ("changes", "rule"),
    [
        ({"profile": replace(PROFILE, version=2)}, "AC-5"),
        (
            {
                "profile": replace(
                    PROFILE, capabilities=PROFILE.capabilities - {Capability.COMMAND_EXPIRY}
                )
            },
            "AC-61",
        ),
        (
            {
                "definition": replace(
                    DEFINITION,
                    goal=replace(STATE_GOAL, pairs=(GoalPair("", PayloadSource("/missing")),)),
                )
            },
            "§3.1",
        ),
        ({"payload": canonical_object(())}, "AC-30"),
        ({"runtime_time": 99}, "§6.2"),
        ({"attempts": (replace(ATTEMPT, action_id="wrong"),)}, "§5.1"),
        ({"attempts": (ATTEMPT, replace(RESEND, attempt_id="a1"))}, "§5.1"),
        ({"attempts": (ATTEMPT, replace(RESEND, attempt_number=1))}, "§5.1"),
        ({"attempts": (ATTEMPT, replace(RESEND, expires_at=180))}, "§5.1"),
        ({"attempts": (ATTEMPT, replace(RESEND, target_request_hash=HASH[:-1] + "1"))}, "§5.1"),
        ({"attempts": (replace(ATTEMPT, expires_at=None),)}, "AC-46"),
        ({"attempts": (replace(ATTEMPT, expires_at=151),)}, "AC-46"),
        ({"definition": replace(DEFINITION, command_expiry_ms=None)}, "AC-46"),
        ({"aborted_attempt_ids": frozenset({"other"})}, "§7.3"),
        (
            {
                "recorded": RecordedConclusions(
                    (RecordedNotApplied("other", Delivery.EXPIRED),), frozenset(), False
                )
            },
            "§7.3",
        ),
        (
            {
                "aborted_attempt_ids": frozenset({"a1"}),
                "recorded": RecordedConclusions(
                    (RecordedNotApplied("a1", Delivery.EXPIRED),), frozenset(), False
                ),
            },
            "§7.3",
        ),
        ({"unsent_attempt_ids": frozenset({"other"})}, "§5.1"),
        (
            {
                "aborted_attempt_ids": frozenset({"a1"}),
                "unsent_attempt_ids": frozenset({"a1"}),
            },
            "§5.1",
        ),
        (
            {
                "unsent_attempt_ids": frozenset({"a1"}),
                "recorded": RecordedConclusions(
                    (RecordedNotApplied("a1", Delivery.EXPIRED),), frozenset(), False
                ),
            },
            "§5.1",
        ),
        ({"evidence": (APPLIED, APPLIED)}, "§2"),
        ({"recorded": RecordedConclusions((), frozenset({"other"}), False)}, "§7.3"),
        (
            {
                "recorded": RecordedConclusions((), frozenset({"a1"}), False),
                "aborted_attempt_ids": frozenset({"a1"}),
            },
            "§7.3",
        ),
        (
            {
                "recorded": RecordedConclusions((), frozenset({"a1"}), False),
                "unsent_attempt_ids": frozenset({"a1"}),
            },
            "§7.3",
        ),
    ],
)
def test_invalid_evaluation_inputs_raise_the_clause(changes: InputChanges, rule: str) -> None:
    with pytest.raises(EvaluationError) as error:
        replace(snapshot(), **changes)
    assert error.value.rule == rule


def test_future_evidence_raises_section_61_even_for_advisory_evidence() -> None:
    future = replace(
        APPLIED,
        trust=Trust.ADVISORY,
        advisory_reasons=frozenset({AdvisoryReason.NOT_ADAPTER_INGESTED}),
    )
    with pytest.raises(EvaluationError) as error:
        snapshot(future, runtime_time=159)
    assert error.value.rule == "§6.1"


def test_recorded_conclusions_require_final_delivery_and_unique_attempt_ids() -> None:
    held = RecordedNotApplied("a1", Delivery.CANCELLED)
    with pytest.raises(EvaluationError) as error:
        RecordedNotApplied("a1", Delivery.DELIVERED)
    assert error.value.rule == "§7.3"
    with pytest.raises(EvaluationError) as error:
        RecordedConclusions((held, held), frozenset(), False)
    assert error.value.rule == "§7.3"


def _single_record_expectations(
    evidence: EvidenceRecord, action_kind: ActionKind
) -> tuple[Axes, Verification]:
    unknown = (Delivery.NO_RESPONSE, Outcome.UNKNOWN, Basis.NO_CONCLUSIVE_EVIDENCE)
    if evidence.trust is Trust.ADVISORY:
        return unknown, Verification.NOT_CHECKED
    link = evidence.correlation.kind
    if evidence.kind is Kind.STATE_READ:
        if action_kind is ActionKind.STATE and link is Link.RESOURCE_KEY:
            return unknown, Verification.VERIFIED
        return unknown, Verification.NOT_CHECKED
    if link not in (Link.REQUEST_BOUND, Link.OPERATION_KEY):
        return unknown, Verification.NOT_CHECKED

    assertion = evidence.assertion
    if assertion is Assertion.APPLIED:
        return (
            Delivery.ACKNOWLEDGED,
            Outcome.CONFIRMED_APPLIED,
            Basis.TRUSTED_EVIDENCE,
        ), Verification.NOT_CHECKED
    if assertion is Assertion.EFFECT_OCCURRED:
        return (
            Delivery.ACKNOWLEDGED,
            Outcome.CONFIRMED_APPLIED,
            Basis.TRUSTED_EVIDENCE,
        ), (Verification.VERIFIED if action_kind is ActionKind.EFFECT else Verification.NOT_CHECKED)
    if assertion is Assertion.REJECTED_DEFINITIVE and link is Link.REQUEST_BOUND:
        return (
            Delivery.REJECTED,
            Outcome.CONFIRMED_NOT_APPLIED,
            Basis.TRUSTED_EVIDENCE,
        ), Verification.NOT_CHECKED
    if assertion is Assertion.CANCELLED_FINAL:
        return (
            Delivery.CANCELLED,
            Outcome.CONFIRMED_NOT_APPLIED,
            Basis.TRUSTED_EVIDENCE,
        ), Verification.NOT_CHECKED
    if assertion is Assertion.NEVER_EXECUTED:
        return (
            Delivery.EXPIRED,
            Outcome.CONFIRMED_NOT_APPLIED,
            Basis.TRUSTED_EVIDENCE,
        ), Verification.NOT_CHECKED

    signals = {
        Assertion.ACCEPTED: Delivery.ACKNOWLEDGED,
        Assertion.QUEUED: Delivery.QUEUED,
        Assertion.PENDING: Delivery.QUEUED,
        Assertion.DELIVERED: Delivery.DELIVERED,
    }
    delivery = (
        Delivery.NO_RESPONSE if assertion is None else signals.get(assertion, Delivery.NO_RESPONSE)
    )
    return (delivery, Outcome.UNKNOWN, Basis.NO_CONCLUSIVE_EVIDENCE), Verification.NOT_CHECKED


@pytest.mark.parametrize(
    "definition", [DEFINITION, EFFECT_DEFINITION], ids=["state-362", "effect-362"]
)
def test_finite_single_record_constructor_space(definition: ActionDefinition) -> None:
    accepted = []
    for kind, channel, assertion, trust, link in product(
        Kind, Channel, (*Assertion, None), Trust, Link
    ):
        try:
            evidence = record("case", kind, assertion, channel=channel, trust=trust, link=link)
        except EvidenceRuleError:
            continue
        accepted.append(evidence)

    count = len(accepted)
    assert count == 362
    for evidence in accepted:
        expected_axes, expected_verification = _single_record_expectations(
            evidence, definition.action_kind
        )
        result = evaluate(snapshot(evidence, definition=definition))
        (attempt,) = result.attempts
        assessment = attempt.assessment
        axes = (assessment.delivery, assessment.outcome, assessment.basis)
        case = (
            evidence.kind,
            evidence.source.channel,
            evidence.assertion,
            evidence.trust,
            evidence.correlation.kind,
        )
        assert axes in VALID_AXES, f"{case} in {count} accepted combinations"
        assert (axes, result.verification) == (expected_axes, expected_verification), (
            f"{case} in {count} accepted combinations"
        )
