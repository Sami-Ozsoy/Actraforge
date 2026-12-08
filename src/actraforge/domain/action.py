"""Action definitions, target profiles, and their pure contract operations."""

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from re import fullmatch
from typing import assert_never, cast, overload

from .canonical import (
    UNREPRESENTABLE,
    CanonicalObject,
    CanonicalValue,
    CanonicalValueError,
    HashKind,
    StateObject,
    StateValue,
    Unrepresentable,
    _check_string,
    _validate_value,
    canonical_bytes,
    canonical_hash,
    canonical_object,
    is_v1_hash,
)
from .declared import (
    ActionKind,
    EvidenceKind,
    TargetCapability,
    _require_collection,
    _require_optional_type,
    _require_type,
    _RuleError,
)
from .recovery import IdempotencyWindow, RetrySafety, WriteHistoryOutcome

_QUALIFIED_NAME = r"[a-z][a-z0-9_]*(\.[a-z][a-z0-9_]*)+"
_KIND_NAME = r"[a-z][a-z0-9_.-]*"
_POINTER = r"(?:/(?:[^~/]|~[01])*)*"
_ASCII_LOWER = str.maketrans("ABCDEFGHIJKLMNOPQRSTUVWXYZ", "abcdefghijklmnopqrstuvwxyz")


class ActionRuleError(_RuleError):
    """Report a violated action contract rule."""


class ResourceKeyError(ActionRuleError):
    """Report a resource that cannot be addressed by a canonical key."""


class IdCase(StrEnum):
    """Select how a profile compares resource identifiers."""

    SENSITIVE = "SENSITIVE"
    ASCII_INSENSITIVE = "ASCII_INSENSITIVE"


class TenantBinding(StrEnum):
    """Identify the channel property that binds evidence to a tenant."""

    ENDPOINT = "ENDPOINT"
    CREDENTIAL = "CREDENTIAL"
    SIGNING_KEY = "SIGNING_KEY"


class ReadSemantics(StrEnum):
    """Declare whether a source reads live state or can serve snapshots."""

    LIVE = "LIVE"
    SNAPSHOT = "SNAPSHOT"


class GoalResult(StrEnum):
    """Describe the result of comparing one state observation to the goal."""

    GOAL_HOLDS = "GOAL_HOLDS"
    GOAL_NOT_HOLDS = "GOAL_NOT_HOLDS"
    GOAL_UNDETERMINED = "GOAL_UNDETERMINED"


class DefinitionWarning(StrEnum):
    """Flag a valid definition whose target support limits resolution."""

    NO_UNKNOWN_OUTCOME_RESOLUTION = "NO_UNKNOWN_OUTCOME_RESOLUTION"
    GOAL_NOT_VERIFIABLE = "GOAL_NOT_VERIFIABLE"


class Missing(StrEnum):
    """Distinguish an absent pointer value from JSON null."""

    MISSING = "MISSING"


MISSING = Missing.MISSING
"""Sentinel returned for an absent pointer value."""


def _match_field(value: str, pattern: str, field: str, rule: str) -> None:
    _require_type(value, str, field)
    if fullmatch(pattern, value) is None:
        raise ActionRuleError(rule, f"invalid {field}")


def _bounded_int(value: int, minimum: int, field: str, rule: str) -> None:
    _require_type(value, int, field)
    if value < minimum:
        raise ActionRuleError(rule, f"{field} must be at least {minimum}")


@dataclass(frozen=True, slots=True)
class ProfileRef:
    """The immutable identity of the profile a definition relies on."""

    profile_id: str
    version: int

    def __post_init__(self) -> None:
        """Check both components of the AC-1 identity."""
        _match_field(self.profile_id, _QUALIFIED_NAME, "profile_id", "AC-1")
        _bounded_int(self.version, 1, "version", "AC-1")


@dataclass(frozen=True, slots=True)
class ResourceKind:
    """A named class of resource and its identifier case semantics."""

    name: str
    id_case: IdCase

    def __post_init__(self) -> None:
        """Require a §4 kind name and the exact case enum."""
        _match_field(self.name, _KIND_NAME, "name", "§4")
        _require_type(self.id_case, IdCase, "id_case")


@dataclass(frozen=True, slots=True)
class ResourceTemplate:
    """Map a payload pointer to a resource of the declared kind."""

    resource_kind: str
    id_path: str

    def __post_init__(self) -> None:
        """Validate the local resource name and pointer syntax."""
        _match_field(self.resource_kind, _KIND_NAME, "resource_kind", "AC-32")
        _match_field(self.id_path, _POINTER, "id_path", "AC-32")


@dataclass(frozen=True, slots=True)
class PayloadSource:
    """Read a goal operand from a JSON Pointer into the admitted payload."""

    payload_path: str

    def __post_init__(self) -> None:
        """Check the operand's pointer syntax."""
        _match_field(self.payload_path, _POINTER, "payload_path", "§3.1")


@dataclass(frozen=True, slots=True)
class ConstantSource:
    """Take a goal operand from an embedded canonical value."""

    constant: CanonicalValue

    def __post_init__(self) -> None:
        """Require a v1 value under AC-58."""
        _check_constant(self.constant)


type GoalSource = PayloadSource | ConstantSource
"""A tagged payload pointer or a constant goal operand."""


def _check_constant(value: CanonicalValue) -> None:
    try:
        _validate_value(value)
    except CanonicalValueError as error:
        raise ActionRuleError("AC-58", str(error)) from error


@dataclass(frozen=True, slots=True)
class GoalPair:
    """Compare a value in resource state with one declared operand."""

    state_path: str
    source: GoalSource

    def __post_init__(self) -> None:
        """Check the state pointer and the exact operand type."""
        _match_field(self.state_path, _POINTER, "state_path", "§3.1")
        if type(self.source) not in (PayloadSource, ConstantSource):
            raise TypeError("source must be a PayloadSource or ConstantSource")


@dataclass(frozen=True, slots=True)
class StateGoal:
    """An ordered predicate over observations of one declared resource."""

    resource: ResourceTemplate
    pairs: tuple[GoalPair, ...]

    def __post_init__(self) -> None:
        """Require a resource template and a non-empty tuple of pairs."""
        _require_type(self.resource, ResourceTemplate, "resource")
        _require_collection(self.pairs, tuple, GoalPair, "pairs")
        if not self.pairs:
            raise ActionRuleError("§3.1", "pairs must be non-empty")


@dataclass(frozen=True, slots=True)
class EffectGoal:
    """A correlated occurrence of the declared effect type."""

    effect_type: str

    def __post_init__(self) -> None:
        """Check the effect type name given by §3.1."""
        _match_field(self.effect_type, _KIND_NAME, "effect_type", "§3.1")


@dataclass(frozen=True, slots=True)
class ActionDefinition:
    """Versioned declaration of an action's resources, goals, and write constraints."""

    definition_id: str
    version: int
    description: str
    action_kind: ActionKind
    retry_safety: RetrySafety
    target_profile: ProfileRef
    payload_schema_hash: str
    resources: tuple[ResourceTemplate, ...]
    goal: StateGoal | EffectGoal
    applied_response_classes: frozenset[str]
    definitive_rejection_codes: frozenset[str]
    attempt_budget: int
    settle_ms: int
    max_evidence_age_ms: int
    max_dispatch_latency_ms: int
    write_bumps_state_version: bool
    command_expiry_ms: int | None

    def __post_init__(self) -> None:
        """Check field-local constraints before registration checks relationships."""
        _match_field(self.definition_id, _QUALIFIED_NAME, "definition_id", "AC-1")
        _bounded_int(self.version, 1, "version", "AC-1")
        _require_type(self.description, str, "description")
        _require_type(self.action_kind, ActionKind, "action_kind")
        _require_type(self.retry_safety, RetrySafety, "retry_safety")
        _require_type(self.target_profile, ProfileRef, "target_profile")
        _require_type(self.payload_schema_hash, str, "payload_schema_hash")
        _require_collection(self.resources, tuple, ResourceTemplate, "resources")
        if type(self.goal) not in (StateGoal, EffectGoal):
            raise TypeError("goal must be a StateGoal or EffectGoal")
        _require_collection(
            self.applied_response_classes, frozenset, str, "applied_response_classes"
        )
        _require_collection(
            self.definitive_rejection_codes, frozenset, str, "definitive_rejection_codes"
        )
        _bounded_int(self.attempt_budget, 1, "attempt_budget", "§3")
        _bounded_int(self.settle_ms, 0, "settle_ms", "§3")
        _bounded_int(self.max_evidence_age_ms, 1, "max_evidence_age_ms", "§3")
        _bounded_int(self.max_dispatch_latency_ms, 1, "max_dispatch_latency_ms", "§3")
        _require_type(self.write_bumps_state_version, bool, "write_bumps_state_version")
        if self.command_expiry_ms is not None:
            _bounded_int(self.command_expiry_ms, 1, "command_expiry_ms", "§3")
        if not is_v1_hash(self.payload_schema_hash):
            raise ActionRuleError("§3", "payload_schema_hash must be a v1 hash")
        if not self.resources:
            raise ActionRuleError("§3", "resources must be non-empty")


@dataclass(frozen=True, slots=True)
class SourceDeclaration:
    """An authenticated endpoint and the evidence it can authoritatively provide."""

    source_id: str
    endpoint: str
    verification_key_ref: str | None
    pushes: bool
    tenant_binding: TenantBinding
    authoritative_for: frozenset[EvidenceKind]
    read_semantics: ReadSemantics
    state_versioned: bool

    def __post_init__(self) -> None:
        """Check local source fields under §4."""
        _match_field(self.source_id, _KIND_NAME, "source_id", "§4")
        _require_type(self.endpoint, str, "endpoint")
        _require_optional_type(self.verification_key_ref, str, "verification_key_ref")
        _require_type(self.pushes, bool, "pushes")
        _require_type(self.tenant_binding, TenantBinding, "tenant_binding")
        _require_collection(self.authoritative_for, frozenset, EvidenceKind, "authoritative_for")
        _require_type(self.read_semantics, ReadSemantics, "read_semantics")
        _require_type(self.state_versioned, bool, "state_versioned")
        if not self.authoritative_for:
            raise ActionRuleError("§4", "authoritative_for must be non-empty")


@dataclass(frozen=True, slots=True)
class TargetProfile:
    """Versioned target assumptions used to address resources and interpret evidence."""

    profile_id: str
    version: int
    adapter_id: str
    adapter_version: int
    capabilities: frozenset[TargetCapability]
    resource_kinds: tuple[ResourceKind, ...]
    sources: tuple[SourceDeclaration, ...]
    max_clock_skew_ms: int
    max_transit_ms: int
    dedup_window_ms: int | None
    operation_key_echo: bool
    status_applied_means_effect: bool

    def __post_init__(self) -> None:
        """Check the field-local profile constraints in §2 and §4."""
        _match_field(self.profile_id, _QUALIFIED_NAME, "profile_id", "AC-1")
        _bounded_int(self.version, 1, "version", "AC-1")
        _require_type(self.adapter_id, str, "adapter_id")
        _bounded_int(self.adapter_version, 1, "adapter_version", "§4")
        _require_collection(self.capabilities, frozenset, TargetCapability, "capabilities")
        _require_collection(self.resource_kinds, tuple, ResourceKind, "resource_kinds")
        _require_collection(self.sources, tuple, SourceDeclaration, "sources")
        _bounded_int(self.max_clock_skew_ms, 0, "max_clock_skew_ms", "§4")
        _bounded_int(self.max_transit_ms, 0, "max_transit_ms", "§4")
        if self.dedup_window_ms is not None:
            _bounded_int(self.dedup_window_ms, 1, "dedup_window_ms", "§4")
        _require_type(self.operation_key_echo, bool, "operation_key_echo")
        _require_type(self.status_applied_means_effect, bool, "status_applied_means_effect")


@dataclass(frozen=True, slots=True)
class ResourceKey:
    """The tenant-scoped identity used for reservation and addressing."""

    tenant_id: str
    resource_kind: str
    resource_id: str

    def __post_init__(self) -> None:
        """Check the resource identifier, kind, and tenant scope."""
        _require_type(self.tenant_id, str, "tenant_id")
        _match_field(self.resource_kind, _KIND_NAME, "resource_kind", "AC-30")
        _require_type(self.resource_id, str, "resource_id")
        if not self.tenant_id:
            raise ResourceKeyError("AC-34", "tenant_id must be non-empty")
        if not 1 <= len(self.resource_id) <= 256:
            raise ResourceKeyError("AC-30", "resource ID must contain 1 to 256 code points")
        try:
            _check_string(self.resource_id)
        except CanonicalValueError as error:
            raise ResourceKeyError("AC-30", str(error)) from error


def _sorted_values(values: Iterable[CanonicalValue]) -> tuple[CanonicalValue, ...]:
    return tuple(sorted(values, key=canonical_bytes))


def _encode_template(template: ResourceTemplate) -> CanonicalValue:
    return canonical_object(
        (("resource_kind", template.resource_kind), ("id_path", template.id_path))
    )


def _encode_pair(pair: GoalPair) -> CanonicalValue:
    match pair.source:
        case PayloadSource(path):
            source = canonical_object((("payload_path", path),))
        case ConstantSource(value):
            source = canonical_object((("constant", value),))
        case _:
            assert_never(pair.source)
    return canonical_object((("state_path", pair.state_path), ("source", source)))


def _encode_goal(goal: StateGoal | EffectGoal) -> CanonicalValue:
    match goal:
        case StateGoal(resource, pairs):
            return canonical_object(
                (
                    ("type", "STATE"),
                    ("resource", _encode_template(resource)),
                    ("pairs", tuple(_encode_pair(pair) for pair in pairs)),
                )
            )
        case EffectGoal(effect_type):
            return canonical_object((("type", "EFFECT"), ("effect_type", effect_type)))
    assert_never(goal)


def encode_definition(definition: ActionDefinition) -> CanonicalObject:
    """Encode the hashed fields of an action definition under §6.3."""
    ref = definition.target_profile
    members: list[tuple[str, CanonicalValue]] = [
        ("definition_id", definition.definition_id),
        ("version", definition.version),
        ("action_kind", definition.action_kind.name),
        ("retry_safety", definition.retry_safety.name),
        (
            "target_profile",
            canonical_object((("profile_id", ref.profile_id), ("version", ref.version))),
        ),
        ("payload_schema_hash", definition.payload_schema_hash),
        (
            "resources",
            _sorted_values(_encode_template(template) for template in definition.resources),
        ),
        ("goal", _encode_goal(definition.goal)),
        ("applied_response_classes", _sorted_values(definition.applied_response_classes)),
        ("definitive_rejection_codes", _sorted_values(definition.definitive_rejection_codes)),
        ("attempt_budget", definition.attempt_budget),
        ("settle_ms", definition.settle_ms),
        ("max_evidence_age_ms", definition.max_evidence_age_ms),
        ("max_dispatch_latency_ms", definition.max_dispatch_latency_ms),
        ("write_bumps_state_version", definition.write_bumps_state_version),
    ]
    if definition.command_expiry_ms is not None:
        members.append(("command_expiry_ms", definition.command_expiry_ms))
    return canonical_object(members)


def _encode_source(source: SourceDeclaration) -> CanonicalValue:
    members: list[tuple[str, CanonicalValue]] = [
        ("source_id", source.source_id),
        ("endpoint", source.endpoint),
        ("pushes", source.pushes),
        ("tenant_binding", source.tenant_binding.name),
        ("authoritative_for", _sorted_values(kind.name for kind in source.authoritative_for)),
        ("read_semantics", source.read_semantics.name),
        ("state_versioned", source.state_versioned),
    ]
    if source.verification_key_ref is not None:
        members.append(("verification_key_ref", source.verification_key_ref))
    return canonical_object(members)


def _encode_kind(kind: ResourceKind) -> CanonicalValue:
    return canonical_object((("name", kind.name), ("id_case", kind.id_case.name)))


def encode_profile(profile: TargetProfile) -> CanonicalObject:
    """Encode profile fields with unordered declarations sorted under §6.3."""
    members: list[tuple[str, CanonicalValue]] = [
        ("profile_id", profile.profile_id),
        ("version", profile.version),
        ("adapter_id", profile.adapter_id),
        ("adapter_version", profile.adapter_version),
        ("capabilities", _sorted_values(cap.name for cap in profile.capabilities)),
        ("resource_kinds", _sorted_values(_encode_kind(kind) for kind in profile.resource_kinds)),
        ("sources", _sorted_values(_encode_source(source) for source in profile.sources)),
        ("max_clock_skew_ms", profile.max_clock_skew_ms),
        ("max_transit_ms", profile.max_transit_ms),
        ("operation_key_echo", profile.operation_key_echo),
        ("status_applied_means_effect", profile.status_applied_means_effect),
    ]
    if profile.dedup_window_ms is not None:
        members.append(("dedup_window_ms", profile.dedup_window_ms))
    return canonical_object(members)


def encode_resource_key(key: ResourceKey) -> CanonicalObject:
    """Encode the three resource-key components under §6.3."""
    return canonical_object(
        (
            ("tenant_id", key.tenant_id),
            ("resource_kind", key.resource_kind),
            ("resource_id", key.resource_id),
        )
    )


def payload_hash(payload: CanonicalValue) -> str:
    """Hash the canonical request payload."""
    return canonical_hash(HashKind.REQUEST_PAYLOAD, payload)


def payload_schema_hash(schema: CanonicalValue) -> str:
    """Hash the canonical payload schema document."""
    return canonical_hash(HashKind.PAYLOAD_SCHEMA, schema)


def definition_hash(definition: ActionDefinition) -> str:
    """Hash the action definition's §6.3 encoding."""
    return canonical_hash(HashKind.ACTION_DEFINITION, encode_definition(definition))


def profile_hash(profile: TargetProfile) -> str:
    """Hash the target profile's §6.3 encoding."""
    return canonical_hash(HashKind.TARGET_PROFILE, encode_profile(profile))


def _encode_request(
    definition: ActionDefinition,
    tenant_id: str,
    resource_keys: tuple[ResourceKey, ...],
    payload: CanonicalValue,
) -> CanonicalObject:
    if not resource_keys:
        raise ActionRuleError("§3", "resource_keys must be non-empty")
    if any(key.tenant_id != tenant_id for key in resource_keys):
        raise ActionRuleError("AC-34", "resource keys must belong to the request tenant")
    return canonical_object(
        (
            ("definition_id", definition.definition_id),
            ("definition_version", definition.version),
            ("definition_hash", definition_hash(definition)),
            ("tenant_id", tenant_id),
            (
                "resource_keys",
                _sorted_values(encode_resource_key(key) for key in set(resource_keys)),
            ),
            ("payload_hash", payload_hash(payload)),
        )
    )


def request_hash(
    definition: ActionDefinition,
    tenant_id: str,
    resource_keys: tuple[ResourceKey, ...],
    payload: CanonicalValue,
) -> str:
    """Hash an admitted request's definition, tenant, resource keys, and payload."""
    return canonical_hash(
        HashKind.ADMITTED_REQUEST, _encode_request(definition, tenant_id, resource_keys, payload)
    )


def target_request_hash(
    adapter_id: str, adapter_version: int, operation_key: str, rendering: CanonicalValue
) -> str:
    """Bind a canonical target request rendering to its adapter and operation key."""
    _require_type(adapter_id, str, "adapter_id")
    _bounded_int(adapter_version, 1, "adapter_version", "§4")
    _require_type(operation_key, str, "operation_key")
    if not adapter_id or not operation_key:
        raise ActionRuleError("§6.3", "adapter_id and operation_key must be non-empty")
    return canonical_hash(
        HashKind.TARGET_REQUEST,
        canonical_object(
            (
                ("adapter_id", adapter_id),
                ("adapter_version", adapter_version),
                ("operation_key", operation_key),
                ("rendering", rendering),
            )
        ),
    )


def content_hash(media_type: str, sha256_hex: str) -> str:
    """Hash a content reference's media type and raw-byte SHA-256 digest."""
    _require_type(media_type, str, "media_type")
    _match_field(sha256_hex, r"[0-9a-f]{64}", "sha256_hex", "§6.3")
    return canonical_hash(
        HashKind.EVIDENCE_CONTENT,
        canonical_object((("media_type", media_type), ("sha256", sha256_hex))),
    )


@overload
def resolve_pointer(value: CanonicalValue, pointer: str) -> CanonicalValue | Missing: ...


@overload
def resolve_pointer(value: StateValue, pointer: str) -> StateValue | Missing: ...


def resolve_pointer(value: StateValue, pointer: str) -> StateValue | Missing:
    """Traverse a JSON Pointer, returning MISSING when it cannot be resolved."""
    _require_type(pointer, str, "pointer")
    if fullmatch(_POINTER, pointer) is None:
        return MISSING

    for encoded in pointer.split("/")[1:]:
        token = encoded.replace("~1", "/").replace("~0", "~")
        if isinstance(value, (CanonicalObject, StateObject)):
            for key, item in value.items:
                if key == token:
                    value = item
                    break
            else:
                return MISSING
        elif type(value) is tuple:
            if len(token) > len(str(len(value))) or fullmatch(r"0|[1-9][0-9]*", token) is None:
                return MISSING
            index = int(token)
            if index >= len(value):
                return MISSING
            value = value[index]
        else:
            return MISSING
    return value


def canonical_resource_key(
    tenant_id: str, template: ResourceTemplate, payload: CanonicalValue, profile: TargetProfile
) -> ResourceKey:
    """Resolve and canonicalize one resource under AC-30 and AC-32."""
    _require_type(tenant_id, str, "tenant_id")
    _require_type(template, ResourceTemplate, "template")
    _require_type(profile, TargetProfile, "profile")
    kinds = tuple(kind for kind in profile.resource_kinds if kind.name == template.resource_kind)
    if not kinds or any(kind.id_case is not kinds[0].id_case for kind in kinds):
        raise ResourceKeyError("AC-32", "resource kind must have one declared case rule")
    resource_id = resolve_pointer(payload, template.id_path)
    if type(resource_id) is not str:
        raise ResourceKeyError("AC-30", "resource ID must be a present string")
    try:
        _check_string(resource_id)
    except CanonicalValueError as error:
        raise ResourceKeyError("AC-30", str(error)) from error
    if kinds[0].id_case is IdCase.ASCII_INSENSITIVE:
        resource_id = resource_id.translate(_ASCII_LOWER)
    return ResourceKey(tenant_id, template.resource_kind, resource_id)


def resource_keys(
    tenant_id: str, definition: ActionDefinition, profile: TargetProfile, payload: CanonicalValue
) -> tuple[ResourceKey, ...]:
    """Resolve resources using the referenced profile and return sorted unique keys."""
    if definition.target_profile != ProfileRef(profile.profile_id, profile.version):
        raise ActionRuleError("AC-5", "profile must match the definition's reference")
    keys = {
        canonical_resource_key(tenant_id, template, payload, profile)
        for template in definition.resources
    }
    return tuple(sorted(keys, key=lambda key: canonical_bytes(encode_resource_key(key))))


def _canonical_state(value: StateValue) -> CanonicalValue | Unrepresentable:
    if type(value) is StateObject:
        members = []
        for key, item in value.items:
            converted = _canonical_state(item)
            if converted is UNREPRESENTABLE:
                return UNREPRESENTABLE
            members.append((key, converted))
        return canonical_object(members)
    if type(value) is tuple:
        items = []
        for item in value:
            converted = _canonical_state(item)
            if converted is UNREPRESENTABLE:
                return UNREPRESENTABLE
            items.append(converted)
        return tuple(items)
    return cast(CanonicalValue | Unrepresentable, value)


def evaluate_goal(goal: StateGoal, payload: CanonicalValue, state: StateValue) -> GoalResult:
    """Evaluate the §3.1 state predicate with E-6 undetermined taking precedence."""
    result = GoalResult.GOAL_HOLDS
    for pair in goal.pairs:
        match pair.source:
            case PayloadSource(path):
                expected = resolve_pointer(payload, path)
                if expected is MISSING:
                    raise ActionRuleError("§3.1", f"admitted payload is missing {path!r}")
            case ConstantSource(constant):
                expected = constant
            case _:
                assert_never(pair.source)

        actual = resolve_pointer(state, pair.state_path)
        if actual is MISSING:
            result = GoalResult.GOAL_UNDETERMINED
            continue
        compared = _canonical_state(actual)
        if compared is UNREPRESENTABLE or type(compared) is not type(expected):
            result = GoalResult.GOAL_UNDETERMINED
        elif result is GoalResult.GOAL_HOLDS and canonical_bytes(compared) != canonical_bytes(
            expected
        ):
            result = GoalResult.GOAL_NOT_HOLDS
    return result


def idempotency_window(
    *,
    retry_safety: RetrySafety,
    history: WriteHistoryOutcome,
    first_intent_at: int | None,
    dedup_window_ms: int | None,
    max_dispatch_latency_ms: int,
    max_clock_skew_ms: int,
    runtime_time: int,
) -> IdempotencyWindow:
    """Derive the conservative §8.2 window for the latest operation."""
    _require_type(retry_safety, RetrySafety, "retry_safety")
    _require_type(history, WriteHistoryOutcome, "history")
    _require_type(runtime_time, int, "runtime_time")
    _require_optional_type(first_intent_at, int, "first_intent_at")
    if dedup_window_ms is not None:
        _bounded_int(dedup_window_ms, 1, "dedup_window_ms", "§8.2")
    _bounded_int(max_dispatch_latency_ms, 1, "max_dispatch_latency_ms", "§8.2")
    _bounded_int(max_clock_skew_ms, 0, "max_clock_skew_ms", "§8.2")
    if (
        retry_safety is not RetrySafety.IDEMPOTENT_WITH_KEY
        or history is not WriteHistoryOutcome.UNKNOWN
        or dedup_window_ms is None
    ):
        return IdempotencyWindow.NOT_APPLICABLE
    if first_intent_at is None:
        raise ActionRuleError("§8.2", "applicable windows need the operation's first intent")

    last_possible_open = first_intent_at + dedup_window_ms
    margin = max_dispatch_latency_ms + max_clock_skew_ms
    if runtime_time + margin <= last_possible_open:
        return IdempotencyWindow.OPEN
    if runtime_time >= last_possible_open + margin:
        return IdempotencyWindow.CLOSED
    return IdempotencyWindow.UNKNOWN


def operation_expires_at(first_intent_at: int, command_expiry_ms: int) -> int:
    """Compute the fixed operation deadline under AC-46."""
    _require_type(first_intent_at, int, "first_intent_at")
    _bounded_int(command_expiry_ms, 1, "command_expiry_ms", "AC-46")
    return first_intent_at + command_expiry_ms


def expiry_deadline_passed(runtime_time: int, expires_at: int, max_clock_skew_ms: int) -> bool:
    """Apply the AC-47 deadline inequality with the declared clock margin."""
    _require_type(runtime_time, int, "runtime_time")
    _require_type(expires_at, int, "expires_at")
    _bounded_int(max_clock_skew_ms, 0, "max_clock_skew_ms", "AC-47")
    return runtime_time >= expires_at + max_clock_skew_ms


def _has_source(profile: TargetProfile, kind: EvidenceKind) -> bool:
    return any(kind in source.authoritative_for for source in profile.sources)


def _has_operation_status(profile: TargetProfile) -> bool:
    return (
        TargetCapability.OPERATION_STATUS_QUERY in profile.capabilities
        and profile.operation_key_echo
        and _has_source(profile, EvidenceKind.OPERATION_STATUS)
    )


def goal_verifiable(definition: ActionDefinition, profile: TargetProfile) -> bool:
    """Check for the capability and authoritative source required by OUTCOME §2.3."""
    match definition.action_kind:
        case ActionKind.STATE:
            return TargetCapability.STATE_READ in profile.capabilities and _has_source(
                profile, EvidenceKind.STATE_READ
            )
        case ActionKind.EFFECT:
            return (
                TargetCapability.EFFECT_EVENTS in profile.capabilities
                and profile.operation_key_echo
                and _has_source(profile, EvidenceKind.EFFECT_EVENT)
            ) or (_has_operation_status(profile) and profile.status_applied_means_effect)
    assert_never(definition.action_kind)


def validate_profile(profile: TargetProfile) -> tuple[str, ...]:
    """Return all profile-only §9 violations in rule order."""
    capabilities = profile.capabilities
    violations = []
    if (profile.dedup_window_ms is not None) != (
        TargetCapability.OPERATION_KEY_DEDUP in capabilities
    ):
        violations.append("AC-54")
    if profile.operation_key_echo != bool(
        capabilities & {TargetCapability.OPERATION_STATUS_QUERY, TargetCapability.EFFECT_EVENTS}
    ):
        violations.append("AC-55")
    if any(
        (capability in capabilities) != _has_source(profile, kind)
        for capability, kind in (
            (TargetCapability.STATE_READ, EvidenceKind.STATE_READ),
            (TargetCapability.OPERATION_STATUS_QUERY, EvidenceKind.OPERATION_STATUS),
            (TargetCapability.EFFECT_EVENTS, EvidenceKind.EFFECT_EVENT),
        )
    ):
        violations.append("AC-56")
    if (
        profile.status_applied_means_effect
        and TargetCapability.OPERATION_STATUS_QUERY not in capabilities
    ) or any(
        source.state_versioned and EvidenceKind.STATE_READ not in source.authoritative_for
        for source in profile.sources
    ):
        violations.append("AC-59")
    source_ids = {source.source_id for source in profile.sources}
    if (
        len(source_ids) != len(profile.sources)
        or source_ids & {"agent", "operator", "unknown"}
        or any(
            (source.verification_key_ref is not None) != source.pushes for source in profile.sources
        )
    ):
        violations.append("AC-62")
    return tuple(violations)


def validate_definition(definition: ActionDefinition, profile: TargetProfile) -> tuple[str, ...]:
    """Return profile reference and §9 definition violations in rule order."""
    capabilities = profile.capabilities
    violations = []
    if definition.target_profile != ProfileRef(profile.profile_id, profile.version):
        violations.append("AC-5")
    if (
        definition.retry_safety is RetrySafety.IDEMPOTENT_WITH_KEY
        and TargetCapability.OPERATION_KEY_DEDUP not in capabilities
    ):
        violations.append("AC-50")
    if definition.retry_safety is RetrySafety.NEVER_RETRY and definition.attempt_budget != 1:
        violations.append("AC-51")
    if (definition.action_kind is ActionKind.STATE) != isinstance(definition.goal, StateGoal):
        violations.append("AC-52")
    if (
        definition.definitive_rejection_codes
        and TargetCapability.DEFINITIVE_REJECTION not in capabilities
    ):
        violations.append("AC-53")
    if profile.dedup_window_ms is not None and (
        profile.dedup_window_ms <= definition.max_dispatch_latency_ms + profile.max_clock_skew_ms
    ):
        violations.append("AC-54")
    declared_kinds = {kind.name for kind in profile.resource_kinds}
    if any(template.resource_kind not in declared_kinds for template in definition.resources) or (
        isinstance(definition.goal, StateGoal)
        and definition.goal.resource not in definition.resources
    ):
        violations.append("AC-57")
    if isinstance(definition.goal, StateGoal):
        for pair in definition.goal.pairs:
            if isinstance(pair.source, ConstantSource):
                try:
                    _check_constant(pair.source.constant)
                except ActionRuleError:
                    violations.append("AC-58")
                    break
    if definition.write_bumps_state_version and (
        definition.action_kind is not ActionKind.STATE
        or not any(source.state_versioned for source in profile.sources)
    ):
        violations.append("AC-60")
    if (
        definition.command_expiry_ms is not None
        and TargetCapability.COMMAND_EXPIRY not in capabilities
    ):
        violations.append("AC-61")
    if definition.max_dispatch_latency_ms <= profile.max_transit_ms:
        violations.append("AC-63")
    return tuple(violations)


def definition_warnings(
    definition: ActionDefinition, profile: TargetProfile
) -> tuple[DefinitionWarning, ...]:
    """Report missing machine resolution and goal verification under OUTCOME §6.1."""
    capabilities = profile.capabilities
    status_query = _has_operation_status(profile)
    effect_absent_source = status_query or (
        definition.action_kind is ActionKind.STATE
        and definition.write_bumps_state_version
        and TargetCapability.STATE_READ in capabilities
        and any(
            source.state_versioned and EvidenceKind.STATE_READ in source.authoritative_for
            for source in profile.sources
        )
    )
    expiry_supported = (
        TargetCapability.COMMAND_EXPIRY in capabilities
        and definition.command_expiry_ms is not None
        and effect_absent_source
    )
    warnings = []
    if not (
        status_query or TargetCapability.TARGET_CANCELLATION in capabilities or expiry_supported
    ):
        warnings.append(DefinitionWarning.NO_UNKNOWN_OUTCOME_RESOLUTION)
    if not goal_verifiable(definition, profile):
        warnings.append(DefinitionWarning.GOAL_NOT_VERIFIABLE)
    return tuple(warnings)
