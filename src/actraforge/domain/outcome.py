"""Attempt and action axes, write permission, and resolution before sealing."""

from dataclasses import dataclass, replace
from enum import StrEnum
from typing import assert_never

from .declared import ActionKind, _require_type, _RuleError
from .recovery import (
    AttemptOutcome,
    DecisionKind,
    IdempotencyWindow,
    RecoveryContext,
    RetrySafety,
    WriteHistoryOutcome,
    decide_after_attempt,
)


class DeliveryStatus(StrEnum):
    """Latest known position of a request on its way to the executor."""

    NOT_SENT = "NOT_SENT"
    NO_RESPONSE = "NO_RESPONSE"
    ACKNOWLEDGED = "ACKNOWLEDGED"
    QUEUED = "QUEUED"
    DELIVERED = "DELIVERED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"
    EXPIRED = "EXPIRED"


class AssessmentBasis(StrEnum):
    """Identify what supports the current attempt outcome."""

    DISPATCH_GUARD = "DISPATCH_GUARD"
    TRUSTED_EVIDENCE = "TRUSTED_EVIDENCE"
    NO_CONCLUSIVE_EVIDENCE = "NO_CONCLUSIVE_EVIDENCE"
    CONFLICTING_EVIDENCE = "CONFLICTING_EVIDENCE"


class GoalVerification(StrEnum):
    """Record what trusted evidence establishes about the action's goal."""

    NOT_CHECKED = "NOT_CHECKED"
    ALREADY_SATISFIED = "ALREADY_SATISFIED"
    VERIFIED = "VERIFIED"
    NOT_SATISFIED = "NOT_SATISFIED"
    INCONCLUSIVE = "INCONCLUSIVE"
    DISPUTED = "DISPUTED"
    UNVERIFIABLE = "UNVERIFIABLE"


class Attribution(StrEnum):
    """Distinguish a goal that holds from a goal attributed to this action."""

    ATTRIBUTED = "ATTRIBUTED"
    NOT_OURS = "NOT_OURS"
    UNATTRIBUTED = "UNATTRIBUTED"
    NOT_APPLICABLE = "NOT_APPLICABLE"


class OperatorAttestation(StrEnum):
    """An operator statement or acceptance of risk that can close the action."""

    NONE = "NONE"
    ATTESTED_GOAL_HOLDS = "ATTESTED_GOAL_HOLDS"
    ATTESTED_GOAL_NOT_MET = "ATTESTED_GOAL_NOT_MET"
    RISK_ACCEPTED = "RISK_ACCEPTED"


class Cancellation(StrEnum):
    """Whether cancellation was requested before or after a possible dispatch."""

    NONE = "NONE"
    BEFORE_DISPATCH = "BEFORE_DISPATCH"
    AFTER_POSSIBLE_DISPATCH = "AFTER_POSSIBLE_DISPATCH"


class PreDispatchRejection(StrEnum):
    """Whether a pre-dispatch check refused the next write."""

    NONE = "NONE"
    REJECTED = "REJECTED"


class ActionResolution(StrEnum):
    """Overall action status derived from the independent outcome axes."""

    OPEN = "OPEN"
    IN_DOUBT = "IN_DOUBT"
    DISPUTED = "DISPUTED"
    VERIFIED = "VERIFIED"
    ALREADY_SATISFIED = "ALREADY_SATISFIED"
    APPLIED_GOAL_NOT_MET = "APPLIED_GOAL_NOT_MET"
    APPLIED_UNVERIFIED = "APPLIED_UNVERIFIED"
    NOT_APPLIED = "NOT_APPLIED"
    REJECTED = "REJECTED"
    CANCELLED = "CANCELLED"
    CLOSED_BY_OPERATOR = "CLOSED_BY_OPERATOR"


class OutcomeRuleError(_RuleError):
    """Report a violated outcome rule."""


@dataclass(frozen=True, slots=True)
class AttemptAssessment:
    """The current delivery, outcome and basis for one attempt."""

    delivery: DeliveryStatus
    outcome: AttemptOutcome
    basis: AssessmentBasis

    def __post_init__(self) -> None:
        """Check the attempt shape against A-1 through A-4."""
        _require_type(self.delivery, DeliveryStatus, "delivery")
        _require_type(self.outcome, AttemptOutcome, "outcome")
        _require_type(self.basis, AssessmentBasis, "basis")

        undispatched = self.outcome is AttemptOutcome.NOT_DISPATCHED
        if not (
            undispatched
            == (self.delivery is DeliveryStatus.NOT_SENT)
            == (self.basis is AssessmentBasis.DISPATCH_GUARD)
        ):
            raise OutcomeRuleError("A-1", "non-dispatch requires NOT_SENT and DISPATCH_GUARD")
        match self.outcome:
            case AttemptOutcome.NOT_DISPATCHED:
                return
            case AttemptOutcome.CONFIRMED_NOT_APPLIED:
                if self.basis is not AssessmentBasis.TRUSTED_EVIDENCE or self.delivery not in (
                    DeliveryStatus.REJECTED,
                    DeliveryStatus.CANCELLED,
                    DeliveryStatus.EXPIRED,
                ):
                    raise OutcomeRuleError("A-2", "non-application needs trusted final evidence")
            case AttemptOutcome.CONFIRMED_APPLIED:
                if self.basis is not AssessmentBasis.TRUSTED_EVIDENCE or self.delivery in (
                    DeliveryStatus.REJECTED,
                    DeliveryStatus.CANCELLED,
                ):
                    raise OutcomeRuleError("A-3", "application needs compatible trusted evidence")
            case AttemptOutcome.UNKNOWN:
                if self.basis not in (
                    AssessmentBasis.NO_CONCLUSIVE_EVIDENCE,
                    AssessmentBasis.CONFLICTING_EVIDENCE,
                ):
                    raise OutcomeRuleError("A-4", "unknown outcomes require unresolved evidence")
            case _:
                assert_never(self.outcome)


@dataclass(frozen=True, slots=True)
class ActionAxes:
    """The complete set of inputs to action resolution and write permission."""

    action_kind: ActionKind
    retry_safety: RetrySafety
    idempotency_window: IdempotencyWindow
    goal_verifiable: bool
    attestation: OperatorAttestation
    rejection: PreDispatchRejection
    cancellation: Cancellation
    verification: GoalVerification
    history: WriteHistoryOutcome
    has_unresolved_attempt: bool
    has_conflicting_attempt: bool
    latest_operation_settled: bool
    budget_remaining: bool

    def __post_init__(self) -> None:
        """Enforce V-10 through V-18 and V-22 before any decision uses these axes."""
        _require_type(self.action_kind, ActionKind, "action_kind")
        _require_type(self.retry_safety, RetrySafety, "retry_safety")
        _require_type(self.idempotency_window, IdempotencyWindow, "idempotency_window")
        _require_type(self.goal_verifiable, bool, "goal_verifiable")
        _require_type(self.attestation, OperatorAttestation, "attestation")
        _require_type(self.rejection, PreDispatchRejection, "rejection")
        _require_type(self.cancellation, Cancellation, "cancellation")
        _require_type(self.verification, GoalVerification, "verification")
        _require_type(self.history, WriteHistoryOutcome, "history")
        _require_type(self.has_unresolved_attempt, bool, "has_unresolved_attempt")
        _require_type(self.has_conflicting_attempt, bool, "has_conflicting_attempt")
        _require_type(self.latest_operation_settled, bool, "latest_operation_settled")
        _require_type(self.budget_remaining, bool, "budget_remaining")

        no_dispatch = self.history is WriteHistoryOutcome.NO_WRITE_DISPATCHED
        verification = self.verification
        if verification is GoalVerification.ALREADY_SATISFIED and not (
            self.action_kind is ActionKind.STATE and no_dispatch and self.goal_verifiable
        ):
            raise OutcomeRuleError("V-10", "already satisfied requires a verifiable unsent state")
        if no_dispatch and verification in (
            GoalVerification.VERIFIED,
            GoalVerification.NOT_SATISFIED,
            GoalVerification.INCONCLUSIVE,
        ):
            raise OutcomeRuleError("V-11", "this verification requires a dispatched attempt")
        if self.action_kind is ActionKind.EFFECT and (
            verification in (GoalVerification.ALREADY_SATISFIED, GoalVerification.NOT_SATISFIED)
            or (
                verification is GoalVerification.VERIFIED
                and self.history is not WriteHistoryOutcome.CONFIRMED_APPLIED
            )
        ):
            raise OutcomeRuleError("V-12", "effect verification requires confirmed application")
        if (verification is GoalVerification.UNVERIFIABLE) == self.goal_verifiable:
            raise OutcomeRuleError("V-13", "verification must reflect goal verifiability")
        if (self.history is WriteHistoryOutcome.UNKNOWN and not self.has_unresolved_attempt) or (
            self.has_unresolved_attempt
            and (no_dispatch or self.history is WriteHistoryOutcome.ALL_CONFIRMED_NOT_APPLIED)
        ):
            raise OutcomeRuleError("V-14", "unresolved attempt flag disagrees with history")
        if self.has_conflicting_attempt and not self.has_unresolved_attempt:
            raise OutcomeRuleError("V-15", "a conflicting attempt is unresolved")
        if (
            self.rejection is PreDispatchRejection.REJECTED
            and self.cancellation is Cancellation.BEFORE_DISPATCH
        ):
            raise OutcomeRuleError("V-16", "pre-dispatch cancellation and rejection are exclusive")
        if self.cancellation is not Cancellation.NONE and (
            (self.cancellation is Cancellation.BEFORE_DISPATCH) != no_dispatch
        ):
            raise OutcomeRuleError("V-17", "cancellation timing must agree with dispatch history")
        if (no_dispatch and not self.budget_remaining) or (
            not no_dispatch
            and self.retry_safety is RetrySafety.NEVER_RETRY
            and self.budget_remaining
        ):
            raise OutcomeRuleError("V-18", "remaining budget disagrees with dispatch history")
        if no_dispatch and self.latest_operation_settled:
            raise OutcomeRuleError("V-22", "a settled operation requires a dispatched attempt")


def derive_attribution(verification: GoalVerification, history: WriteHistoryOutcome) -> Attribution:
    """Derive attribution from goal verification and write history under §4.3."""
    _require_type(verification, GoalVerification, "verification")
    _require_type(history, WriteHistoryOutcome, "history")
    match verification:
        case GoalVerification.ALREADY_SATISFIED:
            return Attribution.NOT_OURS
        case GoalVerification.VERIFIED:
            match history:
                case WriteHistoryOutcome.CONFIRMED_APPLIED:
                    return Attribution.ATTRIBUTED
                case WriteHistoryOutcome.ALL_CONFIRMED_NOT_APPLIED:
                    return Attribution.NOT_OURS
                case WriteHistoryOutcome.UNKNOWN:
                    return Attribution.UNATTRIBUTED
                case WriteHistoryOutcome.NO_WRITE_DISPATCHED:
                    return Attribution.NOT_APPLICABLE
            assert_never(history)
        case (
            GoalVerification.NOT_CHECKED
            | GoalVerification.NOT_SATISFIED
            | GoalVerification.INCONCLUSIVE
            | GoalVerification.DISPUTED
            | GoalVerification.UNVERIFIABLE
        ):
            return Attribution.NOT_APPLICABLE
    assert_never(verification)


def write_permitted(axes: ActionAxes) -> bool:
    """Apply the recovery decision and the independent write stops in §5.2."""
    recovery = decide_after_attempt(
        RecoveryContext(axes.history, axes.retry_safety, axes.idempotency_window)
    )
    return (
        recovery.permits_write
        and axes.attestation is OperatorAttestation.NONE
        and axes.rejection is PreDispatchRejection.NONE
        and axes.cancellation is Cancellation.NONE
        and axes.verification
        not in (
            GoalVerification.DISPUTED,
            GoalVerification.VERIFIED,
            GoalVerification.ALREADY_SATISFIED,
        )
        and not axes.has_conflicting_attempt
        and axes.budget_remaining
        and (
            recovery.kind is not DecisionKind.RETRY_SAME_OPERATION_KEY
            or not axes.latest_operation_settled
        )
    )


@dataclass(frozen=True, slots=True)
class ResolutionResult:
    """The resolved status and the first matching §5.3 row."""

    resolution: ActionResolution
    row: str

    def __post_init__(self) -> None:
        """Require a resolution enum and a row in the derivation table."""
        _require_type(self.resolution, ActionResolution, "resolution")
        _require_type(self.row, str, "row")
        if self.row not in tuple(f"R{number}" for number in range(1, 15)):
            raise OutcomeRuleError("§5.3", "row must be R1 through R14")


def derive_resolution(axes: ActionAxes) -> ResolutionResult:
    """Select the first matching §5.3 row for valid action axes."""
    if axes.attestation is not OperatorAttestation.NONE:
        return ResolutionResult(ActionResolution.CLOSED_BY_OPERATOR, "R1")
    if axes.history is WriteHistoryOutcome.NO_WRITE_DISPATCHED:
        if axes.rejection is PreDispatchRejection.REJECTED:
            return ResolutionResult(ActionResolution.REJECTED, "R2")
        if axes.cancellation is Cancellation.BEFORE_DISPATCH:
            return ResolutionResult(ActionResolution.CANCELLED, "R3")
    if axes.verification is GoalVerification.DISPUTED:
        return ResolutionResult(ActionResolution.DISPUTED, "R4")
    if axes.has_conflicting_attempt:
        return ResolutionResult(ActionResolution.DISPUTED, "R5")
    if axes.verification is GoalVerification.ALREADY_SATISFIED:
        return ResolutionResult(ActionResolution.ALREADY_SATISFIED, "R6")
    if axes.has_unresolved_attempt:
        return ResolutionResult(ActionResolution.IN_DOUBT, "R7")
    if axes.verification is GoalVerification.VERIFIED:
        return ResolutionResult(ActionResolution.VERIFIED, "R8")
    match axes.history:
        case WriteHistoryOutcome.NO_WRITE_DISPATCHED:
            return ResolutionResult(ActionResolution.OPEN, "R9")
        case WriteHistoryOutcome.CONFIRMED_APPLIED:
            if axes.verification is GoalVerification.NOT_SATISFIED:
                return ResolutionResult(ActionResolution.APPLIED_GOAL_NOT_MET, "R10")
            if axes.verification is GoalVerification.UNVERIFIABLE:
                return ResolutionResult(ActionResolution.APPLIED_UNVERIFIED, "R11")
            return ResolutionResult(ActionResolution.IN_DOUBT, "R12")
        case WriteHistoryOutcome.ALL_CONFIRMED_NOT_APPLIED:
            if write_permitted(axes):
                return ResolutionResult(ActionResolution.OPEN, "R13")
            return ResolutionResult(ActionResolution.NOT_APPLIED, "R14")
        case WriteHistoryOutcome.UNKNOWN:
            raise OutcomeRuleError("V-14", "unknown history must have matched R7")
    assert_never(axes.history)


def is_terminal(resolution: ActionResolution) -> bool:
    """Return whether §5.4 marks this resolution terminal."""
    _require_type(resolution, ActionResolution, "resolution")
    match resolution:
        case ActionResolution.OPEN | ActionResolution.IN_DOUBT | ActionResolution.DISPUTED:
            return False
        case (
            ActionResolution.VERIFIED
            | ActionResolution.ALREADY_SATISFIED
            | ActionResolution.APPLIED_GOAL_NOT_MET
            | ActionResolution.APPLIED_UNVERIFIED
            | ActionResolution.NOT_APPLIED
            | ActionResolution.REJECTED
            | ActionResolution.CANCELLED
            | ActionResolution.CLOSED_BY_OPERATOR
        ):
            return True
    assert_never(resolution)


def attestation_accepted(axes: ActionAxes) -> bool:
    """Check §4.4 eligibility for an operator statement."""
    return axes.attestation is OperatorAttestation.NONE and not is_terminal(
        derive_resolution(axes).resolution
    )


def with_attestation(axes: ActionAxes, attestation: OperatorAttestation) -> ActionAxes:
    """Record an eligible operator statement without changing the machine axes."""
    _require_type(attestation, OperatorAttestation, "attestation")
    if attestation is OperatorAttestation.NONE or not attestation_accepted(axes):
        raise OutcomeRuleError("§4.4", "operator attestation refused")
    return replace(axes, attestation=attestation)
