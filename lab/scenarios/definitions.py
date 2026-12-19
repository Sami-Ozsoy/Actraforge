"""Version-one device profiles and action definitions."""

from dataclasses import replace
from types import MappingProxyType

from actraforge.domain import (
    ActionDefinition,
    ActionKind,
    EffectGoal,
    EvidenceKind,
    GoalPair,
    IdCase,
    PayloadSource,
    ProfileRef,
    ReadSemantics,
    ResourceKind,
    ResourceTemplate,
    RetrySafety,
    SourceDeclaration,
    StateGoal,
    TargetCapability,
    TargetProfile,
    TenantBinding,
    payload_schema_hash,
    to_canonical,
)


def _profile(*, full: bool) -> TargetProfile:
    capabilities = {TargetCapability.STATE_READ}
    authoritative_for = {EvidenceKind.TARGET_RESPONSE, EvidenceKind.STATE_READ}
    if full:
        capabilities.update(
            (
                TargetCapability.OPERATION_KEY_DEDUP,
                TargetCapability.OPERATION_STATUS_QUERY,
                TargetCapability.DEFINITIVE_REJECTION,
                TargetCapability.EFFECT_EVENTS,
            )
        )
        authoritative_for.update((EvidenceKind.OPERATION_STATUS, EvidenceKind.EFFECT_EVENT))
    return TargetProfile(
        profile_id="lab.device_full" if full else "lab.device_bare",
        version=1,
        adapter_id="lab.device",
        adapter_version=1,
        capabilities=frozenset(capabilities),
        resource_kinds=(ResourceKind("device", IdCase.SENSITIVE),),
        sources=(
            SourceDeclaration(
                source_id="device",
                endpoint="lab.device",
                verification_key_ref=None,
                pushes=False,
                tenant_binding=TenantBinding.CREDENTIAL,
                authoritative_for=frozenset(authoritative_for),
                read_semantics=ReadSemantics.LIVE,
                state_versioned=full,
            ),
        ),
        max_clock_skew_ms=100,
        max_transit_ms=1000,
        dedup_window_ms=600_000 if full else None,
        operation_key_echo=full,
        status_applied_means_effect=full,
    )


FULL_PROFILE = _profile(full=True)
BARE_PROFILE = _profile(full=False)
QUEUE_PROFILE = replace(
    FULL_PROFILE,
    profile_id="lab.device_queue",
    capabilities=frozenset(
        {
            TargetCapability.OPERATION_STATUS_QUERY,
            TargetCapability.STATE_READ,
            TargetCapability.EFFECT_EVENTS,
            TargetCapability.COMMAND_EXPIRY,
        }
    ),
    dedup_window_ms=None,
    sources=(
        replace(
            FULL_PROFILE.sources[0],
            source_id="hub",
            state_versioned=False,
            authoritative_for=frozenset(
                {
                    EvidenceKind.TARGET_RESPONSE,
                    EvidenceKind.OPERATION_STATUS,
                    EvidenceKind.EFFECT_EVENT,
                }
            ),
        ),
        replace(
            FULL_PROFILE.sources[0],
            source_id="shadow",
            read_semantics=ReadSemantics.SNAPSHOT,
            authoritative_for=frozenset({EvidenceKind.STATE_READ}),
        ),
    ),
)
PROFILES = MappingProxyType(
    {profile.profile_id: profile for profile in (FULL_PROFILE, BARE_PROFILE, QUEUE_PROFILE)}
)
_DEVICE = ResourceTemplate("device", "/device")


def _schema_hash(update: bool) -> str:
    properties: dict[str, object] = {"device": {"type": "string", "minLength": 1, "maxLength": 256}}
    if update:
        properties["config"] = {
            "type": "object",
            "properties": {"mode": {"type": "string"}, "interval_s": {"type": "integer"}},
            "required": ["mode", "interval_s"],
            "additionalProperties": False,
        }
    return payload_schema_hash(
        to_canonical(
            {
                "type": "object",
                "properties": properties,
                "required": list(properties),
                "additionalProperties": False,
            }
        )
    )


def _definition(
    profile: TargetProfile, *, update: bool, retry: RetrySafety, budget: int
) -> ActionDefinition:
    full = profile is FULL_PROFILE
    queue = profile is QUEUE_PROFILE
    prefix = "device" if full else profile.profile_id.removeprefix("lab.")
    operation = "update_config" if update else "reboot"
    return ActionDefinition(
        definition_id=f"{prefix}.{operation}",
        version=1,
        description="Replace the device configuration" if update else "Reboot the device",
        action_kind=ActionKind.STATE if update else ActionKind.EFFECT,
        retry_safety=retry,
        target_profile=ProfileRef(profile.profile_id, profile.version),
        payload_schema_hash=_schema_hash(update),
        resources=(_DEVICE,),
        goal=(
            StateGoal(_DEVICE, (GoalPair("/config", PayloadSource("/config")),))
            if update
            else EffectGoal("device.rebooted")
        ),
        applied_response_classes=frozenset({"APPLIED"} if update else ()),
        definitive_rejection_codes=frozenset({"CONFIG_UNSUPPORTED"} if update and full else ()),
        attempt_budget=budget,
        settle_ms=500,
        max_evidence_age_ms=60_000,
        max_dispatch_latency_ms=5000,
        write_bumps_state_version=update and (full or queue),
        command_expiry_ms=4000 if queue else None,
    )


FULL_UPDATE = _definition(
    FULL_PROFILE, update=True, retry=RetrySafety.IDEMPOTENT_WITH_KEY, budget=3
)
FULL_REBOOT = _definition(FULL_PROFILE, update=False, retry=RetrySafety.RECONCILE_FIRST, budget=2)
BARE_UPDATE = _definition(BARE_PROFILE, update=True, retry=RetrySafety.RECONCILE_FIRST, budget=2)
BARE_REBOOT = _definition(BARE_PROFILE, update=False, retry=RetrySafety.NEVER_RETRY, budget=1)
QUEUE_UPDATE = _definition(QUEUE_PROFILE, update=True, retry=RetrySafety.RECONCILE_FIRST, budget=2)
QUEUE_REBOOT = _definition(QUEUE_PROFILE, update=False, retry=RetrySafety.RECONCILE_FIRST, budget=2)
DEFINITIONS = MappingProxyType(
    {
        definition.definition_id: definition
        for definition in (
            FULL_UPDATE,
            FULL_REBOOT,
            BARE_UPDATE,
            BARE_REBOOT,
            QUEUE_UPDATE,
            QUEUE_REBOOT,
        )
    }
)
