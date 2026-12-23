"""Pure attempt assessment and goal verification under the evidence contract."""

from __future__ import annotations

from collections.abc import Iterator, Sequence
from dataclasses import dataclass
from itertools import combinations
from typing import assert_never

from .action import (
    MISSING,
    ActionDefinition,
    EffectGoal,
    GoalResult,
    PayloadSource,
    ResourceKey,
    ResourceKeyError,
    StateGoal,
    TargetProfile,
    canonical_resource_key,
    evaluate_goal,
    expiry_deadline_passed,
    goal_verifiable,
    resolve_pointer,
    validate_definition,
)
from .canonical import CanonicalValue, _validate_value
from .declared import (
    ActionKind,
    EvidenceKind,
    TargetCapability,
    _require_collection,
    _require_optional_type,
    _require_type,
    _RuleError,
)
from .evidence import (
    AttemptRecord,
    CorrelationKind,
    EvidenceAssertion,
    EvidenceRecord,
    ObservationWindow,
    TrustLevel,
)
from .outcome import AssessmentBasis, AttemptAssessment, DeliveryStatus, GoalVerification
from .recovery import AttemptOutcome, WriteHistoryOutcome, summarize_write_history


class EvaluationError(_RuleError):
    """Report a violated evidence evaluation rule."""


def is_before(a: ObservationWindow, b: ObservationWindow) -> bool:
    """Return whether A ends strictly before B can start under §6.2."""
    _require_type(a, ObservationWindow, "a")
    _require_type(b, ObservationWindow, "b")
    return b.earliest is not None and a.latest < b.earliest


def is_fresh(window: ObservationWindow, runtime_time: int, max_age_ms: int) -> bool:
    """Use the oldest possible observation time for §6.3 freshness."""
    _require_type(window, ObservationWindow, "window")
    _require_type(runtime_time, int, "runtime_time")
    _require_type(max_age_ms, int, "max_age_ms")
    return window.earliest is not None and runtime_time - window.earliest <= max_age_ms


def latest_reads(reads: Sequence[EvidenceRecord]) -> tuple[EvidenceRecord, ...]:
    """Return the §7.2 maximal observations in evidence ID order."""
    if not isinstance(reads, Sequence):
        raise TypeError("reads must be a sequence of evidence records")
    for read in reads:
        _require_type(read, EvidenceRecord, "reads member")
    latest_start = max(
        (read.observed.earliest for read in reads if read.observed.earliest is not None),
        default=None,
    )
    return tuple(
        sorted(
            (
                read
                for read in reads
                if latest_start is None or read.observed.latest >= latest_start
            ),
            key=lambda read: read.evidence_id,
        )
    )


@dataclass(frozen=True, slots=True)
class RecordedNotApplied:
    """Preserve a previous confirmed non-application for one attempt."""

    attempt_id: str
    delivery: DeliveryStatus

    def __post_init__(self) -> None:
        """Require a delivery value compatible with a recorded conclusion."""
        _require_type(self.attempt_id, str, "attempt_id")
        _require_type(self.delivery, DeliveryStatus, "delivery")
        if self.delivery not in (
            DeliveryStatus.REJECTED,
            DeliveryStatus.CANCELLED,
            DeliveryStatus.EXPIRED,
        ):
            raise EvaluationError("§7.3", "recorded non-application requires final delivery")


@dataclass(frozen=True, slots=True)
class RecordedConclusions:
    """Preserve the sticky conclusions passed forward from earlier evaluations."""

    not_applied: tuple[RecordedNotApplied, ...]
    conflicting_attempt_ids: frozenset[str]
    verification_disputed: bool

    def __post_init__(self) -> None:
        """Require at most one recorded non-application per attempt."""
        _require_collection(self.not_applied, tuple, RecordedNotApplied, "not_applied")
        _require_collection(self.conflicting_attempt_ids, frozenset, str, "conflicting_attempt_ids")
        _require_type(self.verification_disputed, bool, "verification_disputed")
        if len({record.attempt_id for record in self.not_applied}) != len(self.not_applied):
            raise EvaluationError("§7.3", "recorded attempt IDs must be unique")


@dataclass(frozen=True, slots=True)
class EvaluationInput:
    """Supply the action and append-only evidence snapshot at an explicit runtime time."""

    tenant_id: str
    action_id: str
    definition: ActionDefinition
    profile: TargetProfile
    payload: CanonicalValue
    attempts: tuple[AttemptRecord, ...]
    aborted_attempt_ids: frozenset[str]
    unsent_attempt_ids: frozenset[str]
    evidence: tuple[EvidenceRecord, ...]
    recorded: RecordedConclusions
    runtime_time: int

    def __post_init__(self) -> None:
        """Validate the types and relationships required to evaluate this snapshot."""
        _require_type(self.tenant_id, str, "tenant_id")
        _require_type(self.action_id, str, "action_id")
        _require_type(self.definition, ActionDefinition, "definition")
        _require_type(self.profile, TargetProfile, "profile")
        _validate_value(self.payload)
        _require_collection(self.attempts, tuple, AttemptRecord, "attempts")
        _require_collection(self.aborted_attempt_ids, frozenset, str, "aborted_attempt_ids")
        _require_collection(self.unsent_attempt_ids, frozenset, str, "unsent_attempt_ids")
        _require_collection(self.evidence, tuple, EvidenceRecord, "evidence")
        _require_type(self.recorded, RecordedConclusions, "recorded")
        _require_type(self.runtime_time, int, "runtime_time")

        if violations := validate_definition(self.definition, self.profile):
            raise EvaluationError(violations[0], "definition is invalid for the target profile")
        goal = self.definition.goal
        if isinstance(goal, StateGoal):
            for pair in goal.pairs:
                if isinstance(pair.source, PayloadSource) and (
                    resolve_pointer(self.payload, pair.source.payload_path) is MISSING
                ):
                    raise EvaluationError(
                        "§3.1", f"payload is missing {pair.source.payload_path!r}"
                    )
            try:
                canonical_resource_key(self.tenant_id, goal.resource, self.payload, self.profile)
            except ResourceKeyError as error:
                raise EvaluationError(error.rule, error.detail) from error

        attempt_ids = {attempt.attempt_id for attempt in self.attempts}
        attempt_numbers = {attempt.attempt_number for attempt in self.attempts}
        if (
            len(attempt_ids) != len(self.attempts)
            or len(attempt_numbers) != len(self.attempts)
            or any(attempt.action_id != self.action_id for attempt in self.attempts)
        ):
            raise EvaluationError(
                "§5.1", "attempts must have unique IDs and numbers for this action"
            )
        if any(attempt.intent_at > self.runtime_time for attempt in self.attempts):
            raise EvaluationError("§6.2", "dispatch intents must be at or before runtime_time")
        _validate_operations(self.attempts, self.definition.command_expiry_ms)

        recorded_ids = {record.attempt_id for record in self.recorded.not_applied}
        if not self.unsent_attempt_ids <= attempt_ids:
            raise EvaluationError("§5.1", "unsent IDs must refer to valid attempts")
        if self.unsent_attempt_ids & self.aborted_attempt_ids:
            raise EvaluationError("§5.1", "unsent and aborted attempt IDs must be disjoint")
        if self.unsent_attempt_ids & recorded_ids:
            raise EvaluationError("§5.1", "unsent attempts cannot have recorded non-application")
        sent_ids = attempt_ids - self.aborted_attempt_ids - self.unsent_attempt_ids
        if (
            not self.aborted_attempt_ids <= attempt_ids
            or not (recorded_ids | self.recorded.conflicting_attempt_ids) <= sent_ids
        ):
            raise EvaluationError("§7.3", "recorded conclusions must refer to valid attempts")
        if len({record.evidence_id for record in self.evidence}) != len(self.evidence):
            raise EvaluationError("§2", "evidence IDs must be unique")
        if any(record.received_at > self.runtime_time for record in self.evidence):
            raise EvaluationError("§6.1", "evidence must be received at or before runtime_time")


def _validate_operations(attempts: tuple[AttemptRecord, ...], expiry_ms: int | None) -> None:
    first_intents: dict[str, AttemptRecord] = {}
    for attempt in attempts:
        first = first_intents.setdefault(attempt.operation_key, attempt)
        if (attempt.expires_at, attempt.target_request_hash) != (
            first.expires_at,
            first.target_request_hash,
        ):
            raise EvaluationError(
                "§5.1", "operation attempts must use the same deadline and request"
            )
        if attempt.intent_at < first.intent_at:
            first_intents[attempt.operation_key] = attempt
    for first in first_intents.values():
        deadline = None if expiry_ms is None else first.intent_at + expiry_ms
        if first.expires_at != deadline:
            raise EvaluationError(
                "AC-46", "deadline must match the first intent and command expiry"
            )


@dataclass(frozen=True, slots=True)
class AttemptEvaluation:
    """Record the winning assessment row and its evidence for one attempt."""

    attempt_id: str
    assessment: AttemptAssessment
    row: str
    evidence_ids: tuple[str, ...]

    def __post_init__(self) -> None:
        """Require typed assessment and provenance fields."""
        _require_type(self.attempt_id, str, "attempt_id")
        _require_type(self.assessment, AttemptAssessment, "assessment")
        _require_type(self.row, str, "row")
        _require_collection(self.evidence_ids, tuple, str, "evidence_ids")


@dataclass(frozen=True, slots=True)
class EvaluationResult:
    """Return current attempt assessments, history, verification, and contradictions."""

    attempts: tuple[AttemptEvaluation, ...]
    history: WriteHistoryOutcome
    has_unresolved_attempt: bool
    has_conflicting_attempt: bool
    reference_point: int | None
    verification: GoalVerification
    verification_row: str
    verification_evidence_ids: tuple[str, ...]
    contradictions: tuple[str, ...]

    def __post_init__(self) -> None:
        """Require typed history, verification, and provenance fields."""
        _require_collection(self.attempts, tuple, AttemptEvaluation, "attempts")
        _require_type(self.history, WriteHistoryOutcome, "history")
        _require_type(self.has_unresolved_attempt, bool, "has_unresolved_attempt")
        _require_type(self.has_conflicting_attempt, bool, "has_conflicting_attempt")
        _require_optional_type(self.reference_point, int, "reference_point")
        _require_type(self.verification, GoalVerification, "verification")
        _require_type(self.verification_row, str, "verification_row")
        _require_collection(self.verification_evidence_ids, tuple, str, "verification_evidence_ids")
        _require_collection(self.contradictions, tuple, str, "contradictions")


def _distinct_trusted_records(inp: EvaluationInput) -> Iterator[EvidenceRecord]:
    seen_events: set[tuple[str, str]] = set()
    eligible = (
        record
        for record in inp.evidence
        if record.trust is TrustLevel.TRUSTED and record.tenant_id == inp.tenant_id
    )
    for record in eligible:
        if record.source_event_id is not None:
            event_key = (record.source.source_id, record.source_event_id)
            if event_key in seen_events:
                continue
            seen_events.add(event_key)
        yield record


def _operation_link(
    record: EvidenceRecord, attempts: dict[str, AttemptRecord], operation_key_echo: bool
) -> str | None:
    correlation = record.correlation
    match correlation.kind:
        case CorrelationKind.REQUEST_BOUND:
            if isinstance(correlation.value, str) and correlation.value in attempts:
                return attempts[correlation.value].operation_key
            return None
        case CorrelationKind.OPERATION_KEY:
            return (
                correlation.value
                if operation_key_echo and isinstance(correlation.value, str)
                else None
            )
        case CorrelationKind.RESOURCE_KEY | CorrelationKind.NONE:
            return None
        case _:
            assert_never(correlation.kind)


def _correlate(
    inp: EvaluationInput, attempts: dict[str, AttemptRecord], operations: set[str]
) -> tuple[dict[str, list[EvidenceRecord]], list[EvidenceRecord]]:
    goal = inp.definition.goal
    goal_key: ResourceKey | None = None
    if isinstance(goal, StateGoal):
        goal_key = canonical_resource_key(inp.tenant_id, goal.resource, inp.payload, inp.profile)

    linked: dict[str, list[EvidenceRecord]] = {key: [] for key in operations}
    reads: list[EvidenceRecord] = []
    for record in _distinct_trusted_records(inp):
        if record.kind is EvidenceKind.STATE_READ:
            if (
                record.correlation.kind is CorrelationKind.RESOURCE_KEY
                and record.correlation.value == goal_key
            ):
                reads.append(record)
            continue
        operation_key = _operation_link(record, attempts, inp.profile.operation_key_echo)
        if operation_key is not None and operation_key in linked:
            linked[operation_key].append(record)
    return linked, reads


def _is_effect_event(record: EvidenceRecord, goal: StateGoal | EffectGoal) -> bool:
    return (
        record.assertion is EvidenceAssertion.EFFECT_OCCURRED
        and isinstance(goal, EffectGoal)
        and record.effect_type == goal.effect_type
    )


def _starts_after(record: EvidenceRecord, instant: int) -> bool:
    earliest = record.observed.earliest
    return earliest is not None and earliest > instant


def _unchanged_versions(
    reads: Sequence[EvidenceRecord], profile: TargetProfile, first_intent: int, deadline: int
) -> set[str]:
    versioned_sources = {source.source_id for source in profile.sources if source.state_versioned}
    baselines: dict[tuple[str, int], set[str]] = {}
    later_reads: dict[tuple[str, int], set[str]] = {}
    for read in reads:
        if read.state_version is None or read.source.source_id not in versioned_sources:
            continue
        key = (read.source.source_id, read.state_version)
        if read.observed.latest < first_intent:
            baselines.setdefault(key, set()).add(read.evidence_id)
        if _starts_after(read, deadline):
            later_reads.setdefault(key, set()).add(read.evidence_id)
    return {
        evidence_id
        for key in baselines.keys() & later_reads.keys()
        for evidence_id in baselines[key] | later_reads[key]
    }


def _expiry_evidence(
    inp: EvaluationInput,
    attempts: Sequence[AttemptRecord],
    linked: Sequence[EvidenceRecord],
    reads: Sequence[EvidenceRecord],
    latest_possible_arrival: int,
) -> set[str]:
    expires_at = attempts[0].expires_at
    skew = inp.profile.max_clock_skew_ms
    capabilities = inp.profile.capabilities
    if (
        expires_at is None
        or TargetCapability.COMMAND_EXPIRY not in capabilities
        or not expiry_deadline_passed(inp.runtime_time, expires_at, skew)
    ):
        return set()

    deadline = expires_at + skew
    evidence_ids = {
        record.evidence_id
        for record in linked
        if TargetCapability.OPERATION_STATUS_QUERY in capabilities
        and record.assertion is EvidenceAssertion.NEVER_EXECUTED
        and _starts_after(record, max(deadline, latest_possible_arrival))
    }
    if inp.definition.action_kind is ActionKind.STATE and inp.definition.write_bumps_state_version:
        first_intent = min(attempt.intent_at for attempt in attempts)
        evidence_ids.update(_unchanged_versions(reads, inp.profile, first_intent, deadline))
    return evidence_ids


def _delivery_status(assertion: EvidenceAssertion | None) -> DeliveryStatus | None:
    # The evidence constructor limits each assertion to its allowed kinds.
    match assertion:
        case EvidenceAssertion.ACCEPTED:
            return DeliveryStatus.ACKNOWLEDGED
        case EvidenceAssertion.QUEUED | EvidenceAssertion.PENDING:
            return DeliveryStatus.QUEUED
        case EvidenceAssertion.DELIVERED:
            return DeliveryStatus.DELIVERED
        case (
            EvidenceAssertion.APPLIED
            | EvidenceAssertion.REJECTED_DEFINITIVE
            | EvidenceAssertion.REJECTED_OTHER
            | EvidenceAssertion.NO_USABLE_RESPONSE
            | EvidenceAssertion.EXPIRED
            | EvidenceAssertion.CANCELLED_FINAL
            | EvidenceAssertion.NEVER_EXECUTED
            | EvidenceAssertion.NOT_FOUND
            | EvidenceAssertion.EFFECT_OCCURRED
            | None
        ):
            return None
        case _:
            assert_never(assertion)


def _delivery(
    attempt_id: str, latest_sent: str | None, linked: Sequence[EvidenceRecord]
) -> tuple[DeliveryStatus, set[str]]:
    signals = {
        record.evidence_id: status
        for record in linked
        if (
            record.correlation.value == attempt_id
            if record.correlation.kind is CorrelationKind.REQUEST_BOUND
            else attempt_id == latest_sent
        )
        and (status := _delivery_status(record.assertion)) is not None
    }
    latest = latest_reads([record for record in linked if record.evidence_id in signals])
    for status in (DeliveryStatus.DELIVERED, DeliveryStatus.QUEUED, DeliveryStatus.ACKNOWLEDGED):
        ids = {record.evidence_id for record in latest if signals[record.evidence_id] is status}
        if ids:
            return status, ids
    return DeliveryStatus.NO_RESPONSE, set()


def _assessment(
    attempt_id: str,
    row: str,
    delivery: DeliveryStatus,
    outcome: AttemptOutcome,
    basis: AssessmentBasis,
    evidence_ids: set[str],
) -> AttemptEvaluation:
    return AttemptEvaluation(
        attempt_id, AttemptAssessment(delivery, outcome, basis), row, tuple(sorted(evidence_ids))
    )


def _assess_dispatched(
    attempt_id: str,
    delivery: DeliveryStatus,
    signal_ids: set[str],
    applied_ids: set[str],
    not_applied: tuple[tuple[str, DeliveryStatus, set[str]], ...],
    recorded_delivery: DeliveryStatus | None,
    conflict_recorded: bool,
) -> tuple[AttemptEvaluation, set[str]]:
    current_conflict = bool(applied_ids) and (bool(not_applied) or recorded_delivery is not None)
    if conflict_recorded or current_conflict:
        # The recorded conclusion can decide the row without current conflict witnesses.
        conflict_ids: set[str] = set()
        if current_conflict:
            conflict_ids.update(applied_ids, signal_ids)
            for _, _, ids in not_applied:
                conflict_ids.update(ids)
        return _assessment(
            attempt_id,
            "AA-2",
            delivery,
            AttemptOutcome.UNKNOWN,
            AssessmentBasis.CONFLICTING_EVIDENCE,
            conflict_ids | signal_ids,
        ), conflict_ids
    if applied_ids:
        if delivery is DeliveryStatus.NO_RESPONSE:
            delivery = DeliveryStatus.ACKNOWLEDGED
        return _assessment(
            attempt_id,
            "AA-3",
            delivery,
            AttemptOutcome.CONFIRMED_APPLIED,
            AssessmentBasis.TRUSTED_EVIDENCE,
            applied_ids | signal_ids,
        ), set()
    if not_applied:
        row, delivery, ids = not_applied[0]
        return _assessment(
            attempt_id,
            row,
            delivery,
            AttemptOutcome.CONFIRMED_NOT_APPLIED,
            AssessmentBasis.TRUSTED_EVIDENCE,
            ids,
        ), set()
    if recorded_delivery is not None:
        return _assessment(
            attempt_id,
            "AA-RECORDED",
            recorded_delivery,
            AttemptOutcome.CONFIRMED_NOT_APPLIED,
            AssessmentBasis.TRUSTED_EVIDENCE,
            set(),
        ), set()
    return _assessment(
        attempt_id,
        "AA-7",
        delivery,
        AttemptOutcome.UNKNOWN,
        AssessmentBasis.NO_CONCLUSIVE_EVIDENCE,
        signal_ids,
    ), set()


def _assess_operation(
    inp: EvaluationInput,
    attempts: Sequence[AttemptRecord],
    linked: Sequence[EvidenceRecord],
    reads: Sequence[EvidenceRecord],
    recorded: dict[str, DeliveryStatus],
) -> tuple[list[AttemptEvaluation], int | None, set[str]]:
    latest_sent = next(
        (
            attempt.attempt_id
            for attempt in reversed(attempts)
            if attempt.attempt_id not in inp.aborted_attempt_ids
            and attempt.attempt_id not in inp.unsent_attempt_ids
        ),
        None,
    )
    latest_intent = max(attempt.intent_at for attempt in attempts)
    latest_possible_arrival = (
        latest_intent + inp.definition.max_dispatch_latency_ms + inp.profile.max_clock_skew_ms
    )
    capabilities = inp.profile.capabilities
    applied = [
        record
        for record in linked
        if record.assertion in (EvidenceAssertion.APPLIED, EvidenceAssertion.EFFECT_OCCURRED)
    ]
    applied_ids = {record.evidence_id for record in applied}
    cancellation_ids = {
        record.evidence_id
        for record in linked
        if TargetCapability.TARGET_CANCELLATION in capabilities
        and record.assertion is EvidenceAssertion.CANCELLED_FINAL
        and record.correlation.kind is CorrelationKind.OPERATION_KEY
        and _starts_after(record, latest_possible_arrival)
    }
    expiry_ids = _expiry_evidence(inp, attempts, linked, reads, latest_possible_arrival)
    assessments = []
    conflict_ids: set[str] = set()
    for attempt in attempts:
        attempt_id = attempt.attempt_id
        if attempt_id in inp.unsent_attempt_ids:
            assessments.append(
                _assessment(
                    attempt_id,
                    "AA-0",
                    DeliveryStatus.NO_RESPONSE,
                    AttemptOutcome.UNKNOWN,
                    AssessmentBasis.NO_CONCLUSIVE_EVIDENCE,
                    set(),
                )
            )
            continue
        if attempt_id in inp.aborted_attempt_ids:
            assessments.append(
                _assessment(
                    attempt_id,
                    "AA-1",
                    DeliveryStatus.NOT_SENT,
                    AttemptOutcome.NOT_DISPATCHED,
                    AssessmentBasis.DISPATCH_GUARD,
                    set(),
                )
            )
            continue

        rejection_ids = {
            record.evidence_id
            for record in linked
            if TargetCapability.DEFINITIVE_REJECTION in capabilities
            and record.assertion is EvidenceAssertion.REJECTED_DEFINITIVE
            and record.correlation.kind is CorrelationKind.REQUEST_BOUND
            and record.correlation.value == attempt_id
        }
        not_applied = tuple(
            (row, status, ids)
            for row, status, ids in (
                ("AA-4", DeliveryStatus.REJECTED, rejection_ids),
                ("AA-5", DeliveryStatus.CANCELLED, cancellation_ids),
                ("AA-6", DeliveryStatus.EXPIRED, expiry_ids),
            )
            if ids
        )
        delivery, signal_ids = _delivery(attempt_id, latest_sent, linked)
        assessment, witnesses = _assess_dispatched(
            attempt_id,
            delivery,
            signal_ids,
            applied_ids,
            not_applied,
            recorded.get(attempt_id),
            attempt_id in inp.recorded.conflicting_attempt_ids,
        )
        assessments.append(assessment)
        conflict_ids.update(witnesses)

    confirmation_time = (
        None
        if latest_sent is None
        else min((record.observed.latest for record in applied), default=None)
    )
    return assessments, confirmation_time, conflict_ids


def _read_results(
    inp: EvaluationInput,
    goal: StateGoal,
    reads: list[EvidenceRecord],
    first_dispatch: int | None,
    reference_point: int | None,
) -> tuple[dict[str, GoalResult], list[EvidenceRecord], list[EvidenceRecord]]:
    results: dict[str, GoalResult] = {}
    pre_dispatch = []
    post_reference = []
    for read in reads:
        if not is_fresh(read.observed, inp.runtime_time, inp.definition.max_evidence_age_ms):
            continue
        if first_dispatch is None or read.observed.latest < first_dispatch:
            pre_dispatch.append(read)
        elif (
            reference_point is not None
            and read.observed.earliest is not None
            and read.observed.earliest >= reference_point
        ):
            post_reference.append(read)
        else:
            continue
        state = read.state
        if state is MISSING:
            raise EvaluationError("§4.1", "a state read must carry state")
        results[read.evidence_id] = evaluate_goal(goal, inp.payload, state)
    return results, pre_dispatch, post_reference


def _conflicting_read_ids(reads: list[EvidenceRecord], results: dict[str, GoalResult]) -> set[str]:
    return {
        evidence_id
        for a, b in combinations(reads, 2)
        if {results[a.evidence_id], results[b.evidence_id]}
        == {GoalResult.GOAL_HOLDS, GoalResult.GOAL_NOT_HOLDS}
        and not is_before(a.observed, b.observed)
        and not is_before(b.observed, a.observed)
        for evidence_id in (a.evidence_id, b.evidence_id)
    }


def _verification(
    inp: EvaluationInput,
    history: WriteHistoryOutcome,
    has_conflict: bool,
    has_read_conflict: bool,
    latest_results: set[GoalResult],
    has_goal_evidence: bool,
    has_confirmed_effect: bool,
) -> tuple[GoalVerification, str]:
    dispatched = history is not WriteHistoryOutcome.NO_WRITE_DISPATCHED
    state_action = inp.definition.action_kind is ActionKind.STATE
    if not goal_verifiable(inp.definition, inp.profile):
        return GoalVerification.UNVERIFIABLE, "G-1"
    if (
        has_read_conflict
        or (not state_action and has_conflict)
        or inp.recorded.verification_disputed
    ):
        return GoalVerification.DISPUTED, "G-2"
    if not dispatched and state_action and latest_results == {GoalResult.GOAL_HOLDS}:
        return GoalVerification.ALREADY_SATISFIED, "G-3"
    if has_confirmed_effect:
        return GoalVerification.VERIFIED, "G-4"
    if dispatched and state_action:
        if latest_results == {GoalResult.GOAL_HOLDS}:
            return GoalVerification.VERIFIED, "G-5"
        if latest_results == {GoalResult.GOAL_NOT_HOLDS}:
            return GoalVerification.NOT_SATISFIED, "G-6"
    if dispatched and has_goal_evidence:
        return GoalVerification.INCONCLUSIVE, "G-7"
    return GoalVerification.NOT_CHECKED, "G-8"


def evaluate(inp: EvaluationInput) -> EvaluationResult:
    """Evaluate the attempt and goal rows over a validated evidence snapshot."""
    _require_type(inp, EvaluationInput, "inp")
    attempts = sorted(inp.attempts, key=lambda attempt: attempt.attempt_number)
    by_operation: dict[str, list[AttemptRecord]] = {}
    for attempt in attempts:
        by_operation.setdefault(attempt.operation_key, []).append(attempt)
    # Unsent attempts have an intent but no exchange that can bind a response.
    request_attempts = {
        attempt.attempt_id: attempt
        for attempt in attempts
        if attempt.attempt_id not in inp.unsent_attempt_ids
    }
    linked, reads = _correlate(inp, request_attempts, set(by_operation))
    recorded = {record.attempt_id: record.delivery for record in inp.recorded.not_applied}
    assessed: dict[str, AttemptEvaluation] = {}
    confirmed_operations: set[str] = set()
    attempt_conflict_ids: set[str] = set()
    reference_times = [attempt.intent_at for attempt in attempts]
    for key, operation in by_operation.items():
        assessments, confirmation_time, witnesses = _assess_operation(
            inp, operation, linked[key], reads, recorded
        )
        assessed.update((item.attempt_id, item) for item in assessments)
        attempt_conflict_ids.update(witnesses)
        if any(item.assessment.outcome is AttemptOutcome.CONFIRMED_APPLIED for item in assessments):
            confirmed_operations.add(key)
        if confirmation_time is not None:
            reference_times.append(confirmation_time)

    ordered = tuple(assessed[attempt.attempt_id] for attempt in attempts)
    outcomes = [item.assessment.outcome for item in ordered]
    history = summarize_write_history(outcomes)
    has_conflict = any(
        item.assessment.basis is AssessmentBasis.CONFLICTING_EVIDENCE for item in ordered
    )
    first_dispatch = min(
        (
            attempt.intent_at
            for attempt in attempts
            if attempt.attempt_id not in inp.aborted_attempt_ids
        ),
        default=None,
    )
    reference_point = (
        None if first_dispatch is None else max(reference_times) + inp.definition.settle_ms
    )

    read_conflict_ids: set[str] = set()
    confirmed_effect_ids: set[str] = set()
    latest: tuple[EvidenceRecord, ...] = ()
    latest_results: set[GoalResult] = set()
    goal = inp.definition.goal
    if isinstance(goal, StateGoal):
        goal_evidence_ids = {read.evidence_id for read in reads}
        results, pre_dispatch, post_reference = _read_results(
            inp, goal, reads, first_dispatch, reference_point
        )
        read_conflict_ids = _conflicting_read_ids(pre_dispatch, results) | _conflicting_read_ids(
            post_reference, results
        )
        latest = latest_reads(pre_dispatch if first_dispatch is None else post_reference)
        latest_results = {results[read.evidence_id] for read in latest}
    else:
        goal_evidence_ids = set()
        for key, records in linked.items():
            ids = {
                record.evidence_id
                for record in records
                if _is_effect_event(record, goal)
                or (
                    record.kind is EvidenceKind.OPERATION_STATUS
                    and record.assertion is EvidenceAssertion.APPLIED
                    and inp.profile.status_applied_means_effect
                )
            }
            goal_evidence_ids.update(ids)
            if key in confirmed_operations:
                confirmed_effect_ids.update(ids)
    verification, verification_row = _verification(
        inp,
        history,
        has_conflict,
        bool(read_conflict_ids),
        latest_results,
        bool(goal_evidence_ids),
        bool(confirmed_effect_ids),
    )
    match verification_row:
        case "G-2":
            verification_ids = (
                read_conflict_ids if isinstance(goal, StateGoal) else attempt_conflict_ids
            )
        case "G-3" | "G-5" | "G-6":
            verification_ids = {read.evidence_id for read in latest}
        case "G-4":
            verification_ids = confirmed_effect_ids
        case "G-7":
            verification_ids = goal_evidence_ids
        case _:
            verification_ids = set()
    contradictions = tuple(
        code
        for code, present in (("X-1", has_conflict), ("X-2", bool(read_conflict_ids)))
        if present
    )
    return EvaluationResult(
        ordered,
        history,
        AttemptOutcome.UNKNOWN in outcomes,
        has_conflict,
        reference_point,
        verification,
        verification_row,
        tuple(sorted(verification_ids)),
        contradictions,
    )
