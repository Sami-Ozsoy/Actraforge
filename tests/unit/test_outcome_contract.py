"""Cross-check the outcome model against the rev 4 tables and invariants."""

import re
from collections.abc import Callable
from dataclasses import fields, replace
from enum import StrEnum
from itertools import product
from pathlib import Path
from typing import cast

import pytest

from actraforge.domain import (
    ActionAxes,
    ActionKind,
    ActionResolution,
    AssessmentBasis,
    AttemptAssessment,
    AttemptOutcome,
    Attribution,
    Cancellation,
    DecisionKind,
    DeliveryStatus,
    GoalVerification,
    IdempotencyWindow,
    OperatorAttestation,
    OutcomeRuleError,
    PreDispatchRejection,
    ResolutionResult,
    RetrySafety,
    WriteHistoryOutcome,
    derive_attribution,
    derive_resolution,
    is_terminal,
    write_permitted,
)
from actraforge.domain.outcome import (
    attestation_accepted,
    with_attestation,
)
from actraforge.domain.recovery import (
    RecoveryContext,
    decide_after_attempt,
)

PATH = Path(__file__).resolve().parents[2] / "docs/contracts/OUTCOME_SEMANTICS.md"
BOOL = (False, True)
AXIS_DOMAINS = (
    tuple(ActionKind),
    tuple(RetrySafety),
    tuple(IdempotencyWindow),
    BOOL,
    tuple(OperatorAttestation),
    tuple(PreDispatchRejection),
    tuple(Cancellation),
    tuple(GoalVerification),
    tuple(WriteHistoryOutcome),
    BOOL,
    BOOL,
    BOOL,
    BOOL,
)
COLUMN_DOMAINS: tuple[tuple[StrEnum | bool, ...], ...] = (*AXIS_DOMAINS[4:11], BOOL)
type AxesInputs = tuple[
    ActionKind,
    RetrySafety,
    IdempotencyWindow,
    bool,
    OperatorAttestation,
    PreDispatchRejection,
    Cancellation,
    GoalVerification,
    WriteHistoryOutcome,
    bool,
    bool,
    bool,
    bool,
]
type Column = frozenset[StrEnum | bool]
type Row = tuple[str, tuple[Column, ...], ActionResolution]


def _table(header: str, source: str) -> list[list[str]]:
    lines = iter(source.splitlines())
    assert any(line.startswith(header) for line in lines), header
    assert next(lines).startswith("| ---")
    rows = []
    for line in lines:
        if not line.startswith("|"):
            break
        rows.append([cell.strip() for cell in line.split("|")[1:-1]])
    assert rows
    return rows


@pytest.mark.parametrize(
    ("section", "enum_type"),
    [
        ("3.1", DeliveryStatus),
        ("3.3", AssessmentBasis),
        ("4.2", GoalVerification),
        ("4.3", Attribution),
        ("4.4", OperatorAttestation),
        ("4.5", Cancellation),
        ("4.6", PreDispatchRejection),
        ("5.4", ActionResolution),
    ],
)
def test_outcome_enum_tables(section: str, enum_type: type[StrEnum]) -> None:
    source = PATH.read_text(encoding="utf-8")
    section_source = re.split(r"^#{2,3} ", source, flags=re.M)
    (body,) = [part for part in section_source if part.startswith(section + " ")]
    names = [row[0].strip("`") for row in _table("| Member |", body)]
    assert [member.name for member in enum_type] == names
    assert [member.value for member in enum_type] == names


def _parse_column(cell: str, domain: tuple[StrEnum | bool, ...]) -> Column:
    if cell == "*":
        return frozenset(domain)
    tokens = cell.split(", ")
    assert all(re.fullmatch(r"`(?:[A-Z_]+|true|false)`", token) for token in tokens)
    members = {
        member.name if isinstance(member, StrEnum) else str(member).lower(): member
        for member in domain
    }
    return frozenset(members[token[1:-1]] for token in tokens)


def _parse_resolution_rows(source: str) -> list[Row]:
    rows = _table(
        "| # | Attestation | Rejection | Cancellation | Verification | History | Unresolved | "
        "Conflicting | Write permitted | Resolution |",
        source,
    )
    assert [row[0] for row in rows] == [f"R{number}" for number in range(1, 15)]
    return [
        (
            number,
            tuple(
                _parse_column(cell, domain)
                for cell, domain in zip(cells, COLUMN_DOMAINS, strict=True)
            ),
            ActionResolution[resolution[1:-1]],
        )
        for number, *cells, resolution in rows
    ]


def _valid_axes(
    kind: ActionKind,
    retry: RetrySafety,
    window: IdempotencyWindow,
    verifiable: bool,
    attestation: OperatorAttestation,
    rejection: PreDispatchRejection,
    cancellation: Cancellation,
    verification: GoalVerification,
    history: WriteHistoryOutcome,
    unresolved: bool,
    conflicting: bool,
    settled: bool,
    budget: bool,
) -> bool:
    unsent = history is WriteHistoryOutcome.NO_WRITE_DISPATCHED
    return all(
        (
            # V-10 and V-11 select the possible history for each verification state.
            verification is not GoalVerification.ALREADY_SATISFIED
            or (kind is ActionKind.STATE and unsent and verifiable),
            not unsent
            or verification
            in (
                GoalVerification.NOT_CHECKED,
                GoalVerification.ALREADY_SATISFIED,
                GoalVerification.DISPUTED,
                GoalVerification.UNVERIFIABLE,
            ),
            # V-12 limits EFFECT verification to outcomes linked to the action.
            kind is ActionKind.STATE
            or verification
            in (
                GoalVerification.NOT_CHECKED,
                GoalVerification.INCONCLUSIVE,
                GoalVerification.DISPUTED,
                GoalVerification.UNVERIFIABLE,
            )
            or (
                verification is GoalVerification.VERIFIED
                and history is WriteHistoryOutcome.CONFIRMED_APPLIED
            ),
            verifiable == (verification is not GoalVerification.UNVERIFIABLE),  # V-13
            history is WriteHistoryOutcome.CONFIRMED_APPLIED
            or unresolved == (history is WriteHistoryOutcome.UNKNOWN),  # V-14
            unresolved or not conflicting,  # V-15
            rejection is PreDispatchRejection.NONE
            or cancellation is not Cancellation.BEFORE_DISPATCH,
            cancellation
            in (
                Cancellation.NONE,
                Cancellation.BEFORE_DISPATCH if unsent else Cancellation.AFTER_POSSIBLE_DISPATCH,
            ),
            budget if unsent else (not budget or retry is not RetrySafety.NEVER_RETRY),  # V-18
            not settled or not unsent,  # V-22
        )
    )


def _expected_write(axes: ActionAxes) -> bool:
    prior_attempts_allow_write = (
        axes.history is WriteHistoryOutcome.NO_WRITE_DISPATCHED
        or (
            axes.history is WriteHistoryOutcome.ALL_CONFIRMED_NOT_APPLIED
            and axes.retry_safety is not RetrySafety.NEVER_RETRY
        )
        or (
            axes.history is WriteHistoryOutcome.UNKNOWN
            and axes.retry_safety is RetrySafety.IDEMPOTENT_WITH_KEY
            and axes.idempotency_window is IdempotencyWindow.OPEN
            and not axes.latest_operation_settled
        )
    )
    return all(
        (
            prior_attempts_allow_write,
            axes.attestation is OperatorAttestation.NONE,
            axes.rejection is PreDispatchRejection.NONE,
            axes.cancellation is Cancellation.NONE,
            axes.verification
            in (
                GoalVerification.NOT_CHECKED,
                GoalVerification.NOT_SATISFIED,
                GoalVerification.INCONCLUSIVE,
                GoalVerification.UNVERIFIABLE,
            ),
            not axes.has_conflicting_attempt,
            axes.budget_remaining,
        )
    )


def _assert_attestation(axes: ActionAxes, terminal: bool, attribution: Attribution) -> None:
    accepted = not terminal and axes.attestation is OperatorAttestation.NONE
    assert attestation_accepted(axes) is accepted
    for statement in OperatorAttestation:
        if statement is OperatorAttestation.NONE:
            continue
        if not accepted:
            with pytest.raises(OutcomeRuleError, match=r"§4\.4"):
                with_attestation(axes, statement)
            continue
        recorded = with_attestation(axes, statement)
        assert recorded.attestation is statement
        assert replace(recorded, attestation=OperatorAttestation.NONE) == axes
        assert derive_attribution(recorded.verification, recorded.history) is attribution
        assert derive_resolution(recorded) == ResolutionResult(
            ActionResolution.CLOSED_BY_OPERATOR, "R1"
        )
        assert not write_permitted(recorded)


def test_v10_to_v22_and_resolution_table_over_all_axes() -> None:
    """Check §8 verification, resolution, cancellation, attribution and attestation invariants."""
    source = PATH.read_text(encoding="utf-8")
    rows = _parse_resolution_rows(source)
    terminal_by_resolution = {
        ActionResolution[name.strip("`")]: terminal == "yes"
        for name, terminal, _ in _table("| Member | Terminal |", source)
    }
    total = valid = 0
    reached = set()
    for combination in product(*AXIS_DOMAINS):
        inputs = cast(AxesInputs, combination)
        total += 1
        if not _valid_axes(*inputs):
            with pytest.raises(OutcomeRuleError, match=r"V-(?:1[0-8]|22)"):
                ActionAxes(*inputs)
            continue
        valid += 1
        axes = ActionAxes(*inputs)
        permitted = write_permitted(axes)
        columns = (*inputs[4:11], permitted)
        number, expected = next(
            (number, resolution)
            for number, allowed, resolution in rows
            if all(value in choices for value, choices in zip(columns, allowed, strict=True))
        )
        actual = derive_resolution(axes)
        resolution = actual.resolution
        assert (actual.row, resolution) == (number, expected), inputs
        reached.add(number)
        terminal = terminal_by_resolution[resolution]
        assert is_terminal(resolution) is terminal

        attribution = derive_attribution(axes.verification, axes.history)
        _assert_attestation(axes, terminal, attribution)
        unsent = axes.history is WriteHistoryOutcome.NO_WRITE_DISPATCHED
        if not unsent:
            recovery = decide_after_attempt(
                RecoveryContext(axes.history, axes.retry_safety, axes.idempotency_window)
            )
            same_key_retry = recovery.kind is DecisionKind.RETRY_SAME_OPERATION_KEY
            flipped = replace(axes, latest_operation_settled=not axes.latest_operation_settled)
            assert not (permitted and axes.latest_operation_settled and same_key_retry), (
                "§8: a settled operation cannot be resent"
            )
            assert write_permitted(flipped) is permitted or same_key_retry, (
                "§8: only same-key resend permission can change"
            )
            assert derive_resolution(flipped) == actual, "§8: settlement cannot change resolution"
        assert permitted is _expected_write(axes)
        assert resolution is not ActionResolution.VERIFIED or (
            not axes.has_unresolved_attempt
            and not unsent
            and axes.verification is GoalVerification.VERIFIED
        )
        assert (
            not (terminal and axes.has_unresolved_attempt)
            or resolution is ActionResolution.CLOSED_BY_OPERATOR
        )
        assert not permitted or resolution in (ActionResolution.OPEN, ActionResolution.IN_DOUBT)
        assert number != "R9" or permitted
        assert number not in ("R2", "R3", "R6") or unsent
        assert (
            resolution is not ActionResolution.ALREADY_SATISFIED
            or attribution is Attribution.NOT_OURS
        )
        if (
            axes.cancellation is Cancellation.AFTER_POSSIBLE_DISPATCH
            and axes.has_unresolved_attempt
        ):
            assert not permitted
            assert derive_resolution(replace(axes, cancellation=Cancellation.NONE)) == actual
    assert (total, valid) == (516_096, 41_328)
    assert reached == {row for row, _, _ in rows}


def test_v19_attribution_holds_exactly_when() -> None:
    for verification, history in product(GoalVerification, WriteHistoryOutcome):
        if verification is GoalVerification.ALREADY_SATISFIED:
            expected = Attribution.NOT_OURS
        elif verification is GoalVerification.VERIFIED:
            expected = {
                WriteHistoryOutcome.CONFIRMED_APPLIED: Attribution.ATTRIBUTED,
                WriteHistoryOutcome.ALL_CONFIRMED_NOT_APPLIED: Attribution.NOT_OURS,
                WriteHistoryOutcome.UNKNOWN: Attribution.UNATTRIBUTED,
                WriteHistoryOutcome.NO_WRITE_DISPATCHED: Attribution.NOT_APPLICABLE,
            }[history]
        else:
            expected = Attribution.NOT_APPLICABLE
        assert derive_attribution(verification, history) is expected


def test_a1_through_a4_over_all_assessment_combinations() -> None:
    terminal_rejections = {
        DeliveryStatus.REJECTED,
        DeliveryStatus.CANCELLED,
        DeliveryStatus.EXPIRED,
    }
    valid_bases = {
        AttemptOutcome.NOT_DISPATCHED: {AssessmentBasis.DISPATCH_GUARD},
        AttemptOutcome.CONFIRMED_APPLIED: {AssessmentBasis.TRUSTED_EVIDENCE},
        AttemptOutcome.CONFIRMED_NOT_APPLIED: {AssessmentBasis.TRUSTED_EVIDENCE},
        AttemptOutcome.UNKNOWN: {
            AssessmentBasis.NO_CONCLUSIVE_EVIDENCE,
            AssessmentBasis.CONFLICTING_EVIDENCE,
        },
    }
    valid_deliveries = {
        AttemptOutcome.NOT_DISPATCHED: {DeliveryStatus.NOT_SENT},
        AttemptOutcome.CONFIRMED_APPLIED: set(DeliveryStatus)
        - {
            DeliveryStatus.NOT_SENT,
            DeliveryStatus.REJECTED,
            DeliveryStatus.CANCELLED,
        },
        AttemptOutcome.CONFIRMED_NOT_APPLIED: terminal_rejections,
        AttemptOutcome.UNKNOWN: set(DeliveryStatus) - {DeliveryStatus.NOT_SENT},
    }
    total = valid = 0
    for delivery, outcome, basis in product(DeliveryStatus, AttemptOutcome, AssessmentBasis):
        total += 1
        if basis in valid_bases[outcome] and delivery in valid_deliveries[outcome]:
            assert AttemptAssessment(delivery, outcome, basis).outcome is outcome
            valid += 1
        else:
            with pytest.raises(OutcomeRuleError, match=r"A-[1-4]"):
                AttemptAssessment(delivery, outcome, basis)
    assert (total, valid) == (128, 23)


UNSENT_AXES = ActionAxes(
    action_kind=ActionKind.STATE,
    retry_safety=RetrySafety.RECONCILE_FIRST,
    idempotency_window=IdempotencyWindow.NOT_APPLICABLE,
    goal_verifiable=True,
    attestation=OperatorAttestation.NONE,
    rejection=PreDispatchRejection.NONE,
    cancellation=Cancellation.NONE,
    verification=GoalVerification.NOT_CHECKED,
    history=WriteHistoryOutcome.NO_WRITE_DISPATCHED,
    has_unresolved_attempt=False,
    has_conflicting_attempt=False,
    latest_operation_settled=False,
    budget_remaining=True,
)


def test_v22_settled_operation_requires_a_dispatch() -> None:
    """V-22 rejects the settled flag as the only invalid input."""
    with pytest.raises(OutcomeRuleError, match=r"V-22"):
        replace(UNSENT_AXES, latest_operation_settled=True)


def test_outcome_dataclasses_are_type_strict() -> None:
    axes = UNSENT_AXES
    assessment = AttemptAssessment(
        DeliveryStatus.NOT_SENT, AttemptOutcome.NOT_DISPATCHED, AssessmentBasis.DISPATCH_GUARD
    )
    result = ResolutionResult(ActionResolution.OPEN, "R9")
    for record in (axes, assessment, result):
        for field in fields(record):
            value = getattr(record, field.name)
            if isinstance(value, StrEnum):
                foreign = (
                    Cancellation.NONE
                    if type(value) is not Cancellation
                    else OperatorAttestation.NONE
                )
                bad_values: tuple[object, ...] = (value.value, foreign)
            elif type(value) is bool:
                bad_values = (int(value),)
            else:
                bad_values = (True, OperatorAttestation.NONE)
            for invalid in bad_values:
                kwargs = {item.name: getattr(record, item.name) for item in fields(record)}
                kwargs[field.name] = invalid
                with pytest.raises(TypeError):
                    cast(Callable[..., object], type(record))(**kwargs)
    with pytest.raises(OutcomeRuleError, match=r"§4\.4"):
        with_attestation(axes, OperatorAttestation.NONE)
    with pytest.raises(TypeError):
        with_attestation(axes, cast(OperatorAttestation, "RISK_ACCEPTED"))
