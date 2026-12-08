"""Immutable evidence, dispatch intents, and the evidence kind matrix."""

from collections.abc import Mapping
from dataclasses import dataclass
from enum import StrEnum
from types import MappingProxyType
from typing import assert_never

from .action import MISSING, Missing, ResourceKey
from .canonical import CanonicalValueError, StateValue, _validate_value, is_v1_hash
from .declared import (
    EvidenceKind as EvidenceKind,
)
from .declared import (
    _require_collection,
    _require_optional_type,
    _require_type,
    _RuleError,
)


class ChannelKind(StrEnum):
    """Identify the channel on which the runtime received evidence."""

    TARGET_EXCHANGE = "TARGET_EXCHANGE"
    TARGET_QUERY = "TARGET_QUERY"
    TARGET_PUSH = "TARGET_PUSH"
    AGENT_INTERFACE = "AGENT_INTERFACE"
    OTHER = "OTHER"


class TrustLevel(StrEnum):
    """State whether evidence may participate in a machine assessment."""

    TRUSTED = "TRUSTED"
    ADVISORY = "ADVISORY"


class AdvisoryReason(StrEnum):
    """Record a failed evidence trust condition."""

    NOT_ADAPTER_INGESTED = "NOT_ADAPTER_INGESTED"
    CHANNEL_NOT_ALLOWED = "CHANNEL_NOT_ALLOWED"
    UNAUTHENTICATED = "UNAUTHENTICATED"
    NOT_AUTHORITATIVE = "NOT_AUTHORITATIVE"
    NOT_FROM_TARGET = "NOT_FROM_TARGET"
    CLOCK_INCONSISTENT = "CLOCK_INCONSISTENT"
    TENANT_UNBOUND = "TENANT_UNBOUND"


class EvidenceAssertion(StrEnum):
    """Identify the signal a record makes about delivery or an operation."""

    ACCEPTED = "ACCEPTED"
    QUEUED = "QUEUED"
    APPLIED = "APPLIED"
    REJECTED_DEFINITIVE = "REJECTED_DEFINITIVE"
    REJECTED_OTHER = "REJECTED_OTHER"
    NO_USABLE_RESPONSE = "NO_USABLE_RESPONSE"
    DELIVERED = "DELIVERED"
    EXPIRED = "EXPIRED"
    PENDING = "PENDING"
    CANCELLED_FINAL = "CANCELLED_FINAL"
    NEVER_EXECUTED = "NEVER_EXECUTED"
    NOT_FOUND = "NOT_FOUND"
    EFFECT_OCCURRED = "EFFECT_OCCURRED"


class CorrelationKind(StrEnum):
    """Choose the scope and value type of an evidence link."""

    REQUEST_BOUND = "REQUEST_BOUND"
    OPERATION_KEY = "OPERATION_KEY"
    RESOURCE_KEY = "RESOURCE_KEY"
    NONE = "NONE"


_QUERY_OR_PUSH = frozenset({ChannelKind.TARGET_QUERY, ChannelKind.TARGET_PUSH})

KIND_MATRIX: Mapping[EvidenceKind, tuple[frozenset[ChannelKind], frozenset[EvidenceAssertion]]] = (
    MappingProxyType(
        {
            EvidenceKind.TARGET_RESPONSE: (
                frozenset({ChannelKind.TARGET_EXCHANGE}),
                frozenset(
                    {
                        EvidenceAssertion.ACCEPTED,
                        EvidenceAssertion.QUEUED,
                        EvidenceAssertion.APPLIED,
                        EvidenceAssertion.REJECTED_DEFINITIVE,
                        EvidenceAssertion.REJECTED_OTHER,
                        EvidenceAssertion.NO_USABLE_RESPONSE,
                    }
                ),
            ),
            EvidenceKind.DELIVERY_SIGNAL: (
                _QUERY_OR_PUSH,
                frozenset(
                    {
                        EvidenceAssertion.QUEUED,
                        EvidenceAssertion.DELIVERED,
                        EvidenceAssertion.EXPIRED,
                    }
                ),
            ),
            EvidenceKind.OPERATION_STATUS: (
                _QUERY_OR_PUSH,
                frozenset(
                    {
                        EvidenceAssertion.APPLIED,
                        EvidenceAssertion.PENDING,
                        EvidenceAssertion.CANCELLED_FINAL,
                        EvidenceAssertion.NEVER_EXECUTED,
                        EvidenceAssertion.EXPIRED,
                        EvidenceAssertion.NOT_FOUND,
                    }
                ),
            ),
            EvidenceKind.EFFECT_EVENT: (
                _QUERY_OR_PUSH,
                frozenset({EvidenceAssertion.EFFECT_OCCURRED}),
            ),
            EvidenceKind.STATE_READ: (_QUERY_OR_PUSH, frozenset()),
        }
    )
)
"""Allowed channels and assertions for each evidence kind under §4.1."""


class EvidenceRuleError(_RuleError):
    """Report a violated evidence contract rule."""


@dataclass(frozen=True, slots=True)
class EvidenceSource:
    """Identity, channel and authentication state of an evidence source."""

    source_id: str
    channel: ChannelKind
    authenticated: bool

    def __post_init__(self) -> None:
        """Validate the source fields declared in §3.1."""
        _require_type(self.source_id, str, "source_id")
        _require_type(self.channel, ChannelKind, "channel")
        _require_type(self.authenticated, bool, "authenticated")
        if not self.source_id:
            raise EvidenceRuleError("§3.1", "source_id must be non-empty")


@dataclass(frozen=True, slots=True)
class Correlation:
    """The declared link to an attempt, operation, resource, or nothing."""

    kind: CorrelationKind
    value: str | ResourceKey | None

    def __post_init__(self) -> None:
        """Check the §5 value type selected by the correlation kind."""
        _require_type(self.kind, CorrelationKind, "kind")
        match self.kind:
            case CorrelationKind.REQUEST_BOUND | CorrelationKind.OPERATION_KEY:
                if type(self.value) is not str:
                    raise TypeError("correlation value must be a string")
                if not self.value:
                    raise EvidenceRuleError("§5", "correlation value must be non-empty")
            case CorrelationKind.RESOURCE_KEY:
                _require_type(self.value, ResourceKey, "correlation value")
            case CorrelationKind.NONE:
                _require_type(self.value, type(None), "correlation value")
            case _:
                assert_never(self.kind)


@dataclass(frozen=True, slots=True)
class ObservationWindow:
    """Conservative runtime bounds for an observation, with None as unbounded earliest."""

    earliest: int | None
    latest: int

    def __post_init__(self) -> None:
        """Check that finite bounds are ordered under §6.1."""
        _require_optional_type(self.earliest, int, "earliest")
        _require_type(self.latest, int, "latest")
        if self.earliest is not None and self.earliest > self.latest:
            raise EvidenceRuleError("§6.1", "earliest must be at or before latest")


@dataclass(frozen=True, slots=True)
class EvidenceRecord:
    """The immutable shape of one ingested signal, including its assigned trust."""

    evidence_id: str
    source_event_id: str | None
    tenant_id: str | None
    action_id: str | None
    source: EvidenceSource
    trust: TrustLevel
    advisory_reasons: frozenset[AdvisoryReason]
    kind: EvidenceKind
    correlation: Correlation
    assertion: EvidenceAssertion | None
    state: StateValue | Missing
    state_version: int | None
    effect_type: str | None
    observed: ObservationWindow
    received_at: int
    content_hash: str
    content_ref: str

    def __post_init__(self) -> None:
        """Enforce the evidence shape without evaluating its claims."""
        _require_type(self.evidence_id, str, "evidence_id")
        _require_optional_type(self.source_event_id, str, "source_event_id")
        _require_optional_type(self.tenant_id, str, "tenant_id")
        _require_optional_type(self.action_id, str, "action_id")
        _require_type(self.source, EvidenceSource, "source")
        _require_type(self.trust, TrustLevel, "trust")
        _require_collection(self.advisory_reasons, frozenset, AdvisoryReason, "advisory_reasons")
        _require_type(self.kind, EvidenceKind, "kind")
        _require_type(self.correlation, Correlation, "correlation")
        _require_optional_type(self.assertion, EvidenceAssertion, "assertion")
        _require_optional_type(self.state_version, int, "state_version")
        _require_optional_type(self.effect_type, str, "effect_type")
        _require_type(self.observed, ObservationWindow, "observed")
        _require_type(self.received_at, int, "received_at")
        _require_type(self.content_hash, str, "content_hash")
        _require_type(self.content_ref, str, "content_ref")
        for field, value in (
            ("evidence_id", self.evidence_id),
            ("content_ref", self.content_ref),
            ("tenant_id", self.tenant_id),
            ("action_id", self.action_id),
            ("source_event_id", self.source_event_id),
        ):
            if value == "":
                raise EvidenceRuleError("§2", f"{field} must be non-empty")
        if self.state is not MISSING:
            try:
                _validate_value(self.state, state=True)
            except CanonicalValueError as error:
                raise EvidenceRuleError("§2", str(error)) from error

        if self.observed.latest > self.received_at:
            raise EvidenceRuleError("§6.1", "latest must be at or before received_at")
        reasons = self.advisory_reasons
        if (self.trust is TrustLevel.TRUSTED) != (not reasons):
            raise EvidenceRuleError("§3.2", "trust must agree with the advisory reasons")

        if (
            self.correlation.kind is CorrelationKind.REQUEST_BOUND
            and self.source.channel is not ChannelKind.TARGET_EXCHANGE
        ):
            raise EvidenceRuleError("§5", "request-bound evidence requires the write exchange")
        channels, assertions = KIND_MATRIX[self.kind]
        if (
            self.source.channel not in channels
            and AdvisoryReason.CHANNEL_NOT_ALLOWED not in reasons
        ):
            raise EvidenceRuleError("T-2", "this channel requires CHANNEL_NOT_ALLOWED")
        if not self.source.authenticated and AdvisoryReason.UNAUTHENTICATED not in reasons:
            raise EvidenceRuleError("T-3", "unauthenticated sources require UNAUTHENTICATED")
        state_read = self.kind is EvidenceKind.STATE_READ
        if (self.assertion is None) != state_read or (
            self.assertion is not None and self.assertion not in assertions
        ):
            raise EvidenceRuleError("§4.1", "assertion must match its evidence kind")
        # A read can observe JSON null. Operation records use MISSING for absent state.
        if (self.state is not MISSING) != state_read:
            raise EvidenceRuleError("§2", "state must be present exactly for a state read")
        if self.state_version is not None and (not state_read or self.state_version < 0):
            raise EvidenceRuleError(
                "E-8", "state_version requires a state read and a non-negative integer"
            )
        if (self.effect_type is not None) != (self.kind is EvidenceKind.EFFECT_EVENT):
            raise EvidenceRuleError("E-7", "effect_type must be present exactly for effect events")

        if (self.tenant_id is None) != (AdvisoryReason.TENANT_UNBOUND in reasons):
            raise EvidenceRuleError("C-11", "tenant must agree with TENANT_UNBOUND")
        if self.tenant_id is None and self.correlation.kind is not CorrelationKind.NONE:
            raise EvidenceRuleError("C-12", "unbound evidence cannot be correlated")
        if self.action_id is not None and self.correlation.kind is CorrelationKind.NONE:
            raise EvidenceRuleError("C-12", "an action link requires correlation")
        if (
            isinstance(self.correlation.value, ResourceKey)
            and self.correlation.value.tenant_id != self.tenant_id
        ):
            raise EvidenceRuleError("C-12", "resource and record must belong to the same tenant")
        if self.source_event_id is not None and self.source.channel is not ChannelKind.TARGET_PUSH:
            raise EvidenceRuleError("C-9", "source_event_id is for pushed evidence")
        if not is_v1_hash(self.content_hash):
            raise EvidenceRuleError("§2", "content_hash must be a v1 hash")


@dataclass(frozen=True, slots=True)
class AttemptRecord:
    """The immutable dispatch intent for a first send or a resend."""

    attempt_id: str
    action_id: str
    attempt_number: int
    operation_key: str
    intent_at: int
    expires_at: int | None
    target_request_hash: str

    def __post_init__(self) -> None:
        """Check the local intent field types and values under §5.1."""
        _require_type(self.attempt_id, str, "attempt_id")
        _require_type(self.action_id, str, "action_id")
        _require_type(self.attempt_number, int, "attempt_number")
        _require_type(self.operation_key, str, "operation_key")
        _require_type(self.intent_at, int, "intent_at")
        _require_optional_type(self.expires_at, int, "expires_at")
        _require_type(self.target_request_hash, str, "target_request_hash")
        if not (self.attempt_id and self.action_id and self.operation_key):
            raise EvidenceRuleError(
                "§5.1", "attempt_id, action_id and operation_key must be non-empty"
            )
        if self.attempt_number < 1:
            raise EvidenceRuleError("§5.1", "attempt_number must be positive")
        if not is_v1_hash(self.target_request_hash):
            raise EvidenceRuleError("§5.1", "target_request_hash must be a v1 hash")
