"""Send device requests and turn wire responses into domain evidence."""

import json
from collections.abc import Iterator
from dataclasses import dataclass, field
from hashlib import sha256
from itertools import count
from typing import cast

from actraforge.domain import (
    MISSING,
    UNREPRESENTABLE,
    ActionDefinition,
    ActionKind,
    AdvisoryReason,
    AttemptRecord,
    CanonicalObject,
    CanonicalValue,
    CanonicalValueError,
    ChannelKind,
    Correlation,
    CorrelationKind,
    EvidenceAssertion,
    EvidenceKind,
    EvidenceRecord,
    EvidenceSource,
    Missing,
    ObservationWindow,
    ReadSemantics,
    ResourceKey,
    SourceDeclaration,
    StateValue,
    TargetCapability,
    TargetProfile,
    TrustLevel,
    canonical_bytes,
    canonical_object,
    content_hash,
    resolve_pointer,
    target_request_hash,
    to_canonical,
)
from lab.simulator.clock import Clock
from lab.simulator.wire import Delivered, TimedOut, Transport

_STATUS_ASSERTIONS = {
    "applied": EvidenceAssertion.APPLIED,
    "pending": EvidenceAssertion.PENDING,
    "not_found": EvidenceAssertion.NOT_FOUND,
    "never_executed": EvidenceAssertion.NEVER_EXECUTED,
}
_DUPLICATE_MEMBER = object()


def _default_evidence_ids() -> Iterator[str]:
    return (f"evidence-{number}" for number in count(1))


def _json_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    values: dict[str, object] = {}
    for name, value in pairs:
        values[name] = _DUPLICATE_MEMBER if name in values else value
    return values


def _invalid_constant(token: str) -> None:
    raise ValueError(f"Invalid JSON constant {token}")


def _parse_integer(token: str) -> object:
    try:
        return int(token)
    except ValueError:
        # A syntactically valid integer can exceed Python's integer parsing limit.
        return UNREPRESENTABLE


def _decode(body: bytes) -> dict[str, object]:
    try:
        value: object = json.loads(
            body.decode("utf-8"),
            object_pairs_hook=_json_object,
            parse_constant=_invalid_constant,
            parse_int=_parse_integer,
        )
    except (ValueError, RecursionError):
        return {}
    return cast(dict[str, object], value) if isinstance(value, dict) else {}


def _decode_observation(body: bytes) -> tuple[dict[str, object], int | None]:
    answer = _decode(body)
    observed = answer.get("observed_at")
    if "observed_at" in answer and type(observed) is not int:
        return {}, None
    return answer, cast(int | None, observed)


@dataclass(frozen=True, slots=True)
class DeviceAdapter[C: Clock]:
    """Interpret device exchanges within one tenant and target profile."""

    tenant_id: str
    credential: str
    profile: TargetProfile
    transport: Transport
    clock: C
    evidence_ids: Iterator[str] | None = field(default=None, repr=False)
    _default_ids: Iterator[str] = field(
        default_factory=_default_evidence_ids, init=False, repr=False
    )

    def _check_resource(self, resource: ResourceKey) -> None:
        if resource.tenant_id != self.tenant_id or resource.resource_kind != "device":
            raise ValueError("The resource must be a device in the adapter's tenant")

    def render(
        self,
        definition: ActionDefinition,
        resource_key: ResourceKey,
        payload: CanonicalValue,
        operation_key: str,
        expires_at: int | None = None,
    ) -> CanonicalObject:
        """Render the wire body using the resource key as the device address."""
        self._check_resource(resource_key)
        is_state = definition.action_kind is ActionKind.STATE
        fields: list[tuple[str, CanonicalValue]] = [
            ("operation", "update_config" if is_state else "reboot"),
            ("device", resource_key.resource_id),
        ]
        if is_state:
            config = resolve_pointer(payload, "/config")
            if config is MISSING:
                raise ValueError("Update payload is missing its configuration")
            fields.append(("config", config))
        if (
            TargetCapability.OPERATION_KEY_DEDUP in self.profile.capabilities
            or self.profile.operation_key_echo
        ):
            fields.append(("operation_key", operation_key))
        if expires_at is not None:
            fields.append(("expires_at", expires_at))
        return canonical_object(fields)

    def _source(self, kind: EvidenceKind) -> SourceDeclaration:
        return next(
            (source for source in self.profile.sources if kind in source.authoritative_for),
            self.profile.sources[0],
        )

    def _record(
        self,
        exchange: Delivered | TimedOut,
        kind: EvidenceKind,
        correlation: Correlation,
        action_id: str | None,
        *,
        assertion: EvidenceAssertion | None = None,
        state: StateValue | Missing = MISSING,
        state_version: int | None = None,
        effect_type: str | None = None,
        observed_at: int | None = None,
    ) -> EvidenceRecord:
        source = self._source(kind)
        authenticated = (
            isinstance(exchange, Delivered) and exchange.peer_endpoint == source.endpoint
        )
        reasons = set()
        if not authenticated:
            reasons.add(AdvisoryReason.UNAUTHENTICATED)
        if kind not in source.authoritative_for:
            reasons.add(AdvisoryReason.NOT_AUTHORITATIVE)
        if isinstance(exchange, Delivered):
            body, received = exchange.body, exchange.arrived_at
        else:
            body, received = b"", exchange.ended_at
        channel = (
            ChannelKind.TARGET_EXCHANGE
            if kind is EvidenceKind.TARGET_RESPONSE
            else ChannelKind.TARGET_QUERY
        )
        live = channel is ChannelKind.TARGET_EXCHANGE or source.read_semantics is ReadSemantics.LIVE
        observed = ObservationWindow(exchange.started_at if live else None, received)
        if channel is ChannelKind.TARGET_QUERY and observed_at is not None:
            skew = self.profile.max_clock_skew_ms
            earliest = observed_at - skew
            if live:
                earliest = max(exchange.started_at, earliest)
            latest = min(received, observed_at + skew)
            if earliest > latest:
                reasons.add(AdvisoryReason.CLOCK_INCONSISTENT)
            else:
                observed = ObservationWindow(earliest, latest)
        ids = self._default_ids if self.evidence_ids is None else self.evidence_ids
        return EvidenceRecord(
            evidence_id=next(ids),
            source_event_id=None,
            tenant_id=self.tenant_id,
            action_id=action_id,
            source=EvidenceSource(source.source_id, channel, authenticated),
            trust=TrustLevel.ADVISORY if reasons else TrustLevel.TRUSTED,
            advisory_reasons=frozenset(reasons),
            kind=kind,
            correlation=correlation,
            assertion=assertion,
            state=state,
            state_version=state_version,
            effect_type=effect_type,
            observed=observed,
            received_at=received,
            content_hash=content_hash("application/json", sha256(body).hexdigest()),
            content_ref="redacted",
        )

    def _write_assertion(
        self, definition: ActionDefinition, exchange: Delivered | TimedOut
    ) -> EvidenceAssertion:
        if isinstance(exchange, TimedOut):
            return EvidenceAssertion.NO_USABLE_RESPONSE
        answer, _ = _decode_observation(exchange.body)
        status, code = answer.get("status"), answer.get("code")
        if status == "applied" and "APPLIED" in definition.applied_response_classes:
            return EvidenceAssertion.APPLIED
        if status in ("applied", "accepted"):
            return EvidenceAssertion.ACCEPTED
        if status == "queued":
            return EvidenceAssertion.QUEUED
        if status != "rejected" or not isinstance(code, str) or not code or code == "KEY_CONFLICT":
            return EvidenceAssertion.NO_USABLE_RESPONSE
        if code in ("EXPIRED", "STALE_FENCE"):
            return EvidenceAssertion.REJECTED_OTHER
        if (
            code in definition.definitive_rejection_codes
            and TargetCapability.DEFINITIVE_REJECTION in self.profile.capabilities
            and exchange.peer_endpoint == self._source(EvidenceKind.TARGET_RESPONSE).endpoint
        ):
            return EvidenceAssertion.REJECTED_DEFINITIVE
        return EvidenceAssertion.REJECTED_OTHER

    def write(
        self,
        definition: ActionDefinition,
        resource: ResourceKey,
        payload: CanonicalValue,
        attempt: AttemptRecord,
    ) -> EvidenceRecord:
        """Send the recorded rendering once and return request-bound evidence."""
        rendering = self.render(
            definition, resource, payload, attempt.operation_key, attempt.expires_at
        )
        digest = target_request_hash(
            self.profile.adapter_id, self.profile.adapter_version, attempt.operation_key, rendering
        )
        if digest != attempt.target_request_hash:
            raise ValueError("The wire request must match the recorded intent")
        exchange = self.transport.send_write(self.credential, canonical_bytes(rendering))
        return self._record(
            exchange,
            EvidenceKind.TARGET_RESPONSE,
            Correlation(CorrelationKind.REQUEST_BOUND, attempt.attempt_id),
            attempt.action_id,
            assertion=self._write_assertion(definition, exchange),
        )

    def _query(
        self, operation: str, resource: ResourceKey, key: str | None = None
    ) -> Delivered | TimedOut:
        self._check_resource(resource)
        fields = [("operation", operation), ("device", resource.resource_id)]
        if key is not None:
            fields.append(("operation_key", key))
        return self.transport.send_query(self.credential, canonical_bytes(canonical_object(fields)))

    def read_state(self, resource: ResourceKey, action_id: str) -> tuple[EvidenceRecord, ...]:
        """Read the goal resource and preserve unrepresentable state as a marker."""
        exchange = self._query("read_state", resource)
        if isinstance(exchange, TimedOut):
            return ()
        answer, observed_at = _decode_observation(exchange.body)
        if answer.get("status") != "ok" or not {"config", "boot_count"} <= answer.keys():
            return ()
        version = None
        if self._source(EvidenceKind.STATE_READ).state_versioned:
            reported_version = answer.get("version")
            if type(reported_version) is not int or reported_version < 0:
                return ()
            version = reported_version
        state: StateValue
        try:
            state = to_canonical({"config": answer["config"], "boot_count": answer["boot_count"]})
        except (CanonicalValueError, RecursionError):
            state = UNREPRESENTABLE
        return (
            self._record(
                exchange,
                EvidenceKind.STATE_READ,
                Correlation(CorrelationKind.RESOURCE_KEY, resource),
                action_id,
                state=state,
                state_version=version,
                observed_at=observed_at,
            ),
        )

    def operation_status(
        self, resource: ResourceKey, key: str, action_id: str
    ) -> tuple[EvidenceRecord, ...]:
        """Read operation status using a target-reported key where one exists."""
        exchange = self._query("operation_status", resource, key)
        if isinstance(exchange, TimedOut):
            return ()
        answer, observed_at = _decode_observation(exchange.body)
        status, reported_key = answer.get("status"), answer.get("operation_key")
        if not isinstance(status, str) or status not in _STATUS_ASSERTIONS:
            return ()
        if status == "not_found":
            # C-2 requires a key from target-owned records. Here there is no record.
            correlation = Correlation(CorrelationKind.NONE, None)
            linked_action = None
        elif isinstance(reported_key, str) and reported_key:
            correlation = Correlation(CorrelationKind.OPERATION_KEY, reported_key)
            linked_action = action_id if reported_key == key else None
        else:
            return ()
        return (
            self._record(
                exchange,
                EvidenceKind.OPERATION_STATUS,
                correlation,
                linked_action,
                assertion=_STATUS_ASSERTIONS[status],
                observed_at=observed_at,
            ),
        )

    def effect_events(
        self, resource: ResourceKey, key: str, action_id: str
    ) -> tuple[EvidenceRecord, ...]:
        """Read completed effects using the operation key each event actually reports."""
        exchange = self._query("effect_events", resource, key)
        if isinstance(exchange, TimedOut):
            return ()
        answer, observed_at = _decode_observation(exchange.body)
        events = answer.get("events")
        if answer.get("status") != "ok" or not isinstance(events, list):
            return ()
        effects: list[tuple[str, str]] = []
        for event in events:
            if not isinstance(event, dict):
                return ()
            effect_type, operation_key = event.get("effect_type"), event.get("operation_key")
            if not (
                isinstance(effect_type, str)
                and effect_type
                and isinstance(operation_key, str)
                and operation_key
            ):
                return ()
            effects.append((effect_type, operation_key))
        return tuple(
            self._record(
                exchange,
                EvidenceKind.EFFECT_EVENT,
                Correlation(CorrelationKind.OPERATION_KEY, operation_key),
                action_id if operation_key == key else None,
                assertion=EvidenceAssertion.EFFECT_OCCURRED,
                effect_type=effect_type,
                observed_at=observed_at,
            )
            for effect_type, operation_key in effects
        )
