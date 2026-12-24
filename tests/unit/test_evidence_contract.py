"""Check the rev 3 evidence shape without evaluating the evidence itself."""

import re
from collections.abc import Callable
from dataclasses import fields, replace
from enum import StrEnum
from itertools import product
from pathlib import Path
from typing import cast

import pytest

from actraforge.domain import (
    MISSING,
    UNREPRESENTABLE,
    AdvisoryReason,
    AttemptRecord,
    ChannelKind,
    Correlation,
    CorrelationKind,
    EvidenceAssertion,
    EvidenceKind,
    EvidenceRecord,
    EvidenceRuleError,
    EvidenceSource,
    ObservationWindow,
    ResourceKey,
    StateObject,
    TrustLevel,
)
from actraforge.domain.evidence import (
    KIND_MATRIX,
)

PATH = Path(__file__).resolve().parents[2] / "docs/contracts/EVIDENCE_MODEL.md"
V1_HASH = "v1:sha256:" + "a0" * 32
SOURCE = EvidenceSource("target", ChannelKind.TARGET_EXCHANGE, True)
UNLINKED = Correlation(CorrelationKind.NONE, None)
RESPONSE = EvidenceRecord(
    "e-1",
    None,
    "t-1",
    None,
    SOURCE,
    TrustLevel.TRUSTED,
    frozenset(),
    EvidenceKind.TARGET_RESPONSE,
    UNLINKED,
    EvidenceAssertion.ACCEPTED,
    MISSING,
    None,
    None,
    ObservationWindow(None, 10),
    10,
    V1_HASH,
    "content/1",
)
STATE_READ = replace(
    RESPONSE,
    source=EvidenceSource("reader", ChannelKind.TARGET_QUERY, True),
    kind=EvidenceKind.STATE_READ,
    assertion=None,
    state=StateObject((("marker", UNREPRESENTABLE),)),
)
ATTEMPT = AttemptRecord("a-1", "action-1", 1, "operation-1", 100, None, V1_HASH)


def _matrix() -> dict[EvidenceKind, tuple[frozenset[ChannelKind], frozenset[EvidenceAssertion]]]:
    source = PATH.read_text(encoding="utf-8")
    lines = iter(source.splitlines())
    assert any(line.startswith("| `EvidenceKind` | Level |") for line in lines)
    assert next(lines).startswith("| ---")
    matrix = {}
    ordered_assertions: dict[EvidenceAssertion, None] = {}
    for line in lines:
        if not line.startswith("|"):
            break
        kind, level, channels, assertions = (cell.strip() for cell in line.split("|")[1:-1])
        members = (
            [EvidenceAssertion[token] for token in re.findall(r"`([A-Z_]+)`", assertions)]
            if not assertions.startswith("none:")
            else []
        )
        ordered_assertions.update(dict.fromkeys(members))
        matrix[EvidenceKind[kind.strip("`")]] = (
            frozenset(ChannelKind[token] for token in re.findall(r"`([A-Z_]+)`", channels)),
            frozenset(members),
        )
        assert level == ("goal" if kind == "`STATE_READ`" else "operation")
    assert list(matrix) == list(EvidenceKind)
    assert list(ordered_assertions) == list(EvidenceAssertion)
    return matrix


def test_evidence_kind_matrix_matches_section_41() -> None:
    assert _matrix() == KIND_MATRIX


def test_evidence_channel_and_trust_enums() -> None:
    source = PATH.read_text(encoding="utf-8")
    channels = source.split("`ChannelKind`:", 1)[1].split("### 3.2", 1)[0]
    reasons = source.split("`AdvisoryReason` has", 1)[1].split("Consequences:", 1)[0]
    correlations = source.split("| `CorrelationKind` |", 1)[1].split("### 5.1", 1)[0]
    assert [member.value for member in ChannelKind] == re.findall(
        r"^\| `([A-Z_]+)`", channels, re.M
    )
    assert [member.value for member in AdvisoryReason] == re.findall(r"`([A-Z_]+)`", reasons)
    assert [member.value for member in CorrelationKind] == re.findall(
        r"^\| `([A-Z_]+)`", correlations, re.M
    )
    assert [member.value for member in TrustLevel] == ["TRUSTED", "ADVISORY"]


def test_inv12_t2_section5_and_assertion_shape_over_the_full_matrix() -> None:
    matrix = _matrix()
    reason_sets: tuple[frozenset[AdvisoryReason], ...] = (
        frozenset(),
        frozenset({AdvisoryReason.NOT_AUTHORITATIVE}),
        frozenset({AdvisoryReason.CHANNEL_NOT_ALLOWED}),
        frozenset({AdvisoryReason.CHANNEL_NOT_ALLOWED, AdvisoryReason.NOT_ADAPTER_INGESTED}),
    )
    correlations = (
        Correlation(CorrelationKind.REQUEST_BOUND, "attempt-1"),
        Correlation(CorrelationKind.OPERATION_KEY, "operation-1"),
        Correlation(CorrelationKind.RESOURCE_KEY, ResourceKey("t-1", "device", "dev-1")),
        UNLINKED,
    )
    total = valid = 0
    for kind, channel, assertion, trust, reasons, correlation in product(
        EvidenceKind, ChannelKind, (None, *EvidenceAssertion), TrustLevel, reason_sets, correlations
    ):
        total += 1
        read = kind is EvidenceKind.STATE_READ
        allowed_channels, allowed_assertions = matrix[kind]
        may_build = (
            (assertion is None if read else assertion in allowed_assertions)
            and (trust is TrustLevel.ADVISORY if reasons else trust is TrustLevel.TRUSTED)
            and (channel in allowed_channels or AdvisoryReason.CHANNEL_NOT_ALLOWED in reasons)
            # §5 binds an attempt only to the response on its own write exchange.
            and (channel is ChannelKind.TARGET_EXCHANGE or correlation.kind != "REQUEST_BOUND")
        )
        if (
            channel in (ChannelKind.AGENT_INTERFACE, ChannelKind.OTHER)
            and trust is TrustLevel.TRUSTED
        ):
            assert not may_build
        args = (
            "e-1",
            None,
            "t-1",
            None,
            EvidenceSource("target", channel, True),
            trust,
            reasons,
            kind,
            correlation,
            assertion,
            0 if read else MISSING,
            None,
            "device.restart" if kind is EvidenceKind.EFFECT_EVENT else None,
            ObservationWindow(0, 1),
            2,
            V1_HASH,
            "content/1",
        )
        if may_build:
            assert EvidenceRecord(*args).trust is trust
            valid += 1
        else:
            with pytest.raises(EvidenceRuleError):
                EvidenceRecord(*args)
    assert (total, valid) == (11_200, 724)


@pytest.mark.parametrize(
    ("base", "field", "invalid", "rule"),
    [
        (RESPONSE, "received_at", 9, "§6.1"),
        (RESPONSE, "advisory_reasons", frozenset({AdvisoryReason.NOT_AUTHORITATIVE}), "§3.2"),
        (RESPONSE, "trust", TrustLevel.ADVISORY, "§3.2"),
        (RESPONSE, "source", EvidenceSource("reader", ChannelKind.TARGET_QUERY, True), "T-2"),
        (RESPONSE, "source", replace(SOURCE, authenticated=False), "T-3"),
        (RESPONSE, "assertion", None, "§4.1"),
        (RESPONSE, "assertion", EvidenceAssertion.NEVER_EXECUTED, "§4.1"),
        (STATE_READ, "assertion", EvidenceAssertion.APPLIED, "§4.1"),
        (STATE_READ, "state", MISSING, "§2"),
        (RESPONSE, "state", None, "§2"),
        (RESPONSE, "state", True, "§2"),
        (RESPONSE, "state_version", 0, "E-8"),
        (STATE_READ, "state_version", -1, "E-8"),
        (RESPONSE, "effect_type", "unexpected", "E-7"),
        (RESPONSE, "tenant_id", None, "C-11"),
        (RESPONSE, "action_id", "action-1", "C-12"),
        (
            RESPONSE,
            "correlation",
            Correlation(CorrelationKind.RESOURCE_KEY, ResourceKey("t-2", "device", "dev-1")),
            "C-12",
        ),
        (RESPONSE, "source_event_id", "event-1", "C-9"),
        (RESPONSE, "content_hash", V1_HASH.upper(), "§2"),
    ],
)
def test_evidence_rule_minimal_violations(
    base: EvidenceRecord, field: str, invalid: object, rule: str
) -> None:
    with pytest.raises(EvidenceRuleError) as caught:
        _replace_untyped(base, field, invalid)
    assert caught.value.rule == rule
    assert rule in str(caught.value)


def _replace_untyped(record: EvidenceRecord, field: str, value: object) -> EvidenceRecord:
    record_fields = {key: getattr(record, key) for key in (item.name for item in fields(record))}
    record_fields[field] = value
    return cast(Callable[..., EvidenceRecord], EvidenceRecord)(**record_fields)


def test_section2_state_read_accepts_json_null() -> None:
    assert replace(STATE_READ, state=None).state is None


@pytest.mark.parametrize(
    "field", ["evidence_id", "content_ref", "tenant_id", "action_id", "source_event_id"]
)
def test_section2_evidence_rejects_empty_identifiers(field: str) -> None:
    pushed_status = replace(
        RESPONSE,
        kind=EvidenceKind.OPERATION_STATUS,
        source=replace(SOURCE, channel=ChannelKind.TARGET_PUSH),
        assertion=EvidenceAssertion.APPLIED,
        correlation=Correlation(CorrelationKind.OPERATION_KEY, "operation-1"),
        action_id="action-1",
        source_event_id="event-1",
    )
    with pytest.raises(EvidenceRuleError) as caught:
        _replace_untyped(pushed_status, field, "")
    assert caught.value.rule == "§2"


def test_section31_evidence_source_rejects_empty_identifier() -> None:
    with pytest.raises(EvidenceRuleError) as caught:
        replace(SOURCE, source_id="")
    assert caught.value.rule == "§3.1"


def test_e7_effect_type_and_e8_null_state_are_independent_of_absence() -> None:
    read = replace(STATE_READ, state=None, state_version=0)
    assert read.state is None
    assert read.assertion is None
    event = replace(
        STATE_READ,
        kind=EvidenceKind.EFFECT_EVENT,
        state=MISSING,
        assertion=EvidenceAssertion.EFFECT_OCCURRED,
        effect_type="device.restart",
    )
    assert event.effect_type == "device.restart"
    with pytest.raises(EvidenceRuleError, match="E-7"):
        replace(event, effect_type=None)


def test_c9_c11_c12_push_ids_and_tenant_bound_links() -> None:
    linked = replace(
        STATE_READ,
        correlation=Correlation(
            CorrelationKind.RESOURCE_KEY, ResourceKey("t-1", "device", "dev-1")
        ),
        source=EvidenceSource("reader", ChannelKind.TARGET_PUSH, True),
        action_id="action-1",
        source_event_id="event-1",
    )
    assert linked.action_id == "action-1"
    unbound = replace(
        RESPONSE,
        trust=TrustLevel.ADVISORY,
        tenant_id=None,
        advisory_reasons=frozenset({AdvisoryReason.TENANT_UNBOUND}),
    )
    with pytest.raises(EvidenceRuleError, match="C-11"):
        replace(unbound, tenant_id="t-1")
    with pytest.raises(EvidenceRuleError, match="C-12"):
        replace(unbound, correlation=Correlation(CorrelationKind.OPERATION_KEY, "key"))
    with pytest.raises(EvidenceRuleError, match="C-12"):
        replace(unbound, action_id="action-1")


@pytest.mark.parametrize(
    ("kind", "valid", "invalid"),
    [
        (CorrelationKind.REQUEST_BOUND, "attempt", None),
        (CorrelationKind.OPERATION_KEY, "key", None),
        (CorrelationKind.RESOURCE_KEY, ResourceKey("t-1", "device", "d"), "key"),
        (CorrelationKind.NONE, None, "key"),
    ],
)
def test_section5_correlation_value_shapes(
    kind: CorrelationKind, valid: str | ResourceKey | None, invalid: str | ResourceKey | None
) -> None:
    assert Correlation(kind, valid).value == valid
    with pytest.raises(TypeError):
        Correlation(kind, invalid)
    if isinstance(valid, str):
        with pytest.raises(EvidenceRuleError, match="§5"):
            Correlation(kind, "")


@pytest.mark.parametrize("channel", [ChannelKind.TARGET_PUSH, ChannelKind.TARGET_QUERY])
@pytest.mark.parametrize(
    ("trust", "reasons"),
    [
        (TrustLevel.TRUSTED, frozenset()),
        (TrustLevel.ADVISORY, frozenset({AdvisoryReason.NOT_AUTHORITATIVE})),
    ],
)
def test_section5_c4_status_cannot_be_request_bound(
    channel: ChannelKind, trust: TrustLevel, reasons: frozenset[AdvisoryReason]
) -> None:
    with pytest.raises(EvidenceRuleError) as caught:
        replace(
            RESPONSE,
            kind=EvidenceKind.OPERATION_STATUS,
            source=replace(SOURCE, channel=channel),
            assertion=EvidenceAssertion.NEVER_EXECUTED,
            correlation=Correlation(CorrelationKind.REQUEST_BOUND, "attempt-1"),
            trust=trust,
            advisory_reasons=reasons,
        )
    assert caught.value.rule == "§5"


def test_section5_c4_write_response_can_be_request_bound() -> None:
    correlation = Correlation(CorrelationKind.REQUEST_BOUND, "attempt-1")
    response = replace(
        RESPONSE, assertion=EvidenceAssertion.REJECTED_DEFINITIVE, correlation=correlation
    )
    assert response.correlation == correlation


@pytest.mark.parametrize(
    ("attempt_id", "action_id", "operation_key"),
    [
        pytest.param("", ATTEMPT.action_id, ATTEMPT.operation_key, id="attempt_id"),
        pytest.param(ATTEMPT.attempt_id, "", ATTEMPT.operation_key, id="action_id"),
        pytest.param(ATTEMPT.attempt_id, ATTEMPT.action_id, "", id="operation_key"),
    ],
)
def test_section51_attempt_rejects_empty_identifiers(
    attempt_id: str, action_id: str, operation_key: str
) -> None:
    with pytest.raises(EvidenceRuleError) as caught:
        replace(ATTEMPT, attempt_id=attempt_id, action_id=action_id, operation_key=operation_key)
    assert caught.value.rule == "§5.1"


def test_section51_attempt_positive_number_hash_and_strict_timing() -> None:
    assert ATTEMPT.attempt_number == 1
    with pytest.raises(EvidenceRuleError, match=r"§5\.1"):
        replace(ATTEMPT, attempt_number=0)
    with pytest.raises(EvidenceRuleError, match=r"§5\.1"):
        replace(ATTEMPT, target_request_hash=V1_HASH[:-1])
    with pytest.raises(TypeError):
        replace(ATTEMPT, attempt_number=True)
    with pytest.raises(TypeError):
        replace(ATTEMPT, expires_at=True)


def test_section61_runtime_window_and_exact_types() -> None:
    assert ObservationWindow(3, 3).earliest == 3
    assert ObservationWindow(None, -1).earliest is None
    with pytest.raises(EvidenceRuleError, match=r"§6\.1"):
        ObservationWindow(4, 3)
    with pytest.raises(TypeError):
        ObservationWindow(True, 3)
    with pytest.raises(TypeError):
        ObservationWindow(None, False)
    with pytest.raises(TypeError):
        replace(SOURCE, authenticated=cast(bool, 1))
    for field in ("trust", "kind", "assertion"):
        member = getattr(RESPONSE, field)
        assert isinstance(member, StrEnum)
        for value in (member.value, CorrelationKind.NONE):
            with pytest.raises(TypeError):
                _replace_untyped(RESPONSE, field, value)
    with pytest.raises(TypeError):
        replace(STATE_READ, state_version=True)
    with pytest.raises(TypeError):
        replace(RESPONSE, received_at=True)
