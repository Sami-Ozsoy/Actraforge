"""Pure action transitions and observation-only lifecycle events."""

from dataclasses import dataclass, field, replace
from enum import StrEnum
from typing import assert_never

from .action import (
    ActionDefinition,
    TargetProfile,
    definition_hash,
    goal_verifiable,
    idempotency_window,
    operation_expires_at,
    payload_hash,
    profile_hash,
)
from .canonical import CanonicalValue, _validate_value, canonical_text, is_v1_hash
from .declared import (
    ActionKind,
    _require_collection,
    _require_optional_type,
    _require_type,
    _RuleError,
)
from .evaluation import (
    EvaluationError,
    EvaluationInput,
    EvaluationResult,
    RecordedConclusions,
    RecordedNotApplied,
    evaluate,
)
from .evidence import AttemptRecord, EvidenceRecord
from .outcome import (
    ActionAxes,
    ActionResolution,
    AssessmentBasis,
    AttemptAssessment,
    Cancellation,
    DeliveryStatus,
    GoalVerification,
    OperatorAttestation,
    PreDispatchRejection,
    attestation_accepted,
    derive_resolution,
    is_terminal,
    write_permitted,
)
from .principal import Principal, PrincipalKind
from .recovery import (
    AttemptOutcome,
    DecisionKind,
    IdempotencyWindow,
    ReasonCode,
    RecoveryContext,
    RecoveryDecision,
    RetrySafety,
    WriteHistoryOutcome,
    decide_after_attempt,
    summarize_write_history,
)


class Lifecycle(StrEnum):
    """Track orchestration from admission to final closure."""

    PENDING = "PENDING"
    START_REQUESTED = "START_REQUESTED"
    RUNNING = "RUNNING"
    REVIEW = "REVIEW"
    CLOSED = "CLOSED"


class ReservationState(StrEnum):
    """Track resource coordination independently of the outcome."""

    RESERVED = "RESERVED"
    QUARANTINED = "QUARANTINED"
    RELEASED = "RELEASED"


class SendState(StrEnum):
    """Distinguish durable intent, possible send and proven abort."""

    INTENT = "INTENT"
    SENDING = "SENDING"
    ABORTED = "ABORTED"


class ReleaseKind(StrEnum):
    """Describe how a transition released the reservation."""

    PLAIN = "PLAIN"
    RISK = "RISK"
    NONE = "NONE"


class ReviewReason(StrEnum):
    """Explain why supervision or an operator requested review."""

    RUN_LOST = "RUN_LOST"
    START_FAILED = "START_FAILED"
    OPERATOR_REQUESTED = "OPERATOR_REQUESTED"


class RejectionReason(StrEnum):
    """Identify the application check that denied a write."""

    AUTHORIZATION_DENIED = "AUTHORIZATION_DENIED"
    DELEGATION_INVALID = "DELEGATION_INVALID"
    POLICY_DENIED = "POLICY_DENIED"
    APPROVAL_DENIED = "APPROVAL_DENIED"
    APPROVAL_EXPIRED = "APPROVAL_EXPIRED"


class RefusalCode(StrEnum):
    """Identify the first guard that refused a command."""

    DEFINITION_MISMATCH = "DEFINITION_MISMATCH"
    LIFECYCLE_NOT_ALLOWED = "LIFECYCLE_NOT_ALLOWED"
    INVALID_COMMAND = "INVALID_COMMAND"
    TENANT_MISMATCH = "TENANT_MISMATCH"
    NOT_AN_OPERATOR = "NOT_AN_OPERATOR"
    REASON_REQUIRED = "REASON_REQUIRED"
    CLAIM_HELD_BY_OTHER_RUN = "CLAIM_HELD_BY_OTHER_RUN"
    CLAIM_TOKEN_MISMATCH = "CLAIM_TOKEN_MISMATCH"
    EVIDENCE_SNAPSHOT_STALE = "EVIDENCE_SNAPSHOT_STALE"
    RESERVATION_RELEASED = "RESERVATION_RELEASED"
    RESERVATION_NOT_QUARANTINED = "RESERVATION_NOT_QUARANTINED"
    CANCELLATION_REQUESTED = "CANCELLATION_REQUESTED"
    REJECTION_RECORDED = "REJECTION_RECORDED"
    EVALUATION_INPUT_INVALID = "EVALUATION_INPUT_INVALID"
    EVALUATION_NOT_CURRENT = "EVALUATION_NOT_CURRENT"
    EVALUATION_MISMATCH = "EVALUATION_MISMATCH"
    STICKY_CONCLUSION_DROPPED = "STICKY_CONCLUSION_DROPPED"
    WRITE_NOT_PERMITTED = "WRITE_NOT_PERMITTED"
    ATTEMPT_MISMATCH = "ATTEMPT_MISMATCH"
    CLOCK_REGRESSION = "CLOCK_REGRESSION"
    INTENT_OUTSTANDING = "INTENT_OUTSTANDING"
    OPERATION_KEY_REUSED = "OPERATION_KEY_REUSED"
    RETRY_MUST_REUSE_OPERATION = "RETRY_MUST_REUSE_OPERATION"
    SEND_STATE_CONFLICT = "SEND_STATE_CONFLICT"
    SEND_CUTOFF_PASSED = "SEND_CUTOFF_PASSED"
    REVIEW_REASON_NOT_ALLOWED = "REVIEW_REASON_NOT_ALLOWED"
    RESOLUTION_NOT_TERMINAL = "RESOLUTION_NOT_TERMINAL"
    RESOLUTION_TERMINAL = "RESOLUTION_TERMINAL"
    RESULT_STATE_INVALID = "RESULT_STATE_INVALID"


class NoChangeCode(StrEnum):
    """Explain why a command produced no transition."""

    LOOKUP_ONLY = "LOOKUP_ONLY"
    ALREADY_START_REQUESTED = "ALREADY_START_REQUESTED"
    CLAIM_ALREADY_HELD = "CLAIM_ALREADY_HELD"
    EVALUATION_UNCHANGED = "EVALUATION_UNCHANGED"
    CANCELLATION_ALREADY_REQUESTED = "CANCELLATION_ALREADY_REQUESTED"
    ALREADY_IN_REVIEW = "ALREADY_IN_REVIEW"


class EventType(StrEnum):
    """Name an observed admission or applied transition."""

    ACTION_ADMITTED = "ACTION_ADMITTED"
    START_REQUESTED = "START_REQUESTED"
    RUN_CLAIMED = "RUN_CLAIMED"
    EVALUATION_RECORDED = "EVALUATION_RECORDED"
    LATE_EVALUATION_RECORDED = "LATE_EVALUATION_RECORDED"
    DISPATCH_INTENT_RECORDED = "DISPATCH_INTENT_RECORDED"
    SEND_STARTED = "SEND_STARTED"
    SEND_ABORTED = "SEND_ABORTED"
    REJECTION_RECORDED = "REJECTION_RECORDED"
    CANCELLATION_REQUESTED = "CANCELLATION_REQUESTED"
    RESERVATION_RISK_RELEASED = "RESERVATION_RISK_RELEASED"
    MOVED_TO_REVIEW = "MOVED_TO_REVIEW"
    ACTION_SEALED = "ACTION_SEALED"
    ATTESTATION_ACCEPTED = "ATTESTATION_ACCEPTED"


class StateMachineError(_RuleError):
    """Report a violated state machine construction rule."""


_UNSENT = AttemptAssessment(
    DeliveryStatus.NO_RESPONSE, AttemptOutcome.UNKNOWN, AssessmentBasis.NO_CONCLUSIVE_EVIDENCE
)
_ABORTED = AttemptAssessment(
    DeliveryStatus.NOT_SENT, AttemptOutcome.NOT_DISPATCHED, AssessmentBasis.DISPATCH_GUARD
)


def _preserves_conclusions(
    assessment: AttemptAssessment,
    not_applied_delivery: DeliveryStatus | None,
    applied_recorded: bool,
    conflict_recorded: bool,
) -> bool:
    if assessment.basis is AssessmentBasis.CONFLICTING_EVIDENCE:
        return True
    return (
        not conflict_recorded
        and (not applied_recorded or assessment.outcome is AttemptOutcome.CONFIRMED_APPLIED)
        and (
            not_applied_delivery is None
            or assessment.outcome is AttemptOutcome.CONFIRMED_NOT_APPLIED
        )
    )


def _preserves_verification(disputed: bool, verification: GoalVerification) -> bool:
    return not disputed or verification in (
        GoalVerification.DISPUTED,
        GoalVerification.UNVERIFIABLE,
    )


@dataclass(frozen=True, slots=True)
class AttemptState:
    """Store an immutable intent, its send state and sticky conclusions."""

    record: AttemptRecord
    send: SendState
    assessment: AttemptAssessment
    not_applied_delivery: DeliveryStatus | None
    applied_recorded: bool
    conflict_recorded: bool

    def __post_init__(self) -> None:
        """Validate the attempt-local parts of SM-7 through SM-9."""
        _require_type(self.record, AttemptRecord, "record")
        _require_type(self.send, SendState, "send")
        _require_type(self.assessment, AttemptAssessment, "assessment")
        _require_optional_type(self.not_applied_delivery, DeliveryStatus, "not_applied_delivery")
        _require_type(self.applied_recorded, bool, "applied_recorded")
        _require_type(self.conflict_recorded, bool, "conflict_recorded")

        assessment = self.assessment
        if (self.send is SendState.ABORTED) != (assessment == _ABORTED) or (
            self.send is SendState.INTENT and assessment != _UNSENT
        ):
            raise StateMachineError("SM-7", "send state disagrees with assessment")
        if self.not_applied_delivery not in (
            None,
            DeliveryStatus.REJECTED,
            DeliveryStatus.CANCELLED,
            DeliveryStatus.EXPIRED,
        ) or (
            assessment.outcome is AttemptOutcome.CONFIRMED_NOT_APPLIED
            and self.not_applied_delivery is None
        ):
            raise StateMachineError("SM-8", "confirmed non-application requires final delivery")
        if (
            not _preserves_conclusions(
                assessment, self.not_applied_delivery, self.applied_recorded, self.conflict_recorded
            )
            or (
                assessment.outcome is AttemptOutcome.CONFIRMED_APPLIED and not self.applied_recorded
            )
            or (
                assessment.basis is AssessmentBasis.CONFLICTING_EVIDENCE
                and not self.conflict_recorded
            )
        ):
            raise StateMachineError("SM-9", "assessment disagrees with sticky conclusions")


@dataclass(frozen=True, slots=True)
class ActionState:
    """Store the authoritative facts for one admitted action."""

    tenant_id: str
    action_id: str
    definition_hash: str
    profile_hash: str
    payload_hash: str
    sequence: int
    evidence_watermark: int
    lifecycle: Lifecycle
    claim_token: str | None
    reservation: ReservationState
    attempts: tuple[AttemptState, ...]
    verification: GoalVerification
    verification_disputed: bool
    cancellation_requested: bool
    rejection: RejectionReason | None
    attestation: OperatorAttestation
    sealed: ActionResolution | None
    post_close_dispute: bool

    def __post_init__(self) -> None:
        """Enforce the state-local rules SM-1 through SM-12."""
        _require_type(self.tenant_id, str, "tenant_id")
        _require_type(self.action_id, str, "action_id")
        _require_type(self.definition_hash, str, "definition_hash")
        _require_type(self.profile_hash, str, "profile_hash")
        _require_type(self.payload_hash, str, "payload_hash")
        _require_type(self.sequence, int, "sequence")
        _require_type(self.evidence_watermark, int, "evidence_watermark")
        _require_type(self.lifecycle, Lifecycle, "lifecycle")
        _require_optional_type(self.claim_token, str, "claim_token")
        _require_type(self.reservation, ReservationState, "reservation")
        _require_collection(self.attempts, tuple, AttemptState, "attempts")
        _require_type(self.verification, GoalVerification, "verification")
        _require_type(self.verification_disputed, bool, "verification_disputed")
        _require_type(self.cancellation_requested, bool, "cancellation_requested")
        _require_optional_type(self.rejection, RejectionReason, "rejection")
        _require_type(self.attestation, OperatorAttestation, "attestation")
        _require_optional_type(self.sealed, ActionResolution, "sealed")
        _require_type(self.post_close_dispute, bool, "post_close_dispute")

        if not (self.tenant_id and self.action_id):
            raise StateMachineError("§2", "tenant and action identifiers must be non-empty")
        if not all(map(is_v1_hash, (self.definition_hash, self.profile_hash, self.payload_hash))):
            raise StateMachineError("§2", "admission hashes must be v1 hashes")
        if self.sequence < 1 or self.evidence_watermark < 0:
            raise StateMachineError("§2", "invalid sequence or evidence watermark")
        if (self.lifecycle is Lifecycle.CLOSED) != (self.sealed is not None) or (
            self.sealed is not None and not is_terminal(self.sealed)
        ):
            raise StateMachineError("SM-1", "only CLOSED has a sealed terminal resolution")
        waiting = self.lifecycle in (Lifecycle.PENDING, Lifecycle.START_REQUESTED)
        if (self.lifecycle is Lifecycle.RUNNING and self.claim_token is None) or (
            waiting and self.claim_token is not None
        ):
            raise StateMachineError("SM-2", "claim presence disagrees with lifecycle")
        if waiting and (
            self.attempts
            or self.verification
            not in (GoalVerification.NOT_CHECKED, GoalVerification.UNVERIFIABLE)
            or self.rejection is not None
            or self.attestation is not OperatorAttestation.NONE
        ):
            raise StateMachineError("SM-3", "work cannot be recorded before a claim")
        if len({attempt.record.attempt_id for attempt in self.attempts}) != len(
            self.attempts
        ) or any(
            attempt.record.action_id != self.action_id or attempt.record.attempt_number != number
            for number, attempt in enumerate(self.attempts, start=1)
        ):
            raise StateMachineError("SM-4", "attempts must belong to the action and be consecutive")
        if self.attempts and self.reservation is ReservationState.RESERVED:
            raise StateMachineError("SM-5", "an intent requires leaving RESERVED")
        if self.sealed is not None and self.reservation is not ReservationState.RELEASED:
            raise StateMachineError("SM-6", "closure requires release")
        if any(attempt.send is SendState.INTENT for attempt in self.attempts[:-1]) or (
            self.lifecycle in (Lifecycle.REVIEW, Lifecycle.CLOSED) and _has_intent(self)
        ):
            raise StateMachineError("SM-7", "only the latest attempt in RUNNING may hold an intent")
        if not _preserves_verification(self.verification_disputed, self.verification) or (
            self.verification is GoalVerification.DISPUTED and not self.verification_disputed
        ):
            raise StateMachineError("SM-10", "verification dispute must be sticky")
        if (self.attestation is not OperatorAttestation.NONE) != (
            self.sealed is ActionResolution.CLOSED_BY_OPERATOR
        ):
            raise StateMachineError("SM-11", "attestation requires operator closure")
        if self.post_close_dispute and self.sealed is None:
            raise StateMachineError("SM-12", "post-close dispute requires closure")


def _has_intent(state: ActionState) -> bool:
    return bool(state.attempts) and state.attempts[-1].send is SendState.INTENT


@dataclass(frozen=True, slots=True)
class TransitionContext:
    """Supply admitted inputs and a complete evidence snapshot at runtime time."""

    definition: ActionDefinition
    profile: TargetProfile
    payload: CanonicalValue
    evidence: tuple[EvidenceRecord, ...]
    evidence_watermark: int
    runtime_time: int
    definition_hash: str = field(init=False, repr=False, compare=False)
    profile_hash: str = field(init=False, repr=False, compare=False)
    payload_hash: str = field(init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        """Validate inputs and compute the admitted input hashes for G-D."""
        _require_type(self.definition, ActionDefinition, "definition")
        _require_type(self.profile, TargetProfile, "profile")
        _validate_value(self.payload)
        _require_collection(self.evidence, tuple, EvidenceRecord, "evidence")
        _require_type(self.evidence_watermark, int, "evidence_watermark")
        _require_type(self.runtime_time, int, "runtime_time")
        if self.evidence_watermark < 0:
            raise StateMachineError("§4", "evidence watermark must be non-negative")
        object.__setattr__(self, "definition_hash", definition_hash(self.definition))
        object.__setattr__(self, "profile_hash", profile_hash(self.profile))
        object.__setattr__(self, "payload_hash", payload_hash(self.payload))


@dataclass(frozen=True, slots=True)
class RequestStart:
    """Record the outbox dispatcher's request to start a run."""


@dataclass(frozen=True, slots=True)
class Claim:
    """Claim the action for a single run."""

    token: str

    def __post_init__(self) -> None:
        _require_type(self.token, str, "token")


@dataclass(frozen=True, slots=True)
class RecordEvaluation:
    """Record changed assessments and verification from the current evidence."""


@dataclass(frozen=True, slots=True)
class RecordDispatchIntent:
    """Record the immutable intent before a potential send."""

    token: str
    attempt: AttemptRecord

    def __post_init__(self) -> None:
        _require_type(self.token, str, "token")
        _require_type(self.attempt, AttemptRecord, "attempt")


@dataclass(frozen=True, slots=True)
class RecordSendStarted:
    """Commit that an intent may be sent."""

    token: str
    attempt_id: str

    def __post_init__(self) -> None:
        _require_type(self.token, str, "token")
        _require_type(self.attempt_id, str, "attempt_id")


@dataclass(frozen=True, slots=True)
class RecordSendAborted:
    """Commit that no send was started for an intent."""

    token: str
    attempt_id: str

    def __post_init__(self) -> None:
        _require_type(self.token, str, "token")
        _require_type(self.attempt_id, str, "attempt_id")


@dataclass(frozen=True, slots=True)
class RecordRejection:
    """Record a final denial of further dispatch."""

    token: str
    reason: RejectionReason

    def __post_init__(self) -> None:
        _require_type(self.token, str, "token")
        _require_type(self.reason, RejectionReason, "reason")


@dataclass(frozen=True, slots=True)
class RequestCancellation:
    """Record an authorized cancellation request."""

    requested_by: Principal

    def __post_init__(self) -> None:
        _require_type(self.requested_by, Principal, "requested_by")


@dataclass(frozen=True, slots=True)
class RiskRelease:
    """Release a quarantined reservation by an audited operator decision."""

    operator: Principal
    reason: str

    def __post_init__(self) -> None:
        _require_type(self.operator, Principal, "operator")
        _require_type(self.reason, str, "reason")


@dataclass(frozen=True, slots=True)
class MoveToReview:
    """Permanently remove dispatch authority and abort unsent intents."""

    reason: ReviewReason
    requested_by: Principal | None

    def __post_init__(self) -> None:
        _require_type(self.reason, ReviewReason, "reason")
        _require_optional_type(self.requested_by, Principal, "requested_by")


@dataclass(frozen=True, slots=True)
class Seal:
    """Seal a current terminal machine resolution."""

    token: str | None

    def __post_init__(self) -> None:
        _require_optional_type(self.token, str, "token")


@dataclass(frozen=True, slots=True)
class AcceptAttestation:
    """Close under an audited operator attestation."""

    operator: Principal
    attestation: OperatorAttestation
    reason: str

    def __post_init__(self) -> None:
        _require_type(self.operator, Principal, "operator")
        _require_type(self.attestation, OperatorAttestation, "attestation")
        _require_type(self.reason, str, "reason")


type Command = (
    RequestStart
    | Claim
    | RecordEvaluation
    | RecordDispatchIntent
    | RecordSendStarted
    | RecordSendAborted
    | RecordRejection
    | RequestCancellation
    | RiskRelease
    | MoveToReview
    | Seal
    | AcceptAttestation
)


@dataclass(frozen=True, slots=True)
class EventDetail:
    """Carry only the structured fields allowed by §10.2."""

    attempt_number: int | None = None
    decision_kind: DecisionKind | None = None
    recovery_reason: ReasonCode | None = None
    rejection_reason: RejectionReason | None = None
    cancellation: Cancellation | None = None
    review_reason: ReviewReason | None = None
    aborted_attempt_numbers: tuple[int, ...] | None = None
    release_kind: ReleaseKind | None = None
    attestation: OperatorAttestation | None = None
    post_close_dispute: bool | None = None

    def __post_init__(self) -> None:
        """Validate all supplied detail field types."""
        _require_optional_type(self.attempt_number, int, "attempt_number")
        _require_optional_type(self.decision_kind, DecisionKind, "decision_kind")
        _require_optional_type(self.recovery_reason, ReasonCode, "recovery_reason")
        _require_optional_type(self.rejection_reason, RejectionReason, "rejection_reason")
        _require_optional_type(self.cancellation, Cancellation, "cancellation")
        _require_optional_type(self.review_reason, ReviewReason, "review_reason")
        if self.aborted_attempt_numbers is not None:
            _require_collection(self.aborted_attempt_numbers, tuple, int, "aborted_attempt_numbers")
        _require_optional_type(self.release_kind, ReleaseKind, "release_kind")
        _require_optional_type(self.attestation, OperatorAttestation, "attestation")
        _require_optional_type(self.post_close_dispute, bool, "post_close_dispute")


def _detail_fields(event_type: EventType) -> tuple[str, ...]:
    match event_type:
        case EventType.DISPATCH_INTENT_RECORDED:
            return ("attempt_number", "decision_kind", "recovery_reason")
        case EventType.SEND_STARTED | EventType.SEND_ABORTED:
            return ("attempt_number",)
        case EventType.REJECTION_RECORDED:
            return ("rejection_reason",)
        case EventType.CANCELLATION_REQUESTED:
            return ("cancellation",)
        case EventType.MOVED_TO_REVIEW:
            return ("review_reason", "aborted_attempt_numbers")
        case EventType.ACTION_SEALED:
            return ("release_kind",)
        case EventType.ATTESTATION_ACCEPTED:
            return ("release_kind", "attestation")
        case EventType.LATE_EVALUATION_RECORDED:
            return ("post_close_dispute",)
        case (
            EventType.ACTION_ADMITTED
            | EventType.START_REQUESTED
            | EventType.RUN_CLAIMED
            | EventType.EVALUATION_RECORDED
            | EventType.RESERVATION_RISK_RELEASED
        ):
            return ()
    assert_never(event_type)


def event_id_for(tenant_id: str, action_id: str, sequence: int) -> str:
    """Encode the tenant, action and event sequence as a canonical array."""
    _require_type(tenant_id, str, "tenant_id")
    _require_type(action_id, str, "action_id")
    _require_type(sequence, int, "sequence")
    return canonical_text((tenant_id, action_id, sequence))


@dataclass(frozen=True, slots=True)
class LifecycleEvent:
    """Observe one durable transition with redacted structured detail."""

    event_id: str
    tenant_id: str
    action_id: str
    sequence: int
    event_type: EventType
    occurred_at: int
    lifecycle: Lifecycle
    reservation: ReservationState
    resolution: ActionResolution
    detail: EventDetail | None

    def __post_init__(self) -> None:
        """Require the exact §10.2 detail and canonical event identifier."""
        _require_type(self.event_id, str, "event_id")
        _require_type(self.tenant_id, str, "tenant_id")
        _require_type(self.action_id, str, "action_id")
        _require_type(self.sequence, int, "sequence")
        _require_type(self.event_type, EventType, "event_type")
        _require_type(self.occurred_at, int, "occurred_at")
        _require_type(self.lifecycle, Lifecycle, "lifecycle")
        _require_type(self.reservation, ReservationState, "reservation")
        _require_type(self.resolution, ActionResolution, "resolution")
        _require_optional_type(self.detail, EventDetail, "detail")
        if self.sequence < 1 or self.event_id != event_id_for(
            self.tenant_id, self.action_id, self.sequence
        ):
            raise StateMachineError("§10.2", "invalid event identifier")
        expected = _detail_fields(self.event_type)
        if (self.detail is not None) != bool(expected):
            raise StateMachineError("§10.2", "event type and detail presence disagree")
        if self.detail is not None:
            detail = self.detail
            present = tuple(
                field
                for field, value in (
                    ("attempt_number", detail.attempt_number),
                    ("decision_kind", detail.decision_kind),
                    ("recovery_reason", detail.recovery_reason),
                    ("rejection_reason", detail.rejection_reason),
                    ("cancellation", detail.cancellation),
                    ("review_reason", detail.review_reason),
                    ("aborted_attempt_numbers", detail.aborted_attempt_numbers),
                    ("release_kind", detail.release_kind),
                    ("attestation", detail.attestation),
                    ("post_close_dispute", detail.post_close_dispute),
                )
                if value is not None
            )
            if present != expected:
                raise StateMachineError("§10.2", "event detail has incorrect fields")


@dataclass(frozen=True, slots=True)
class TransitionResult:
    """Return the action and exactly one applied, unchanged or refusal code."""

    state: ActionState
    event: LifecycleEvent | None
    code: EventType | NoChangeCode | RefusalCode

    def __post_init__(self) -> None:
        """Require an event exactly when the result reports an applied transition."""
        _require_type(self.state, ActionState, "state")
        _require_optional_type(self.event, LifecycleEvent, "event")
        if type(self.code) not in (EventType, NoChangeCode, RefusalCode):
            raise TypeError("code must be exactly EventType, NoChangeCode or RefusalCode")
        if (self.event is not None) != (type(self.code) is EventType) or (
            self.event is not None and self.event.event_type is not self.code
        ):
            raise StateMachineError("§8", "event and transition code disagree")


@dataclass(frozen=True, slots=True)
class AdmissionResult:
    """Return the initialized action and its admission event."""

    state: ActionState
    event: LifecycleEvent

    def __post_init__(self) -> None:
        """Require an admission event."""
        _require_type(self.state, ActionState, "state")
        _require_type(self.event, LifecycleEvent, "event")
        if self.event.event_type is not EventType.ACTION_ADMITTED:
            raise StateMachineError("§10.1", "admission requires ACTION_ADMITTED")


def _history(attempts: tuple[AttemptState, ...]) -> WriteHistoryOutcome:
    return summarize_write_history(tuple(attempt.assessment.outcome for attempt in attempts))


def _cancellation(requested: bool, history: WriteHistoryOutcome) -> Cancellation:
    if not requested:
        return Cancellation.NONE
    if history is WriteHistoryOutcome.NO_WRITE_DISPATCHED:
        return Cancellation.BEFORE_DISPATCH
    return Cancellation.AFTER_POSSIBLE_DISPATCH


def cancellation_of(state: ActionState) -> Cancellation:
    """Derive cancellation timing from the current write history."""
    return _cancellation(state.cancellation_requested, _history(state.attempts))


def _window(
    state: ActionState,
    context: TransitionContext,
    history: WriteHistoryOutcome,
    operation_key: str | None,
) -> IdempotencyWindow:
    first_intent_at = next(
        (
            attempt.record.intent_at
            for attempt in state.attempts
            if attempt.record.operation_key == operation_key
        ),
        None,
    )
    return idempotency_window(
        retry_safety=context.definition.retry_safety,
        history=history,
        first_intent_at=first_intent_at,
        dedup_window_ms=context.profile.dedup_window_ms,
        max_dispatch_latency_ms=context.definition.max_dispatch_latency_ms,
        max_clock_skew_ms=context.profile.max_clock_skew_ms,
        runtime_time=context.runtime_time,
    )


def _axes_if_valid(state: ActionState, context: TransitionContext) -> ActionAxes | None:
    history = _history(state.attempts)
    no_dispatch = history is WriteHistoryOutcome.NO_WRITE_DISPATCHED
    definition = context.definition
    verification = state.verification
    verifiable = goal_verifiable(definition, context.profile)
    dispatched = sum(
        attempt.assessment.outcome is not AttemptOutcome.NOT_DISPATCHED
        for attempt in state.attempts
    )
    budget_remaining = dispatched < definition.attempt_budget
    cancellation = _cancellation(state.cancellation_requested, history)

    # Preflight the cross-field rules before calling the validating constructor.
    # V-14, V-15, V-17 and V-22 follow directly from the folds and AttemptAssessment.
    if (
        (
            verification is GoalVerification.ALREADY_SATISFIED
            and not (definition.action_kind is ActionKind.STATE and no_dispatch and verifiable)
        )
        or (
            no_dispatch
            and verification
            in (
                GoalVerification.VERIFIED,
                GoalVerification.NOT_SATISFIED,
                GoalVerification.INCONCLUSIVE,
            )
        )
        or (
            definition.action_kind is ActionKind.EFFECT
            and (
                verification is GoalVerification.NOT_SATISFIED
                or (
                    verification is GoalVerification.VERIFIED
                    and history is not WriteHistoryOutcome.CONFIRMED_APPLIED
                )
            )
        )
        or ((verification is GoalVerification.UNVERIFIABLE) == verifiable)
        or (state.rejection is not None and cancellation is Cancellation.BEFORE_DISPATCH)
        or (no_dispatch and not budget_remaining)
        or (
            not no_dispatch
            and definition.retry_safety is RetrySafety.NEVER_RETRY
            and budget_remaining
        )
    ):
        return None
    latest_key = state.attempts[-1].record.operation_key if state.attempts else None
    return ActionAxes(
        action_kind=definition.action_kind,
        retry_safety=definition.retry_safety,
        idempotency_window=_window(state, context, history, latest_key),
        goal_verifiable=verifiable,
        attestation=state.attestation,
        rejection=(
            PreDispatchRejection.NONE if state.rejection is None else PreDispatchRejection.REJECTED
        ),
        cancellation=cancellation,
        verification=verification,
        history=history,
        has_unresolved_attempt=any(
            attempt.assessment.outcome is AttemptOutcome.UNKNOWN for attempt in state.attempts
        ),
        has_conflicting_attempt=any(
            attempt.assessment.basis is AssessmentBasis.CONFLICTING_EVIDENCE
            for attempt in state.attempts
        ),
        latest_operation_settled=any(
            attempt.record.operation_key == latest_key
            and attempt.assessment.outcome is AttemptOutcome.CONFIRMED_NOT_APPLIED
            for attempt in state.attempts
        ),
        budget_remaining=budget_remaining,
    )


def axes_of(state: ActionState, context: TransitionContext) -> ActionAxes:
    """Derive outcome axes and reject a contextually invalid state."""
    axes = _axes_if_valid(state, context)
    if axes is None:
        raise StateMachineError("SM-13", "state cannot form valid action axes")
    return axes


def check_state(state: ActionState, context: TransitionContext) -> None:
    """Check contextual state validity under SM-13."""
    axes_of(state, context)


def recorded_conclusions(state: ActionState) -> RecordedConclusions:
    """Extract the sticky conclusions consumed by evidence evaluation."""
    return RecordedConclusions(
        tuple(
            RecordedNotApplied(attempt.record.attempt_id, delivery)
            for attempt in state.attempts
            if (delivery := attempt.not_applied_delivery) is not None
        ),
        frozenset(
            attempt.record.attempt_id for attempt in state.attempts if attempt.conflict_recorded
        ),
        state.verification_disputed,
    )


def evaluation_of(state: ActionState, context: TransitionContext) -> EvaluationResult:
    """Evaluate this state's attempts at the context's evidence snapshot and time."""
    return evaluate(
        EvaluationInput(
            tenant_id=state.tenant_id,
            action_id=state.action_id,
            definition=context.definition,
            profile=context.profile,
            payload=context.payload,
            attempts=tuple(attempt.record for attempt in state.attempts),
            aborted_attempt_ids=frozenset(
                attempt.record.attempt_id
                for attempt in state.attempts
                if attempt.send is SendState.ABORTED
            ),
            unsent_attempt_ids=frozenset(
                attempt.record.attempt_id
                for attempt in state.attempts
                if attempt.send is SendState.INTENT
            ),
            evidence=context.evidence,
            recorded=recorded_conclusions(state),
            runtime_time=context.runtime_time,
        )
    )


def admit(
    tenant_id: str,
    action_id: str,
    definition: ActionDefinition,
    profile: TargetProfile,
    payload: CanonicalValue,
    runtime_time: int,
) -> AdmissionResult:
    """Initialize an action and its first event under §4."""
    context = TransitionContext(definition, profile, payload, (), 0, runtime_time)
    state = ActionState(
        tenant_id=tenant_id,
        action_id=action_id,
        definition_hash=context.definition_hash,
        profile_hash=context.profile_hash,
        payload_hash=context.payload_hash,
        sequence=1,
        evidence_watermark=0,
        lifecycle=Lifecycle.PENDING,
        claim_token=None,
        reservation=ReservationState.RESERVED,
        attempts=(),
        verification=(
            GoalVerification.NOT_CHECKED
            if goal_verifiable(definition, profile)
            else GoalVerification.UNVERIFIABLE
        ),
        verification_disputed=False,
        cancellation_requested=False,
        rejection=None,
        attestation=OperatorAttestation.NONE,
        sealed=None,
        post_close_dispute=False,
    )
    try:
        evaluation_of(state, context)
    except EvaluationError as error:
        raise StateMachineError(error.rule, error.detail) from error
    return AdmissionResult(
        state,
        LifecycleEvent(
            event_id_for(tenant_id, action_id, 1),
            tenant_id,
            action_id,
            1,
            EventType.ACTION_ADMITTED,
            runtime_time,
            state.lifecycle,
            state.reservation,
            derive_resolution(axes_of(state, context)).resolution,
            None,
        ),
    )


def _same_attempts(state: ActionState, evaluation: EvaluationResult) -> bool:
    return tuple(attempt.record.attempt_id for attempt in state.attempts) == tuple(
        attempt.attempt_id for attempt in evaluation.attempts
    )


def _is_current(state: ActionState, evaluation: EvaluationResult) -> bool:
    return (
        _same_attempts(state, evaluation)
        and tuple(attempt.assessment for attempt in state.attempts)
        == tuple(attempt.assessment for attempt in evaluation.attempts)
        and state.verification is evaluation.verification
    )


def _evaluate_or_refuse(
    state: ActionState, context: TransitionContext
) -> EvaluationResult | RefusalCode:
    try:
        return evaluation_of(state, context)
    except EvaluationError:
        return RefusalCode.EVALUATION_INPUT_INVALID


def _current_evaluation_guard(state: ActionState, context: TransitionContext) -> RefusalCode | None:
    evaluation = _evaluate_or_refuse(state, context)
    if isinstance(evaluation, RefusalCode):
        return evaluation
    if not _is_current(state, evaluation):
        return RefusalCode.EVALUATION_NOT_CURRENT
    return None


def _record_assessment(attempt: AttemptState, assessment: AttemptAssessment) -> AttemptState:
    return replace(
        attempt,
        assessment=assessment,
        not_applied_delivery=(
            attempt.not_applied_delivery
            or (
                assessment.delivery
                if assessment.outcome is AttemptOutcome.CONFIRMED_NOT_APPLIED
                else None
            )
        ),
        applied_recorded=(
            attempt.applied_recorded or assessment.outcome is AttemptOutcome.CONFIRMED_APPLIED
        ),
        conflict_recorded=(
            attempt.conflict_recorded or assessment.basis is AssessmentBasis.CONFLICTING_EVIDENCE
        ),
    )


def _late_dispute(before: ActionState, after: ActionState, axes: ActionAxes) -> bool:
    if (
        before.post_close_dispute
        or any(
            new.conflict_recorded and not old.conflict_recorded
            for old, new in zip(before.attempts, after.attempts, strict=True)
        )
        or (
            after.verification is GoalVerification.DISPUTED
            and before.verification is not GoalVerification.DISPUTED
        )
    ):
        return True
    if after.sealed is not ActionResolution.CLOSED_BY_OPERATOR:
        resolution = derive_resolution(axes).resolution
        return is_terminal(resolution) and resolution is not after.sealed
    if before.verification is after.verification:
        return False
    return (
        after.attestation is OperatorAttestation.ATTESTED_GOAL_HOLDS
        and after.verification is GoalVerification.NOT_SATISFIED
    ) or (
        after.attestation is OperatorAttestation.ATTESTED_GOAL_NOT_MET
        and after.verification in (GoalVerification.VERIFIED, GoalVerification.ALREADY_SATISFIED)
    )


type _Change = ActionState | RefusalCode | NoChangeCode


def _record_evaluation(state: ActionState, context: TransitionContext) -> _Change:
    evaluation = _evaluate_or_refuse(state, context)
    if isinstance(evaluation, RefusalCode):
        return evaluation
    if not _same_attempts(state, evaluation):
        return RefusalCode.EVALUATION_MISMATCH
    assessments = tuple(
        (attempt, evaluated.assessment)
        for attempt, evaluated in zip(state.attempts, evaluation.attempts, strict=True)
    )
    if any(
        (attempt.send is SendState.ABORTED) != (assessment.outcome is AttemptOutcome.NOT_DISPATCHED)
        or (attempt.send is SendState.INTENT and assessment != _UNSENT)
        for attempt, assessment in assessments
    ):
        return RefusalCode.EVALUATION_MISMATCH
    if any(
        not _preserves_conclusions(
            assessment,
            attempt.not_applied_delivery,
            attempt.applied_recorded,
            attempt.conflict_recorded,
        )
        for attempt, assessment in assessments
    ) or not _preserves_verification(state.verification_disputed, evaluation.verification):
        return RefusalCode.STICKY_CONCLUSION_DROPPED

    current = _is_current(state, evaluation)
    after = (
        state
        if current
        else replace(
            state,
            attempts=tuple(
                _record_assessment(attempt, assessment) for attempt, assessment in assessments
            ),
            verification=evaluation.verification,
            verification_disputed=(
                state.verification_disputed or evaluation.verification is GoalVerification.DISPUTED
            ),
        )
    )
    axes = _axes_if_valid(after, context)
    if axes is None:
        return RefusalCode.EVALUATION_MISMATCH
    if current:
        return NoChangeCode.EVALUATION_UNCHANGED
    if state.lifecycle is Lifecycle.CLOSED:
        return replace(after, post_close_dispute=_late_dispute(state, after, axes))
    return after


def _availability(state: ActionState, command: Command) -> RefusalCode | NoChangeCode | None:
    lifecycle = state.lifecycle
    match command:
        case RequestStart():
            if lifecycle is Lifecycle.PENDING:
                return None
            if lifecycle is Lifecycle.START_REQUESTED:
                return NoChangeCode.ALREADY_START_REQUESTED
            return NoChangeCode.LOOKUP_ONLY
        case Claim():
            allowed = lifecycle in (Lifecycle.START_REQUESTED, Lifecycle.RUNNING)
        case RecordEvaluation():
            allowed = lifecycle in (Lifecycle.RUNNING, Lifecycle.REVIEW, Lifecycle.CLOSED)
        case RecordDispatchIntent() | RecordSendStarted() | RecordSendAborted() | RecordRejection():
            allowed = lifecycle is Lifecycle.RUNNING
        case RequestCancellation():
            allowed = lifecycle is not Lifecycle.CLOSED
        case RiskRelease() | Seal() | AcceptAttestation():
            allowed = lifecycle in (Lifecycle.RUNNING, Lifecycle.REVIEW)
        case MoveToReview():
            if lifecycle is Lifecycle.REVIEW:
                return NoChangeCode.ALREADY_IN_REVIEW
            allowed = lifecycle in (Lifecycle.START_REQUESTED, Lifecycle.RUNNING)
        case _:
            assert_never(command)
    return None if allowed else RefusalCode.LIFECYCLE_NOT_ALLOWED


def _principal_guard(
    state: ActionState,
    principal: Principal,
    *,
    operator_required: bool = False,
    reason: str | None = None,
) -> RefusalCode | None:
    if principal.tenant != state.tenant_id:
        return RefusalCode.TENANT_MISMATCH
    if operator_required and principal.kind is not PrincipalKind.OPERATOR:
        return RefusalCode.NOT_AN_OPERATOR
    if reason is not None and not reason.strip():
        return RefusalCode.REASON_REQUIRED
    return None


def _write_guard(state: ActionState, token: str, *, check_reservation: bool) -> RefusalCode | None:
    if token != state.claim_token:
        return RefusalCode.CLAIM_TOKEN_MISMATCH
    if check_reservation and state.reservation is ReservationState.RELEASED:
        return RefusalCode.RESERVATION_RELEASED
    if state.cancellation_requested:
        return RefusalCode.CANCELLATION_REQUESTED
    if state.rejection is not None:
        return RefusalCode.REJECTION_RECORDED
    return None


def _recovery_decision(axes: ActionAxes) -> RecoveryDecision:
    return decide_after_attempt(
        RecoveryContext(axes.history, axes.retry_safety, axes.idempotency_window)
    )


def _operation_guard(
    state: ActionState, attempt: AttemptRecord, context: TransitionContext, decision: DecisionKind
) -> RefusalCode | None:
    match decision:
        case DecisionKind.DISPATCH | DecisionKind.NEW_ATTEMPT:
            if any(old.record.operation_key == attempt.operation_key for old in state.attempts):
                return RefusalCode.OPERATION_KEY_REUSED
            expiry_ms = context.definition.command_expiry_ms
            deadline = (
                None if expiry_ms is None else operation_expires_at(context.runtime_time, expiry_ms)
            )
            if attempt.expires_at != deadline:
                return RefusalCode.ATTEMPT_MISMATCH
        case DecisionKind.RETRY_SAME_OPERATION_KEY:
            latest = state.attempts[-1].record
            if (attempt.operation_key, attempt.target_request_hash, attempt.expires_at) != (
                latest.operation_key,
                latest.target_request_hash,
                latest.expires_at,
            ):
                return RefusalCode.RETRY_MUST_REUSE_OPERATION
        case DecisionKind.PROCEED_TO_VERIFY | DecisionKind.RECONCILE | DecisionKind.STOP:
            return RefusalCode.WRITE_NOT_PERMITTED
        case _:
            assert_never(decision)
    return None


def _dispatch_intent(
    state: ActionState, command: RecordDispatchIntent, context: TransitionContext
) -> _Change:
    refusal = _write_guard(state, command.token, check_reservation=True)
    if refusal is not None:
        return refusal
    if _has_intent(state):
        return RefusalCode.INTENT_OUTSTANDING
    refusal = _current_evaluation_guard(state, context)
    if refusal is not None:
        return refusal
    axes = _axes_if_valid(state, context)
    if axes is None:
        return RefusalCode.RESULT_STATE_INVALID
    if not write_permitted(axes):
        return RefusalCode.WRITE_NOT_PERMITTED

    attempt = command.attempt
    if (
        attempt.action_id != state.action_id
        or any(old.record.attempt_id == attempt.attempt_id for old in state.attempts)
        or attempt.attempt_number != len(state.attempts) + 1
        or attempt.intent_at != context.runtime_time
    ):
        return RefusalCode.ATTEMPT_MISMATCH
    if any(old.record.intent_at > context.runtime_time for old in state.attempts):
        return RefusalCode.CLOCK_REGRESSION
    refusal = _operation_guard(state, attempt, context, _recovery_decision(axes).kind)
    if refusal is not None:
        return refusal
    result = replace(
        state,
        attempts=(
            *state.attempts,
            AttemptState(attempt, SendState.INTENT, _UNSENT, None, False, False),
        ),
        reservation=ReservationState.QUARANTINED,
    )
    evaluation = _evaluate_or_refuse(result, context)
    if isinstance(evaluation, RefusalCode):
        return RefusalCode.RESULT_STATE_INVALID
    try:
        result = replace(result, verification=evaluation.verification)
    except StateMachineError:
        return RefusalCode.RESULT_STATE_INVALID
    if not _is_current(result, evaluation):
        return RefusalCode.RESULT_STATE_INVALID
    return result


def _abort_intent(state: ActionState) -> ActionState:
    if not _has_intent(state):
        return state
    attempts = (
        *state.attempts[:-1],
        replace(state.attempts[-1], send=SendState.ABORTED, assessment=_ABORTED),
    )
    verification = state.verification
    if _history(attempts) is WriteHistoryOutcome.NO_WRITE_DISPATCHED and verification in (
        GoalVerification.INCONCLUSIVE,
        GoalVerification.VERIFIED,
        GoalVerification.NOT_SATISFIED,
    ):
        verification = GoalVerification.NOT_CHECKED
    return replace(state, attempts=attempts, verification=verification)


def _record_send(
    state: ActionState, command: RecordSendStarted | RecordSendAborted, context: TransitionContext
) -> _Change:
    if command.token != state.claim_token:
        return RefusalCode.CLAIM_TOKEN_MISMATCH
    if isinstance(command, RecordSendStarted) and state.reservation is ReservationState.RELEASED:
        return RefusalCode.RESERVATION_RELEASED
    if not _has_intent(state) or state.attempts[-1].record.attempt_id != command.attempt_id:
        return RefusalCode.SEND_STATE_CONFLICT
    if isinstance(command, RecordSendAborted):
        return _abort_intent(state)

    if state.cancellation_requested:
        return RefusalCode.CANCELLATION_REQUESTED
    if state.rejection is not None:
        return RefusalCode.REJECTION_RECORDED
    attempt = state.attempts[-1]
    record = attempt.record
    if context.runtime_time < record.intent_at:
        return RefusalCode.CLOCK_REGRESSION
    refusal = _current_evaluation_guard(state, context)
    if refusal is not None:
        return refusal
    if (
        state.verification_disputed
        or any(
            item.conflict_recorded or item.assessment.outcome is AttemptOutcome.CONFIRMED_APPLIED
            for item in state.attempts
        )
        or any(
            earlier.record.operation_key == record.operation_key
            and earlier.assessment.outcome is AttemptOutcome.CONFIRMED_NOT_APPLIED
            for earlier in state.attempts[:-1]
        )
        or state.verification in (GoalVerification.VERIFIED, GoalVerification.ALREADY_SATISFIED)
    ):
        return RefusalCode.WRITE_NOT_PERMITTED
    cutoff = (
        record.intent_at
        + context.definition.max_dispatch_latency_ms
        - context.profile.max_transit_ms
    )
    if context.runtime_time > cutoff or (
        any(old.record.operation_key == record.operation_key for old in state.attempts[:-1])
        and _window(state, context, _history(state.attempts), record.operation_key)
        is not IdempotencyWindow.OPEN
    ):
        return RefusalCode.SEND_CUTOFF_PASSED
    return replace(state, attempts=(*state.attempts[:-1], replace(attempt, send=SendState.SENDING)))


def _move_to_review(state: ActionState, command: MoveToReview) -> _Change:
    requester = command.requested_by
    match command.reason:
        case ReviewReason.RUN_LOST:
            if state.lifecycle is not Lifecycle.RUNNING or requester is not None:
                return RefusalCode.REVIEW_REASON_NOT_ALLOWED
        case ReviewReason.START_FAILED:
            if state.lifecycle is not Lifecycle.START_REQUESTED or requester is not None:
                return RefusalCode.REVIEW_REASON_NOT_ALLOWED
        case ReviewReason.OPERATOR_REQUESTED:
            if requester is None:
                return RefusalCode.REVIEW_REASON_NOT_ALLOWED
            refusal = _principal_guard(state, requester, operator_required=True)
            if refusal is not None:
                return refusal
        case _:
            assert_never(command.reason)
    return replace(_abort_intent(state), lifecycle=Lifecycle.REVIEW)


def _close(
    state: ActionState, resolution: ActionResolution, attestation: OperatorAttestation
) -> ActionState:
    return replace(
        state,
        lifecycle=Lifecycle.CLOSED,
        reservation=ReservationState.RELEASED,
        sealed=resolution,
        attestation=attestation,
    )


def _seal(state: ActionState, command: Seal, context: TransitionContext) -> _Change:
    if state.lifecycle is Lifecycle.RUNNING and command.token != state.claim_token:
        return RefusalCode.CLAIM_TOKEN_MISMATCH
    if _has_intent(state):
        return RefusalCode.INTENT_OUTSTANDING
    refusal = _current_evaluation_guard(state, context)
    if refusal is not None:
        return refusal
    axes = _axes_if_valid(state, context)
    if axes is None:
        return RefusalCode.RESULT_STATE_INVALID
    resolution = derive_resolution(axes).resolution
    if not is_terminal(resolution):
        return RefusalCode.RESOLUTION_NOT_TERMINAL
    return _close(state, resolution, OperatorAttestation.NONE)


def _accept_attestation(
    state: ActionState, command: AcceptAttestation, context: TransitionContext
) -> _Change:
    refusal = _principal_guard(
        state, command.operator, operator_required=True, reason=command.reason
    )
    if refusal is not None:
        return refusal
    if command.attestation is OperatorAttestation.NONE:
        return RefusalCode.INVALID_COMMAND
    if _has_intent(state):
        return RefusalCode.INTENT_OUTSTANDING
    refusal = _current_evaluation_guard(state, context)
    if refusal is not None:
        return refusal
    axes = _axes_if_valid(state, context)
    if axes is None:
        return RefusalCode.RESULT_STATE_INVALID
    if not attestation_accepted(axes):
        return RefusalCode.RESOLUTION_TERMINAL
    return _close(state, ActionResolution.CLOSED_BY_OPERATOR, command.attestation)


def _change(state: ActionState, command: Command, context: TransitionContext) -> _Change:
    match command:
        case RequestStart():
            return replace(state, lifecycle=Lifecycle.START_REQUESTED)
        case Claim(token):
            if not token:
                return RefusalCode.INVALID_COMMAND
            if state.lifecycle is Lifecycle.START_REQUESTED:
                return replace(state, claim_token=token, lifecycle=Lifecycle.RUNNING)
            if state.claim_token == token:
                return NoChangeCode.CLAIM_ALREADY_HELD
            return RefusalCode.CLAIM_HELD_BY_OTHER_RUN
        case RecordEvaluation():
            return _record_evaluation(state, context)
        case RecordDispatchIntent():
            return _dispatch_intent(state, command, context)
        case RecordSendStarted() | RecordSendAborted():
            return _record_send(state, command, context)
        case RecordRejection(token, reason):
            refusal = _write_guard(state, token, check_reservation=False)
            return refusal if refusal is not None else replace(state, rejection=reason)
        case RequestCancellation(requested_by):
            refusal = _principal_guard(state, requested_by)
            if refusal is not None:
                return refusal
            if state.rejection is not None:
                return RefusalCode.REJECTION_RECORDED
            if state.cancellation_requested:
                return NoChangeCode.CANCELLATION_ALREADY_REQUESTED
            return replace(state, cancellation_requested=True)
        case RiskRelease(operator, reason):
            refusal = _principal_guard(state, operator, operator_required=True, reason=reason)
            if refusal is not None:
                return refusal
            if state.reservation is not ReservationState.QUARANTINED:
                return RefusalCode.RESERVATION_NOT_QUARANTINED
            return replace(state, reservation=ReservationState.RELEASED)
        case MoveToReview():
            return _move_to_review(state, command)
        case Seal():
            return _seal(state, command, context)
        case AcceptAttestation():
            return _accept_attestation(state, command, context)
    assert_never(command)


def _seal_release(state: ActionState, *, operator: bool) -> ReleaseKind:
    match state.reservation:
        case ReservationState.RESERVED:
            return ReleaseKind.PLAIN
        case ReservationState.QUARANTINED:
            return ReleaseKind.RISK if operator else ReleaseKind.PLAIN
        case ReservationState.RELEASED:
            return ReleaseKind.NONE
    assert_never(state.reservation)


def _event_type_and_detail(
    before: ActionState, after: ActionState, command: Command, context: TransitionContext
) -> tuple[EventType, EventDetail | None]:
    match command:
        case RequestStart():
            return EventType.START_REQUESTED, None
        case Claim():
            return EventType.RUN_CLAIMED, None
        case RecordEvaluation():
            if after.lifecycle is Lifecycle.CLOSED:
                return EventType.LATE_EVALUATION_RECORDED, EventDetail(
                    post_close_dispute=after.post_close_dispute
                )
            return EventType.EVALUATION_RECORDED, None
        case RecordDispatchIntent(attempt=attempt):
            decision = _recovery_decision(axes_of(before, context))
            return EventType.DISPATCH_INTENT_RECORDED, EventDetail(
                attempt_number=attempt.attempt_number,
                decision_kind=decision.kind,
                recovery_reason=decision.reason,
            )
        case RecordSendStarted():
            return EventType.SEND_STARTED, EventDetail(
                attempt_number=after.attempts[-1].record.attempt_number
            )
        case RecordSendAborted():
            return EventType.SEND_ABORTED, EventDetail(
                attempt_number=after.attempts[-1].record.attempt_number
            )
        case RecordRejection(reason=reason):
            return EventType.REJECTION_RECORDED, EventDetail(rejection_reason=reason)
        case RequestCancellation():
            return EventType.CANCELLATION_REQUESTED, EventDetail(
                cancellation=cancellation_of(after)
            )
        case RiskRelease():
            return EventType.RESERVATION_RISK_RELEASED, None
        case MoveToReview(reason=review_reason):
            return EventType.MOVED_TO_REVIEW, EventDetail(
                review_reason=review_reason,
                aborted_attempt_numbers=tuple(
                    attempt.record.attempt_number
                    for attempt in before.attempts
                    if attempt.send is SendState.INTENT
                ),
            )
        case Seal():
            return EventType.ACTION_SEALED, EventDetail(
                release_kind=_seal_release(before, operator=False)
            )
        case AcceptAttestation():
            return EventType.ATTESTATION_ACCEPTED, EventDetail(
                release_kind=_seal_release(before, operator=True), attestation=after.attestation
            )
    assert_never(command)


def derive_event(
    before: ActionState, after: ActionState, command: Command, context: TransitionContext
) -> LifecycleEvent:
    """Derive the observation of an already-applied command under §10."""
    event_type, detail = _event_type_and_detail(before, after, command, context)
    return LifecycleEvent(
        event_id=event_id_for(after.tenant_id, after.action_id, after.sequence),
        tenant_id=after.tenant_id,
        action_id=after.action_id,
        sequence=after.sequence,
        event_type=event_type,
        occurred_at=context.runtime_time,
        lifecycle=after.lifecycle,
        reservation=after.reservation,
        resolution=after.sealed or derive_resolution(axes_of(after, context)).resolution,
        detail=detail,
    )


def apply(state: ActionState, command: Command, context: TransitionContext) -> TransitionResult:
    """Apply one command after G-D, G-V, availability and the command's guards."""
    if (
        context.definition_hash != state.definition_hash
        or context.profile_hash != state.profile_hash
        or context.payload_hash != state.payload_hash
    ):
        return TransitionResult(state, None, RefusalCode.DEFINITION_MISMATCH)
    if context.evidence_watermark < state.evidence_watermark:
        return TransitionResult(state, None, RefusalCode.EVIDENCE_SNAPSHOT_STALE)
    unavailable = _availability(state, command)
    if unavailable is not None:
        return TransitionResult(state, None, unavailable)

    after = _change(state, command, context)
    if not isinstance(after, ActionState):
        return TransitionResult(state, None, after)
    if not isinstance(command, RecordEvaluation) and _axes_if_valid(after, context) is None:
        return TransitionResult(state, None, RefusalCode.RESULT_STATE_INVALID)
    after = replace(
        after, sequence=state.sequence + 1, evidence_watermark=context.evidence_watermark
    )
    event = derive_event(state, after, command, context)
    return TransitionResult(after, event, event.event_type)
