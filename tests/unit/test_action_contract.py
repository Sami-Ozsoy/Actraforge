"""Check action encoding, registration constraints, and pure runtime calculations."""

import re
from collections.abc import Callable
from dataclasses import fields, replace
from hashlib import sha256
from itertools import combinations, product
from pathlib import Path
from typing import cast

import pytest

from actraforge.domain import (
    MISSING,
    UNREPRESENTABLE,
    ActionDefinition,
    ActionKind,
    ActionRuleError,
    CanonicalValue,
    ConstantSource,
    DefinitionWarning,
    EffectGoal,
    EvidenceKind,
    GoalPair,
    GoalSource,
    IdCase,
    IdempotencyWindow,
    PayloadSource,
    Principal,
    PrincipalKind,
    ProfileRef,
    ReadSemantics,
    ResourceKey,
    ResourceKeyError,
    ResourceKind,
    ResourceTemplate,
    RetrySafety,
    SourceDeclaration,
    StateGoal,
    StateObject,
    StateValue,
    TargetCapability,
    TargetProfile,
    TenantBinding,
    WriteHistoryOutcome,
    canonical_object,
    canonical_text,
    content_hash,
    definition_warnings,
    operation_expires_at,
    parse_json_text,
    payload_schema_hash,
    resolve_pointer,
    resource_keys,
    target_request_hash,
    validate_definition,
    validate_profile,
)
from actraforge.domain.action import (
    GoalResult,
    _encode_request,
    canonical_resource_key,
    definition_hash,
    encode_definition,
    encode_profile,
    evaluate_goal,
    expiry_deadline_passed,
    goal_verifiable,
    idempotency_window,
    payload_hash,
    profile_hash,
    request_hash,
)
from actraforge.domain.principal import (
    encode_principal,
)

PATH = Path(__file__).resolve().parents[2] / "docs/contracts/ACTION_CONTRACT.md"
REF = ProfileRef("acme.device", 1)
SCHEMA_HASH = "v1:sha256:bf1f65e336da56681e6753f26695ed088ed18648c4cf0bc9a6c26f48c8430dac"
RESOURCE = ResourceTemplate("device", "/device")
STATE_GOAL = StateGoal(RESOURCE, (GoalPair("/mode", PayloadSource("/mode")),))
EFFECT_GOAL = EffectGoal("device.restart")
DEFINITION = ActionDefinition(
    "device.set_config",
    1,
    "Set the device configuration.",
    ActionKind.STATE,
    RetrySafety.RECONCILE_FIRST,
    REF,
    SCHEMA_HASH,
    (RESOURCE,),
    STATE_GOAL,
    frozenset(),
    frozenset(),
    3,
    0,
    60_000,
    5_000,
    False,
    None,
)
PROFILE = TargetProfile(
    REF.profile_id,
    REF.version,
    "acme-adapter",
    1,
    frozenset(),
    (ResourceKind("device", IdCase.SENSITIVE),),
    (),
    500,
    50,
    None,
    False,
    False,
)
READ = SourceDeclaration(
    "reader",
    "mqtt:device",
    None,
    False,
    TenantBinding.ENDPOINT,
    frozenset({EvidenceKind.STATE_READ}),
    ReadSemantics.LIVE,
    False,
)
STATUS = replace(
    READ, source_id="status", authoritative_for=frozenset({EvidenceKind.OPERATION_STATUS})
)
EVENTS = replace(READ, source_id="events", authoritative_for=frozenset({EvidenceKind.EFFECT_EVENT}))
RESPONSE = replace(
    READ, source_id="response", authoritative_for=frozenset({EvidenceKind.TARGET_RESPONSE})
)


def _v1_hash(text: str) -> str:
    return "v1:sha256:" + sha256(text.encode("utf-8")).hexdigest()


def test_sections_21_and_23_declarations_match_outcome_tables() -> None:
    source = (PATH.parent / "OUTCOME_SEMANTICS.md").read_text(encoding="utf-8")
    action_table = source.split("### 2.1 ", 1)[1].split("### 2.2 ", 1)[0]
    capability_table = source.split("### 2.3 ", 1)[1].split("## 3. ", 1)[0]
    assert [kind.value for kind in ActionKind] == re.findall(r"^\| `([A-Z_]+)`", action_table, re.M)
    assert [cap.value for cap in TargetCapability] == re.findall(
        r"^\| `([A-Z_]+)`", capability_table, re.M
    )


def test_section63_structure_vectors_sv1_sv2_sv3() -> None:
    source = PATH.read_text(encoding="utf-8")
    schema_text = re.search(r"\*\*SV-1\*\*.*?schema `([^`]+)`:\s+`([^`]+)`", source)
    assert schema_text is not None
    schema = parse_json_text(schema_text[1])
    assert canonical_text(canonical_object((("kind", "payload_schema"), ("value", schema)))) == (
        '{"kind":"payload_schema","value":{"type":"object"}}'
    )
    assert payload_schema_hash(schema) == schema_text[2] == SCHEMA_HASH

    goal = StateGoal(
        RESOURCE,
        (
            GoalPair("/config/mode", PayloadSource("/mode")),
            GoalPair("/config/locked", ConstantSource(False)),
        ),
    )
    definition = replace(
        DEFINITION,
        retry_safety=RetrySafety.IDEMPOTENT_WITH_KEY,
        goal=goal,
        definitive_rejection_codes=frozenset({"SCHEMA_INVALID"}),
        settle_ms=2000,
        write_bumps_state_version=True,
    )
    sv2, sv3 = re.findall(
        r"\*\*SV-[23]\*\*[^\n].*?```text\n  ([^\n]+)\n\s+```\n\n\s+Hash: `([^`]+)`", source, re.S
    )
    definition_wrapper = canonical_object(
        (
            ("kind", "action_definition"),
            ("value", encode_definition(definition)),
        )
    )
    assert canonical_text(definition_wrapper) == sv2[0]
    assert definition_hash(definition) == sv2[1]
    assert definition_hash(replace(definition, description="Another description")) == sv2[1]
    payload = parse_json_text('{"device":"dev-1","mode":"eco"}')
    (documented_payload_hash,) = re.findall(r"\(`payload_hash` `([^`]+)`\)", source)
    assert payload_hash(payload) == documented_payload_hash
    keys = (ResourceKey("t-1", "device", "dev-1"),)
    request_wrapper = canonical_object(
        (
            ("kind", "admitted_request"),
            ("value", _encode_request(definition, "t-1", keys, payload)),
        )
    )
    assert canonical_text(request_wrapper) == sv3[0]
    assert request_hash(definition, "t-1", keys, payload) == sv3[1]


def test_section63_encodes_ordered_pairs_tagged_sources_and_empty_sets() -> None:
    pointer = replace(STATE_GOAL, pairs=(GoalPair("/mode", PayloadSource("/a")),))
    constant = replace(STATE_GOAL, pairs=(GoalPair("/mode", ConstantSource("/a")),))
    assert definition_hash(replace(DEFINITION, goal=pointer)) != definition_hash(
        replace(DEFINITION, goal=constant)
    )
    assert encode_definition(DEFINITION).get("applied_response_classes") == ()
    assert encode_definition(DEFINITION).get("definitive_rejection_codes") == ()
    assert "command_expiry_ms" not in encode_definition(DEFINITION)
    assert encode_definition(replace(DEFINITION, command_expiry_ms=1)).get("command_expiry_ms") == 1

    ordered = replace(STATE_GOAL, pairs=pointer.pairs + constant.pairs)
    reversed_pairs = replace(ordered, pairs=ordered.pairs[::-1])
    assert definition_hash(replace(DEFINITION, goal=ordered)) != definition_hash(
        replace(DEFINITION, goal=reversed_pairs)
    )
    second = ResourceTemplate("device", "/second")
    first_order = replace(DEFINITION, resources=(RESOURCE, second))
    assert definition_hash(first_order) == definition_hash(
        replace(first_order, resources=(second, RESOURCE))
    )


def test_section63_remaining_hash_structures_and_canonical_sorting() -> None:
    profile = replace(
        PROFILE,
        sources=(replace(READ, source_id="a"), replace(READ, endpoint="aaa", source_id="b")),
        resource_kinds=(
            ResourceKind("a", IdCase.SENSITIVE),
            ResourceKind("z", IdCase.ASCII_INSENSITIVE),
        ),
        capabilities=frozenset({TargetCapability.STATE_READ, TargetCapability.COMMAND_EXPIRY}),
    )
    source_z = (
        '{"authoritative_for":["STATE_READ"],"endpoint":"aaa","pushes":false,'
        '"read_semantics":"LIVE","source_id":"b","state_versioned":false,"tenant_binding":"ENDPOINT"}'
    )
    source_a = (
        '{"authoritative_for":["STATE_READ"],"endpoint":"mqtt:device","pushes":false,'
        '"read_semantics":"LIVE","source_id":"a","state_versioned":false,"tenant_binding":"ENDPOINT"}'
    )
    expected = (
        '{"adapter_id":"acme-adapter","adapter_version":1,"capabilities":["COMMAND_EXPIRY","STATE_READ"],'
        '"max_clock_skew_ms":500,"max_transit_ms":50,"operation_key_echo":false,'
        '"profile_id":"acme.device","resource_kinds":[{"id_case":"ASCII_INSENSITIVE","name":"z"},'
        '{"id_case":"SENSITIVE","name":"a"}],"sources":[' + source_z + "," + source_a + "],"
        '"status_applied_means_effect":false,"version":1}'
    )
    assert canonical_text(encode_profile(profile)) == expected
    assert profile_hash(profile) == _v1_hash('{"kind":"target_profile","value":' + expected + "}")
    assert profile_hash(profile) == profile_hash(
        replace(profile, sources=profile.sources[::-1], resource_kinds=profile.resource_kinds[::-1])
    )
    assert target_request_hash("adapter", 1, "key", (True, 1)) == _v1_hash(
        '{"kind":"target_request","value":{"adapter_id":"adapter","adapter_version":1,'
        '"operation_key":"key","rendering":[true,1]}}'
    )
    digest = "ab" * 32
    assert content_hash("application/json", digest) == _v1_hash(
        f'{{"kind":"evidence_content","value":{{"media_type":"application/json","sha256":"{digest}"}}}}'
    )


def test_section63_encodes_enum_names_when_values_differ(monkeypatch: pytest.MonkeyPatch) -> None:
    profile = replace(
        PROFILE, sources=(READ,), capabilities=frozenset({TargetCapability.STATE_READ})
    )
    principal = Principal(PrincipalKind.USER, "u-1", "t-1", "alice", None)
    expected_definition = encode_definition(DEFINITION)
    expected_profile = encode_profile(profile)
    expected_principal = encode_principal(principal)
    for member in (
        ActionKind.STATE,
        RetrySafety.RECONCILE_FIRST,
        TenantBinding.ENDPOINT,
        EvidenceKind.STATE_READ,
        ReadSemantics.LIVE,
        IdCase.SENSITIVE,
        TargetCapability.STATE_READ,
        PrincipalKind.USER,
    ):
        monkeypatch.setattr(member, "_value_", f"wire-{member.name}")

    assert encode_definition(DEFINITION) == expected_definition
    assert encode_profile(profile) == expected_profile
    assert encode_principal(principal) == expected_principal


@pytest.mark.parametrize(("adapter_id", "operation_key"), [("", "key"), ("adapter", "")])
def test_section63_target_request_hash_rejects_empty_ids(
    adapter_id: str, operation_key: str
) -> None:
    with pytest.raises(ActionRuleError) as caught:
        target_request_hash(adapter_id, 1, operation_key, False)
    assert caught.value.rule == "§6.3"


@pytest.mark.parametrize("invalid_id", [None, False, 1, "", "😀" * 257])
def test_ac30_rejects_missing_or_invalid_ids(invalid_id: CanonicalValue) -> None:
    payload = canonical_object((("device", invalid_id),))
    with pytest.raises(ResourceKeyError, match="AC-30") as caught:
        canonical_resource_key("t", RESOURCE, payload, PROFILE)
    assert caught.value.rule == "AC-30"


def test_ac30_ac32_ac33_resource_case_length_scope_and_deduplication() -> None:
    profile = replace(PROFILE, resource_kinds=(ResourceKind("device", IdCase.ASCII_INSENSITIVE),))
    payload = parse_json_text('{"device":"ÄZ","same":"Äz","second":"Aa","tenant_id":"untrusted"}')
    definition = replace(
        DEFINITION,
        resources=(
            RESOURCE,
            ResourceTemplate("device", "/same"),
            ResourceTemplate("device", "/second"),
        ),
    )
    assert canonical_resource_key("t", RESOURCE, payload, profile) == ResourceKey(
        "t", "device", "Äz"
    )
    assert canonical_resource_key("t", RESOURCE, payload, PROFILE) == ResourceKey(
        "t", "device", "ÄZ"
    )
    assert resource_keys("t", definition, profile, payload) == (
        ResourceKey("t", "device", "aa"),
        ResourceKey("t", "device", "Äz"),
    )
    first, second = resource_keys("t", definition, profile, payload)
    assert request_hash(definition, "t", (first, second), payload) == request_hash(
        definition, "t", (second, first), payload
    )

    max_length = "😀" * 256
    assert (
        canonical_resource_key("t", ResourceTemplate("device", ""), max_length, PROFILE).resource_id
        == max_length
    )
    with pytest.raises(ResourceKeyError, match="AC-30"):
        canonical_resource_key("t", RESOURCE, parse_json_text("{}"), profile)
    with pytest.raises(ResourceKeyError, match="AC-32"):
        canonical_resource_key("t", ResourceTemplate("unknown", "/device"), payload, profile)
    with pytest.raises(ResourceKeyError, match="AC-30"):
        canonical_resource_key("t", ResourceTemplate("device", ""), "J\u030c", profile)


@pytest.mark.parametrize(
    ("keys", "rule"),
    [
        ((ResourceKey("t-1", "device", "dev-1"), ResourceKey("t-2", "device", "dev-2")), "AC-34"),
        ((), "§3"),
    ],
)
def test_request_hash_rejects_invalid_resource_scope(
    keys: tuple[ResourceKey, ...], rule: str
) -> None:
    with pytest.raises(ActionRuleError) as caught:
        request_hash(DEFINITION, "t-1", keys, parse_json_text('{"device":"dev-1"}'))
    assert caught.value.rule == rule


def test_ac33_request_hash_collapses_equal_resource_keys() -> None:
    payload = parse_json_text('{"device":"dev-1"}')
    key = ResourceKey("t-1", "device", "dev-1")
    assert request_hash(DEFINITION, "t-1", (key, replace(key)), payload) == request_hash(
        DEFINITION, "t-1", (key,), payload
    )


def test_ac34_resource_keys_reject_empty_tenants() -> None:
    payload = parse_json_text('{"device":"dev-1"}')
    with pytest.raises(ResourceKeyError, match="AC-34"):
        ResourceKey("", "device", "dev-1")
    with pytest.raises(ResourceKeyError, match="AC-34"):
        canonical_resource_key("", RESOURCE, payload, PROFILE)
    with pytest.raises(ResourceKeyError, match="AC-34"):
        resource_keys("", DEFINITION, PROFILE, payload)


def test_rfc6901_pointer_escapes_indices_and_absence() -> None:
    payload = parse_json_text('{"":{"a/b":{"~1":[null,true]}}, "00": 5}')
    assert resolve_pointer(payload, "") is payload
    assert resolve_pointer(payload, "//a~1b/~01/0") is None
    assert resolve_pointer(payload, "//a~1b/~01/1") is True
    assert resolve_pointer(payload, "/00") == 5
    for index in ("00", "-", "2", "+1", "1.0", "\u0661", "9" * 5000):
        assert resolve_pointer(payload, f"//a~1b/~01/{index}") is MISSING
    assert resolve_pointer(payload, "/bad~2") is MISSING
    for malformed in ("a", "/~", "/~2", "/~~0"):
        with pytest.raises(ActionRuleError, match=r"§3\.1"):
            PayloadSource(malformed)


@pytest.mark.parametrize(
    ("state", "result"),
    [
        (parse_json_text('{"mode":[1]}'), GoalResult.GOAL_HOLDS),
        (parse_json_text('{"mode":[2]}'), GoalResult.GOAL_NOT_HOLDS),
        (parse_json_text('{"mode":[true]}'), GoalResult.GOAL_NOT_HOLDS),
        (parse_json_text("{}"), GoalResult.GOAL_UNDETERMINED),
        (parse_json_text('{"mode":null}'), GoalResult.GOAL_UNDETERMINED),
        (StateObject((("mode", (UNREPRESENTABLE,)),)), GoalResult.GOAL_UNDETERMINED),
        (
            StateObject((("mode", (StateObject((("bad", UNREPRESENTABLE),)),)),)),
            GoalResult.GOAL_UNDETERMINED,
        ),
    ],
)
def test_e6_state_goal_is_three_valued(state: StateValue, result: GoalResult) -> None:
    assert evaluate_goal(STATE_GOAL, parse_json_text('{"mode":[1]}'), state) is result


def test_e6_undetermined_overrides_mismatch_and_missing_payload_is_an_error() -> None:
    goal = StateGoal(
        RESOURCE,
        (
            GoalPair("/b", ConstantSource("expected")),
            GoalPair("/a", ConstantSource(None)),
        ),
    )
    state = parse_json_text('{"b":"wrong"}')
    assert evaluate_goal(goal, None, state) is GoalResult.GOAL_UNDETERMINED
    assert (
        evaluate_goal(goal, None, parse_json_text('{"a":null,"b":"expected"}'))
        is GoalResult.GOAL_HOLDS
    )
    data = parse_json_text('{"mode":true}')
    assert (
        evaluate_goal(STATE_GOAL, data, parse_json_text('{"mode":1}'))
        is GoalResult.GOAL_UNDETERMINED
    )
    with pytest.raises(ActionRuleError, match=r"§3\.1") as caught:
        evaluate_goal(STATE_GOAL, None, parse_json_text("{}"))
    assert caught.value.rule == "§3.1"
    marker_free_state = StateObject((("mode", StateObject((("level", 5),))),))
    assert (
        evaluate_goal(STATE_GOAL, parse_json_text('{"mode":{"level":5}}'), marker_free_state)
        is GoalResult.GOAL_HOLDS
    )


def test_section82_conservative_window_boundaries_and_not_applicable() -> None:
    for runtime, result in (
        (106, IdempotencyWindow.OPEN),
        (107, IdempotencyWindow.OPEN),
        (108, IdempotencyWindow.UNKNOWN),
        (112, IdempotencyWindow.UNKNOWN),
        (113, IdempotencyWindow.CLOSED),
        (114, IdempotencyWindow.CLOSED),
    ):
        assert (
            idempotency_window(
                retry_safety=RetrySafety.IDEMPOTENT_WITH_KEY,
                history=WriteHistoryOutcome.UNKNOWN,
                runtime_time=runtime,
                first_intent_at=100,
                dedup_window_ms=10,
                max_dispatch_latency_ms=2,
                max_clock_skew_ms=1,
            )
            is result
        )
    for retry, history, dedup in product(RetrySafety, WriteHistoryOutcome, (None, 10)):
        if (
            retry is RetrySafety.IDEMPOTENT_WITH_KEY
            and history is WriteHistoryOutcome.UNKNOWN
            and dedup is not None
        ):
            with pytest.raises(ActionRuleError, match=r"§8\.2"):
                idempotency_window(
                    retry_safety=retry,
                    history=history,
                    runtime_time=100,
                    first_intent_at=None,
                    dedup_window_ms=dedup,
                    max_dispatch_latency_ms=2,
                    max_clock_skew_ms=1,
                )
        else:
            assert (
                idempotency_window(
                    retry_safety=retry,
                    history=history,
                    runtime_time=100,
                    first_intent_at=None,
                    dedup_window_ms=dedup,
                    max_dispatch_latency_ms=2,
                    max_clock_skew_ms=1,
                )
                is IdempotencyWindow.NOT_APPLICABLE
            )


def test_ac46_ac47_expiry_boundaries() -> None:
    assert operation_expires_at(100, 25) == 125
    assert not expiry_deadline_passed(129, 125, 5)
    assert expiry_deadline_passed(130, 125, 5)
    assert expiry_deadline_passed(131, 125, 5)
    with pytest.raises(ActionRuleError, match="AC-46"):
        operation_expires_at(100, 0)
    with pytest.raises(TypeError):
        expiry_deadline_passed(True, 125, 5)
    with pytest.raises(TypeError):
        operation_expires_at(100, True)


@pytest.mark.parametrize(
    ("profile", "rule"),
    [
        (replace(PROFILE, dedup_window_ms=9000), "AC-54"),
        (replace(PROFILE, capabilities=frozenset({TargetCapability.OPERATION_KEY_DEDUP})), "AC-54"),
        (replace(PROFILE, operation_key_echo=True), "AC-55"),
        (
            replace(
                PROFILE, capabilities=frozenset({TargetCapability.EFFECT_EVENTS}), sources=(EVENTS,)
            ),
            "AC-55",
        ),
        (replace(PROFILE, sources=(READ,)), "AC-56"),
        (replace(PROFILE, capabilities=frozenset({TargetCapability.STATE_READ})), "AC-56"),
        (replace(PROFILE, status_applied_means_effect=True), "AC-59"),
        (replace(PROFILE, sources=(replace(RESPONSE, state_versioned=True),)), "AC-59"),
        (replace(PROFILE, sources=(replace(RESPONSE, pushes=True),)), "AC-62"),
        (replace(PROFILE, sources=(replace(RESPONSE, verification_key_ref="ref"),)), "AC-62"),
        (replace(PROFILE, sources=(RESPONSE, RESPONSE)), "AC-62"),
        *[
            (replace(PROFILE, sources=(replace(RESPONSE, source_id=reserved),)), "AC-62")
            for reserved in ("agent", "operator", "unknown")
        ],
    ],
)
def test_profile_section9_minimal_violations(profile: TargetProfile, rule: str) -> None:
    assert validate_profile(profile) == (rule,)
    assert validate_profile(PROFILE) == ()


@pytest.mark.parametrize(
    ("definition", "profile", "rule"),
    [
        (replace(DEFINITION, retry_safety=RetrySafety.IDEMPOTENT_WITH_KEY), PROFILE, "AC-50"),
        (replace(DEFINITION, retry_safety=RetrySafety.NEVER_RETRY), PROFILE, "AC-51"),
        (replace(DEFINITION, goal=EFFECT_GOAL), PROFILE, "AC-52"),
        (replace(DEFINITION, definitive_rejection_codes=frozenset({"CODE"})), PROFILE, "AC-53"),
        (
            DEFINITION,
            replace(
                PROFILE,
                capabilities=frozenset({TargetCapability.OPERATION_KEY_DEDUP}),
                dedup_window_ms=5500,
            ),
            "AC-54",
        ),
        (DEFINITION, replace(PROFILE, resource_kinds=()), "AC-57"),
        (
            replace(
                DEFINITION, goal=replace(STATE_GOAL, resource=ResourceTemplate("device", "/other"))
            ),
            PROFILE,
            "AC-57",
        ),
        (replace(DEFINITION, write_bumps_state_version=True), PROFILE, "AC-60"),
        (
            replace(
                DEFINITION,
                action_kind=ActionKind.EFFECT,
                goal=EFFECT_GOAL,
                write_bumps_state_version=True,
            ),
            replace(
                PROFILE,
                capabilities=frozenset({TargetCapability.STATE_READ}),
                sources=(replace(READ, state_versioned=True),),
            ),
            "AC-60",
        ),
        (replace(DEFINITION, command_expiry_ms=10), PROFILE, "AC-61"),
        (DEFINITION, replace(PROFILE, max_transit_ms=5000), "AC-63"),
    ],
)
def test_definition_section9_minimal_violations(
    definition: ActionDefinition, profile: TargetProfile, rule: str
) -> None:
    assert validate_definition(definition, profile) == (rule,)
    assert validate_definition(DEFINITION, PROFILE) == ()


@pytest.mark.parametrize(
    "profile",
    [replace(PROFILE, profile_id="other.device"), replace(PROFILE, version=2)],
    ids=("profile-id", "version"),
)
def test_ac5_requires_the_referenced_profile(profile: TargetProfile) -> None:
    assert validate_definition(DEFINITION, profile) == ("AC-5",)
    invalid = replace(DEFINITION, retry_safety=RetrySafety.IDEMPOTENT_WITH_KEY, goal=EFFECT_GOAL)
    assert validate_definition(invalid, profile) == ("AC-5", "AC-50", "AC-52")
    with pytest.raises(ActionRuleError) as caught:
        resource_keys("t-1", DEFINITION, profile, None)
    assert caught.value.rule == "AC-5"


def test_ac58_local_constant_value_model_and_valid_declaration() -> None:
    assert ConstantSource(True).constant is True
    assert (
        validate_definition(
            replace(
                DEFINITION, goal=replace(STATE_GOAL, pairs=(GoalPair("", ConstantSource(None)),))
            ),
            PROFILE,
        )
        == ()
    )
    for invalid in (2**53, ("e\u0301",), ("\udfff",)):
        with pytest.raises(ActionRuleError, match="AC-58") as caught:
            ConstantSource(invalid)
        assert caught.value.rule == "AC-58"
    with pytest.raises(TypeError):
        ConstantSource(cast(CanonicalValue, [1]))


def _capability_subsets() -> tuple[frozenset[TargetCapability], ...]:
    return tuple(
        frozenset(subset)
        for size in range(len(TargetCapability) + 1)
        for subset in combinations(TargetCapability, size)
    )


def test_profile_section9_validity_over_finite_fields() -> None:
    checked = 0
    for caps, dedup, echo, effect, read_source, status_source, event_source, versioned in product(
        _capability_subsets(), *((False, True),) * 7
    ):
        checked += 1
        sources = tuple(
            source
            for exists, source in (
                (read_source, replace(READ, state_versioned=versioned)),
                (status_source, STATUS),
                (event_source, EVENTS),
            )
            if exists
        )
        profile = replace(
            PROFILE,
            capabilities=caps,
            sources=sources,
            dedup_window_ms=5501 if dedup else None,
            operation_key_echo=echo,
            status_applied_means_effect=effect,
        )
        expected = []
        if dedup != ("OPERATION_KEY_DEDUP" in caps):
            expected.append("AC-54")
        if echo != ("OPERATION_STATUS_QUERY" in caps or "EFFECT_EVENTS" in caps):
            expected.append("AC-55")
        if (read_source, status_source, event_source) != tuple(
            name in caps for name in ("STATE_READ", "OPERATION_STATUS_QUERY", "EFFECT_EVENTS")
        ):
            expected.append("AC-56")
        if effect and "OPERATION_STATUS_QUERY" not in caps:
            expected.append("AC-59")
        assert validate_profile(profile) == tuple(expected)
    assert checked == 32_768


def test_definition_section9_validity_over_finite_fields() -> None:
    checked = 0
    for caps, kind, retry, budget_one, state_goal, rejects, expiry, bumps, versioned in product(
        _capability_subsets(), ActionKind, RetrySafety, *((False, True),) * 6
    ):
        checked += 1
        effective_goal = STATE_GOAL if state_goal else EFFECT_GOAL
        profile = replace(
            PROFILE,
            capabilities=caps,
            dedup_window_ms=5501 if "OPERATION_KEY_DEDUP" in caps else None,
            sources=(replace(READ, state_versioned=True),) if versioned else (),
        )
        definition = replace(
            DEFINITION,
            action_kind=kind,
            retry_safety=retry,
            attempt_budget=1 if budget_one else 2,
            goal=effective_goal,
            definitive_rejection_codes=frozenset({"CODE"}) if rejects else frozenset(),
            command_expiry_ms=1 if expiry else None,
            write_bumps_state_version=bumps,
        )
        expected = tuple(
            rule
            for rule, valid in (
                ("AC-50", retry != "IDEMPOTENT_WITH_KEY" or "OPERATION_KEY_DEDUP" in caps),
                ("AC-51", retry != "NEVER_RETRY" or budget_one),
                ("AC-52", kind == ("STATE" if state_goal else "EFFECT")),
                ("AC-53", not rejects or "DEFINITIVE_REJECTION" in caps),
                ("AC-60", not bumps or (kind == "STATE" and versioned)),
                ("AC-61", not expiry or "COMMAND_EXPIRY" in caps),
            )
            if not valid
        )
        assert validate_definition(definition, profile) == expected
    assert checked == 98_304


def test_outcome_section23_and_61_verifiability_and_unknown_resolution_warnings() -> None:
    effect = replace(DEFINITION, action_kind=ActionKind.EFFECT, goal=EFFECT_GOAL)
    status_profile = replace(
        PROFILE,
        capabilities=frozenset({TargetCapability.OPERATION_STATUS_QUERY}),
        sources=(STATUS,),
        operation_key_echo=True,
    )
    effect_profile = replace(
        PROFILE,
        capabilities=frozenset({TargetCapability.EFFECT_EVENTS}),
        sources=(EVENTS,),
        operation_key_echo=True,
    )
    expiry_profile = replace(
        PROFILE,
        capabilities=frozenset({TargetCapability.COMMAND_EXPIRY, TargetCapability.STATE_READ}),
        sources=(replace(READ, state_versioned=True),),
    )
    assert validate_profile(expiry_profile) == ()
    assert goal_verifiable(DEFINITION, expiry_profile)
    assert not goal_verifiable(DEFINITION, replace(expiry_profile, sources=()))
    assert not goal_verifiable(effect, status_profile)
    assert goal_verifiable(effect, replace(status_profile, status_applied_means_effect=True))
    assert goal_verifiable(effect, effect_profile)
    assert not goal_verifiable(effect, replace(effect_profile, operation_key_echo=False))

    no_resolution = DefinitionWarning.NO_UNKNOWN_OUTCOME_RESOLUTION
    no_verification = DefinitionWarning.GOAL_NOT_VERIFIABLE
    assert definition_warnings(DEFINITION, PROFILE) == (no_resolution, no_verification)
    assert definition_warnings(effect, effect_profile) == (no_resolution,)
    assert definition_warnings(effect, status_profile) == (no_verification,)
    cancellation = replace(PROFILE, capabilities=frozenset({TargetCapability.TARGET_CANCELLATION}))
    assert definition_warnings(effect, cancellation) == (no_verification,)
    assert definition_warnings(DEFINITION, expiry_profile) == (no_resolution,)
    with_expiry = replace(DEFINITION, command_expiry_ms=1, write_bumps_state_version=True)
    assert validate_definition(with_expiry, expiry_profile) == ()
    assert definition_warnings(with_expiry, expiry_profile) == ()
    assert definition_warnings(
        replace(with_expiry, write_bumps_state_version=False), expiry_profile
    ) == (no_resolution,)
    assert definition_warnings(replace(effect, command_expiry_ms=1), expiry_profile) == (
        no_resolution,
        no_verification,
    )


def test_action_records_use_exact_field_types() -> None:
    protected = (
        DEFINITION,
        PROFILE,
        READ,
        RESOURCE,
        STATE_GOAL,
        STATE_GOAL.pairs[0],
        EFFECT_GOAL,
        REF,
        STATE_GOAL.pairs[0].source,
        ResourceKey("t-1", "device", "d-1"),
        PROFILE.resource_kinds[0],
    )
    for record in protected:
        original = {field.name: getattr(record, field.name) for field in fields(record)}
        for name, value in original.items():
            if type(value) is frozenset:
                invalid: object = set(value)
            elif type(value) is tuple:
                invalid = list(value)
            elif type(value) is bool:
                invalid = int(value)
            elif type(value) is int or value is None:
                invalid = True
            elif type(value) is str:
                invalid = ActionKind.STATE
            else:
                invalid = str(value)
            with pytest.raises(TypeError):
                cast(Callable[..., object], type(record))(**(original | {name: invalid}))

    with pytest.raises(TypeError):
        GoalPair("", cast(GoalSource, "payload"))


def test_section9_valid_declarations_exercise_each_capability_requirement() -> None:
    profile = replace(
        PROFILE,
        capabilities=frozenset(TargetCapability),
        dedup_window_ms=5501,
        max_transit_ms=4999,
        operation_key_echo=True,
        status_applied_means_effect=True,
        sources=(
            replace(READ, state_versioned=True),
            replace(STATUS, pushes=True, verification_key_ref="status-key"),
            EVENTS,
        ),
    )
    state_definition = replace(
        DEFINITION,
        retry_safety=RetrySafety.IDEMPOTENT_WITH_KEY,
        definitive_rejection_codes=frozenset({"INVALID"}),
        write_bumps_state_version=True,
        command_expiry_ms=1,
        goal=StateGoal(RESOURCE, (GoalPair("", ConstantSource(1)),)),
    )
    effect_definition = replace(
        DEFINITION,
        action_kind=ActionKind.EFFECT,
        goal=EFFECT_GOAL,
        retry_safety=RetrySafety.NEVER_RETRY,
        attempt_budget=1,
    )
    assert validate_profile(profile) == ()
    assert validate_definition(state_definition, profile) == ()
    assert validate_definition(effect_definition, profile) == ()


def test_action_field_local_constraints() -> None:
    with pytest.raises(ActionRuleError, match="AC-1"):
        ProfileRef("single_segment", 1)
    with pytest.raises(ActionRuleError, match="AC-1"):
        ProfileRef(REF.profile_id, 0)
    with pytest.raises(ActionRuleError, match="§4"):
        ResourceKind("Device", IdCase.SENSITIVE)
    with pytest.raises(ActionRuleError, match=r"§3\.1"):
        EffectGoal("invalid effect")
    with pytest.raises(ActionRuleError, match=r"§3\.1"):
        StateGoal(RESOURCE, ())
    with pytest.raises(ActionRuleError, match="§3"):
        replace(DEFINITION, resources=())
    with pytest.raises(ActionRuleError, match="§3"):
        replace(DEFINITION, settle_ms=-1)
    with pytest.raises(ActionRuleError, match="§3"):
        replace(DEFINITION, max_evidence_age_ms=0)
    with pytest.raises(ActionRuleError, match="§4"):
        replace(PROFILE, max_transit_ms=-1)
    with pytest.raises(ActionRuleError, match="§4"):
        replace(READ, authoritative_for=frozenset())
