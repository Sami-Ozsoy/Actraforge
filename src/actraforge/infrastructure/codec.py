"""Encode public domain values as JSON without framework-specific types."""

import json
from collections.abc import Callable, Mapping
from dataclasses import fields, is_dataclass
from enum import Enum
from typing import cast, overload

from actraforge import domain

type JsonValue = bool | int | str | list[JsonValue] | dict[str, JsonValue] | None


class CodecError(Exception):
    """Encoded data cannot be decoded as a supported value."""

    retryable: bool = False


type RecordEncoders = Mapping[type[object], Callable[[object], dict[str, object]]]


def record_encoder[T](
    cls: type[T], read: Callable[[T], dict[str, object]]
) -> tuple[type[object], Callable[[object], dict[str, object]]]:
    """Pair a registered type with an encoder for its constructor fields."""

    def encode_fields(value: object) -> dict[str, object]:
        assert isinstance(value, cls)
        return read(value)

    return cls, encode_fields


# Read public fields directly so the codec respects SL-5 and type-checks field access.
_RECORD_ENCODERS = dict(
    (
        record_encoder(domain.AbortSendStep, lambda v: {"attempt_id": v.attempt_id}),
        record_encoder(
            domain.AcceptAttestation,
            lambda v: {
                "operator": v.operator,
                "attestation": v.attestation,
                "reason": v.reason,
            },
        ),
        record_encoder(
            domain.ActionAxes,
            lambda v: {
                "action_kind": v.action_kind,
                "retry_safety": v.retry_safety,
                "idempotency_window": v.idempotency_window,
                "goal_verifiable": v.goal_verifiable,
                "attestation": v.attestation,
                "rejection": v.rejection,
                "cancellation": v.cancellation,
                "verification": v.verification,
                "history": v.history,
                "has_unresolved_attempt": v.has_unresolved_attempt,
                "has_conflicting_attempt": v.has_conflicting_attempt,
                "latest_operation_settled": v.latest_operation_settled,
                "budget_remaining": v.budget_remaining,
            },
        ),
        record_encoder(
            domain.ActionDefinition,
            lambda v: {
                "definition_id": v.definition_id,
                "version": v.version,
                "description": v.description,
                "action_kind": v.action_kind,
                "retry_safety": v.retry_safety,
                "target_profile": v.target_profile,
                "payload_schema_hash": v.payload_schema_hash,
                "resources": v.resources,
                "goal": v.goal,
                "applied_response_classes": v.applied_response_classes,
                "definitive_rejection_codes": v.definitive_rejection_codes,
                "attempt_budget": v.attempt_budget,
                "settle_ms": v.settle_ms,
                "max_evidence_age_ms": v.max_evidence_age_ms,
                "max_dispatch_latency_ms": v.max_dispatch_latency_ms,
                "write_bumps_state_version": v.write_bumps_state_version,
                "command_expiry_ms": v.command_expiry_ms,
            },
        ),
        record_encoder(
            domain.ActionState,
            lambda v: {
                "tenant_id": v.tenant_id,
                "action_id": v.action_id,
                "definition_hash": v.definition_hash,
                "profile_hash": v.profile_hash,
                "payload_hash": v.payload_hash,
                "sequence": v.sequence,
                "evidence_watermark": v.evidence_watermark,
                "lifecycle": v.lifecycle,
                "claim_token": v.claim_token,
                "reservation": v.reservation,
                "attempts": v.attempts,
                "verification": v.verification,
                "verification_disputed": v.verification_disputed,
                "cancellation_requested": v.cancellation_requested,
                "rejection": v.rejection,
                "attestation": v.attestation,
                "sealed": v.sealed,
                "post_close_dispute": v.post_close_dispute,
            },
        ),
        record_encoder(
            domain.AdmissionResult,
            lambda v: {
                "state": v.state,
                "event": v.event,
            },
        ),
        record_encoder(
            domain.AttemptAssessment,
            lambda v: {
                "delivery": v.delivery,
                "outcome": v.outcome,
                "basis": v.basis,
            },
        ),
        record_encoder(
            domain.AttemptRecord,
            lambda v: {
                "attempt_id": v.attempt_id,
                "action_id": v.action_id,
                "attempt_number": v.attempt_number,
                "operation_key": v.operation_key,
                "intent_at": v.intent_at,
                "expires_at": v.expires_at,
                "target_request_hash": v.target_request_hash,
            },
        ),
        record_encoder(
            domain.AttemptState,
            lambda v: {
                "record": v.record,
                "send": v.send,
                "assessment": v.assessment,
                "not_applied_delivery": v.not_applied_delivery,
                "applied_recorded": v.applied_recorded,
                "conflict_recorded": v.conflict_recorded,
            },
        ),
        record_encoder(domain.CanonicalObject, lambda v: {"items": v.items}),
        record_encoder(domain.Claim, lambda v: {"token": v.token}),
        record_encoder(domain.ConstantSource, lambda v: {"constant": v.constant}),
        record_encoder(
            domain.Correlation,
            lambda v: {
                "kind": v.kind,
                "value": v.value,
            },
        ),
        record_encoder(
            domain.DispatchPlan,
            lambda v: {
                "kind": v.kind,
                "operation_key": v.operation_key,
                "expires_at": v.expires_at,
            },
        ),
        record_encoder(domain.DispatchStep, lambda v: {"plan": v.plan}),
        record_encoder(domain.EffectGoal, lambda v: {"effect_type": v.effect_type}),
        record_encoder(domain.EvaluateStep, lambda _: {}),
        record_encoder(
            domain.EventDetail,
            lambda v: {
                "attempt_number": v.attempt_number,
                "decision_kind": v.decision_kind,
                "recovery_reason": v.recovery_reason,
                "rejection_reason": v.rejection_reason,
                "cancellation": v.cancellation,
                "review_reason": v.review_reason,
                "aborted_attempt_numbers": v.aborted_attempt_numbers,
                "release_kind": v.release_kind,
                "attestation": v.attestation,
                "post_close_dispute": v.post_close_dispute,
            },
        ),
        record_encoder(
            domain.EvidenceRecord,
            lambda v: {
                "evidence_id": v.evidence_id,
                "source_event_id": v.source_event_id,
                "tenant_id": v.tenant_id,
                "action_id": v.action_id,
                "source": v.source,
                "trust": v.trust,
                "advisory_reasons": v.advisory_reasons,
                "kind": v.kind,
                "correlation": v.correlation,
                "assertion": v.assertion,
                "state": v.state,
                "state_version": v.state_version,
                "effect_type": v.effect_type,
                "observed": v.observed,
                "received_at": v.received_at,
                "content_hash": v.content_hash,
                "content_ref": v.content_ref,
            },
        ),
        record_encoder(
            domain.EvidenceSource,
            lambda v: {
                "source_id": v.source_id,
                "channel": v.channel,
                "authenticated": v.authenticated,
            },
        ),
        record_encoder(domain.FinishedStep, lambda v: {"resolution": v.resolution}),
        record_encoder(
            domain.GoalPair,
            lambda v: {
                "state_path": v.state_path,
                "source": v.source,
            },
        ),
        record_encoder(
            domain.LifecycleEvent,
            lambda v: {
                "event_id": v.event_id,
                "tenant_id": v.tenant_id,
                "action_id": v.action_id,
                "sequence": v.sequence,
                "event_type": v.event_type,
                "occurred_at": v.occurred_at,
                "lifecycle": v.lifecycle,
                "reservation": v.reservation,
                "resolution": v.resolution,
                "detail": v.detail,
            },
        ),
        record_encoder(
            domain.MoveToReview,
            lambda v: {
                "reason": v.reason,
                "requested_by": v.requested_by,
            },
        ),
        record_encoder(
            domain.ObservationWindow,
            lambda v: {
                "earliest": v.earliest,
                "latest": v.latest,
            },
        ),
        record_encoder(domain.PayloadSource, lambda v: {"payload_path": v.payload_path}),
        record_encoder(
            domain.Principal,
            lambda v: {
                "kind": v.kind,
                "id": v.id,
                "tenant": v.tenant,
                "subject": v.subject,
                "acting_for": v.acting_for,
            },
        ),
        record_encoder(
            domain.ProfileRef,
            lambda v: {
                "profile_id": v.profile_id,
                "version": v.version,
            },
        ),
        record_encoder(domain.ReconcileStep, lambda v: {"wait_ms": v.wait_ms}),
        record_encoder(
            domain.RecordDispatchIntent,
            lambda v: {
                "token": v.token,
                "attempt": v.attempt,
            },
        ),
        record_encoder(domain.RecordEvaluation, lambda _: {}),
        record_encoder(
            domain.RecordRejection,
            lambda v: {
                "token": v.token,
                "reason": v.reason,
            },
        ),
        record_encoder(
            domain.RecordSendAborted,
            lambda v: {
                "token": v.token,
                "attempt_id": v.attempt_id,
            },
        ),
        record_encoder(
            domain.RecordSendStarted,
            lambda v: {
                "token": v.token,
                "attempt_id": v.attempt_id,
            },
        ),
        record_encoder(domain.RequestCancellation, lambda v: {"requested_by": v.requested_by}),
        record_encoder(domain.RequestStart, lambda _: {}),
        record_encoder(
            domain.ResolutionResult,
            lambda v: {
                "resolution": v.resolution,
                "row": v.row,
            },
        ),
        record_encoder(
            domain.ResourceKey,
            lambda v: {
                "tenant_id": v.tenant_id,
                "resource_kind": v.resource_kind,
                "resource_id": v.resource_id,
            },
        ),
        record_encoder(
            domain.ResourceKind,
            lambda v: {
                "name": v.name,
                "id_case": v.id_case,
            },
        ),
        record_encoder(
            domain.ResourceTemplate,
            lambda v: {
                "resource_kind": v.resource_kind,
                "id_path": v.id_path,
            },
        ),
        record_encoder(
            domain.RiskRelease,
            lambda v: {
                "operator": v.operator,
                "reason": v.reason,
            },
        ),
        record_encoder(
            domain.RunPolicy,
            lambda v: {
                "poll_interval_ms": v.poll_interval_ms,
                "max_waits": v.max_waits,
                "resend_before_reconcile": v.resend_before_reconcile,
            },
        ),
        record_encoder(
            domain.RunProgress,
            lambda v: {
                "observed": v.observed,
                "reconcile_due": v.reconcile_due,
                "after_send": v.after_send,
                "pending_send": v.pending_send,
                "send_paused": v.send_paused,
                "waits_used": v.waits_used,
            },
        ),
        record_encoder(domain.Seal, lambda v: {"token": v.token}),
        record_encoder(domain.SealStep, lambda _: {}),
        record_encoder(
            domain.SourceDeclaration,
            lambda v: {
                "source_id": v.source_id,
                "endpoint": v.endpoint,
                "verification_key_ref": v.verification_key_ref,
                "pushes": v.pushes,
                "tenant_binding": v.tenant_binding,
                "authoritative_for": v.authoritative_for,
                "read_semantics": v.read_semantics,
                "state_versioned": v.state_versioned,
            },
        ),
        record_encoder(domain.StartSendStep, lambda v: {"attempt_id": v.attempt_id}),
        record_encoder(
            domain.StateGoal,
            lambda v: {
                "resource": v.resource,
                "pairs": v.pairs,
            },
        ),
        record_encoder(domain.StateObject, lambda v: {"items": v.items}),
        record_encoder(domain.StopStep, lambda v: {"reason": v.reason}),
        record_encoder(
            domain.TargetProfile,
            lambda v: {
                "profile_id": v.profile_id,
                "version": v.version,
                "adapter_id": v.adapter_id,
                "adapter_version": v.adapter_version,
                "capabilities": v.capabilities,
                "resource_kinds": v.resource_kinds,
                "sources": v.sources,
                "max_clock_skew_ms": v.max_clock_skew_ms,
                "max_transit_ms": v.max_transit_ms,
                "dedup_window_ms": v.dedup_window_ms,
                "operation_key_echo": v.operation_key_echo,
                "status_applied_means_effect": v.status_applied_means_effect,
            },
        ),
        record_encoder(
            domain.TransitionContext,
            lambda v: {
                "definition": v.definition,
                "profile": v.profile,
                "payload": v.payload,
                "evidence": v.evidence,
                "evidence_watermark": v.evidence_watermark,
                "runtime_time": v.runtime_time,
            },
        ),
        record_encoder(
            domain.TransitionResult,
            lambda v: {
                "state": v.state,
                "event": v.event,
                "code": v.code,
            },
        ),
        record_encoder(domain.WaitStep, lambda v: {"wait_ms": v.wait_ms}),
    )
)
_DATACLASSES = {cls.__name__: cls for cls in _RECORD_ENCODERS}
_ENUMS: dict[str, type[Enum]] = {
    cls.__name__: cls
    for cls in (
        domain.ActionKind,
        domain.ActionResolution,
        domain.AdvisoryReason,
        domain.AssessmentBasis,
        domain.AttemptOutcome,
        domain.Attribution,
        domain.Cancellation,
        domain.ChannelKind,
        domain.CorrelationKind,
        domain.DecisionKind,
        domain.DefinitionWarning,
        domain.DeliveryStatus,
        domain.EventType,
        domain.EvidenceAssertion,
        domain.EvidenceKind,
        domain.GoalVerification,
        domain.IdCase,
        domain.IdempotencyWindow,
        domain.Lifecycle,
        domain.Missing,
        domain.NoChangeCode,
        domain.OperatorAttestation,
        domain.PreDispatchRejection,
        domain.PrincipalKind,
        domain.ReadSemantics,
        domain.ReasonCode,
        domain.RefusalCode,
        domain.RejectionReason,
        domain.ReleaseKind,
        domain.ReservationState,
        domain.RetrySafety,
        domain.ReviewReason,
        domain.SendState,
        domain.StopReason,
        domain.TargetCapability,
        domain.TenantBinding,
        domain.TrustLevel,
        domain.Unrepresentable,
        domain.WriteHistoryOutcome,
    )
}


def encode(value: object, *, records: RecordEncoders | None = None) -> JsonValue:
    """Encode a supported immutable value without collapsing types."""
    cls = type(value)
    name = cls.__name__
    if isinstance(value, Enum) and _ENUMS.get(name) is cls:
        return {"enum": name, "member": value.name}
    if value is None or cls is bool or cls is int or cls is str:
        return cast(bool | int | str | None, value)
    if cls is tuple:
        return [encode(item, records=records) for item in cast(tuple[object, ...], value)]
    if cls is frozenset:
        items = [encode(item, records=records) for item in cast(frozenset[object], value)]
        return {"frozenset": sorted(items, key=_json_text)}
    encode_fields = (
        _RECORD_ENCODERS.get(cls)
        if records is None
        else (records.get(cls) or _RECORD_ENCODERS.get(cls))
    )
    if encode_fields is not None:
        return {
            "type": name,
            "fields": {
                field: encode(item, records=records) for field, item in encode_fields(value).items()
            },
        }
    raise TypeError(f"Unsupported codec type: {name}")


def _decode(value: object, records: Mapping[str, type[object]]) -> object:
    if value is None or type(value) in (bool, int, str):
        return value
    if isinstance(value, list):
        return tuple(_decode(item, records) for item in cast(list[object], value))
    if not isinstance(value, dict):
        raise ValueError("Invalid codec JSON")
    match value:
        case {"enum": str(name), "member": str(member)} if len(value) == 2 and name in _ENUMS:
            if member in _ENUMS[name].__members__:
                return _ENUMS[name][member]
        case {"frozenset": list(items)} if len(value) == 1:
            decoded = tuple(_decode(item, records) for item in cast(list[object], items))
            result = frozenset(decoded)
            if len(result) == len(decoded):
                return result
        case {"type": str(name), "fields": dict(attributes)} if len(value) == 2:
            cls = _DATACLASSES.get(name) or records.get(name)
            if cls is not None and is_dataclass(cls):
                expected = {field.name for field in fields(cls) if field.init}
                if attributes.keys() == expected:
                    return cls(
                        **{
                            key: _decode(item, records)
                            for key, item in cast(dict[str, object], attributes).items()
                        }
                    )
    raise ValueError("Invalid codec JSON")


@overload
def decode(value: object, /, *, records: RecordEncoders | None = None) -> object: ...


@overload
def decode[T](
    value: object, expected: type[T], /, *, records: RecordEncoders | None = None
) -> T: ...


def decode(
    value: object,
    expected: type[object] | None = None,
    /,
    *,
    records: RecordEncoders | None = None,
) -> object:
    """Reconstruct the encoded value and optionally check its root type."""
    try:
        registered = {} if records is None else {cls.__name__: cls for cls in records}
        result = _decode(value, registered)
    except (TypeError, ValueError, KeyError, RecursionError) as error:
        raise CodecError(str(error)) from error
    if expected is not None and type(result) is not expected:
        raise CodecError(f"Expected codec value of type {expected.__name__}")
    return result


def _json_text(value: JsonValue) -> str:
    return json.dumps(value, ensure_ascii=True, separators=(",", ":"), sort_keys=True)


def dumps(value: object, *, records: RecordEncoders | None = None) -> str:
    """Encode a value as deterministic JSON text."""
    return _json_text(encode(value, records=records))


@overload
def loads(value: str, /, *, records: RecordEncoders | None = None) -> object: ...


@overload
def loads[T](value: str, expected: type[T], /, *, records: RecordEncoders | None = None) -> T: ...


def loads(
    value: str,
    expected: type[object] | None = None,
    /,
    *,
    records: RecordEncoders | None = None,
) -> object:
    """Decode a value from codec JSON text."""
    try:
        parsed = json.loads(value)
    except (TypeError, ValueError, RecursionError) as error:
        raise CodecError(str(error)) from error
    if expected is None:
        return decode(parsed, records=records)
    return decode(parsed, expected, records=records)


def encode_payload(value: domain.CanonicalValue) -> str:
    """Encode an admitted payload as canonical JSON text."""
    return domain.canonical_text(value)


def decode_payload(value: str) -> domain.CanonicalValue:
    """Restore an admitted payload from canonical JSON text."""
    try:
        return domain.parse_json_text(value)
    except (TypeError, RecursionError, domain.CanonicalValueError) as error:
        raise CodecError(str(error)) from error
