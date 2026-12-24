"""Run the published week-four table and check the independent truth oracle."""

import json
from collections.abc import Callable
from dataclasses import dataclass, replace
from pathlib import Path

import pytest

import actraforge.domain.run_loop as run_loop
from actraforge.domain import (
    ActionKind,
    ActionResolution,
    ActionState,
    Attribution,
    Command,
    DefinitionWarning,
    EffectGoal,
    EventType,
    EvidenceAssertion,
    EvidenceKind,
    EvidenceRecord,
    GoalPair,
    IdCase,
    Lifecycle,
    PayloadSource,
    ReadSemantics,
    RecordEvaluation,
    RecordSendStarted,
    RefusalCode,
    ReservationState,
    ResourceKey,
    ResourceKind,
    ResourceTemplate,
    RetrySafety,
    Seal,
    SendState,
    StateGoal,
    TargetCapability,
    TenantBinding,
    TransitionContext,
    TransitionResult,
    apply,
    axes_of,
    definition_warnings,
    to_canonical,
    validate_definition,
    validate_profile,
    write_permitted,
)
from lab.adapters.device import DeviceAdapter
from lab.scenarios import driver as driver_module
from lab.scenarios.definitions import (
    BARE_PROFILE,
    BARE_REBOOT,
    BARE_UPDATE,
    DEFINITIONS,
    FULL_PROFILE,
    FULL_REBOOT,
    FULL_UPDATE,
    PROFILES,
    QUEUE_PROFILE,
)
from lab.simulator.target import BARE_FEATURES, FULL_FEATURES, DeviceState
from lab.simulator.transport import WriteFault
from lab.simulator.truth import TruthKind
from lab.simulator.wire import Delivered, TimedOut
from lab.simulator.world import SimulatedWorld
from lab_support import (
    CREDENTIAL,
    DEVICE,
    TENANT,
    Scenario,
    assert_truth,
    configure,
    run_scenario,
    scenario_payload,
)

CONTRACT = Path(__file__).resolve().parents[2] / "docs" / "contracts" / "SIMULATED_TARGET.md"


@dataclass(frozen=True, slots=True)
class _Row:
    identifier: str
    definition: str
    scenario: Scenario
    faults: tuple[WriteFault, ...]
    retry: bool
    resolution: ActionResolution
    attribution: Attribution
    sends: int
    effects: int


def _token(cell: str) -> str:
    if len(cell) < 3 or not cell.startswith("`") or not cell.endswith("`"):
        raise ValueError(f"Expected a backticked cell, got {cell!r}")
    return cell[1:-1]


def _parse_table(source: str) -> tuple[_Row, ...]:
    _, section = source.split("\n## 9. Expected results\n", 1)
    lines = iter(section.split("\n## 10.", 1)[0].splitlines())
    for line in lines:
        if line.startswith("| # | Definition | Scenario | Faults |"):
            break
    else:
        raise ValueError("Scenario table header is missing")
    if not next(lines, "").startswith("| --- |"):
        raise ValueError("Scenario table separator is missing")
    rows = []
    for line in lines:
        if not line.startswith("|"):
            break
        identifier, definition, scenario, faults, retry, resolution, attribution, sends, effects = (
            cell.strip() for cell in line.split("|")[1:-1]
        )
        rows.append(
            _Row(
                identifier,
                _token(definition),
                Scenario(_token(scenario)),
                ()
                if faults == "\N{EN DASH}"
                else tuple(WriteFault[_token(cell.strip())] for cell in faults.split(",")),
                {"yes": True, "no": False}[retry],
                ActionResolution[_token(resolution)],
                Attribution[_token(attribution)],
                int(sends),
                int(effects),
            )
        )
    return tuple(rows)


ROWS = _parse_table(CONTRACT.read_text(encoding="utf-8"))


def test_table_covers_published_rows() -> None:
    assert [row.identifier for row in ROWS] == [f"S-{number:02}" for number in range(1, 20)]
    assert {row.definition for row in ROWS} == {
        definition.definition_id
        for definition in DEFINITIONS.values()
        if definition.target_profile.profile_id != QUEUE_PROFILE.profile_id
    }


@pytest.mark.parametrize("row", ROWS, ids=[row.identifier for row in ROWS])
def test_driver_matches_published_scenarios(row: _Row) -> None:
    definition = DEFINITIONS[row.definition]
    world, result, requested = run_scenario(definition, row.scenario, row.faults, row.retry)
    assert (result.resolution, result.attribution) == (row.resolution, row.attribution)
    assert_truth(world, definition, result, requested)
    trace = world.truth.snapshot()
    assert sum(entry.kind is TruthKind.WRITE_SENT for entry in trace) == row.sends
    assert sum(entry.kind is TruthKind.EFFECT_APPLIED for entry in trace) == row.effects
    if row.resolution is ActionResolution.IN_DOUBT:
        assert result.state.sealed is None
        assert result.state.reservation is ReservationState.QUARANTINED
        assert result.state.lifecycle is Lifecycle.RUNNING
    else:
        assert result.state.sealed is row.resolution
        assert result.state.reservation is ReservationState.RELEASED
        assert result.state.lifecycle is Lifecycle.CLOSED
    if row.identifier == "S-08":
        assert len({attempt.record.operation_key for attempt in result.state.attempts}) == 3
    if row.identifier in {"S-03", "S-04", "S-05", "S-06"}:
        assert len({attempt.record.operation_key for attempt in result.state.attempts}) == 1
        assert len({attempt.record.target_request_hash for attempt in result.state.attempts}) == 1

    if row.identifier in {"S-03", "S-04", "S-05", "S-12"}:
        (effect,) = (entry for entry in trace if entry.kind is TruthKind.EFFECT_APPLIED)
        assert effect.write_number == (2 if row.identifier in {"S-04", "S-05"} else 1)
        if row.identifier == "S-12":
            assert effect.operation_key is None


def test_apply_receives_complete_evidence_snapshot_in_ingestion_order(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    returned: list[EvidenceRecord] = []
    checked = 0
    resource = ResourceKey(TENANT, "device", DEVICE)

    def track[**P, T: (EvidenceRecord, tuple[EvidenceRecord, ...])](
        method: Callable[P, T],
    ) -> Callable[P, T]:
        def tracked(*args: P.args, **kwargs: P.kwargs) -> T:
            records = method(*args, **kwargs)
            if isinstance(records, EvidenceRecord):
                returned.append(records)
            else:
                returned.extend(records)
            return records

        return tracked

    def check(state: ActionState, command: Command, context: TransitionContext) -> TransitionResult:
        nonlocal checked
        checked += 1
        attempt_ids = {attempt.record.attempt_id for attempt in state.attempts}
        operation_keys = {attempt.record.operation_key for attempt in state.attempts}
        assert context.evidence == tuple(
            record
            for record in returned
            if record.tenant_id == TENANT
            and (
                record.correlation.value == resource
                or record.correlation.value in attempt_ids
                or record.correlation.value in operation_keys
            )
        ), "apply did not receive every matching record in adapter return order"
        assert context.evidence_watermark == len(returned)
        return apply(state, command, context)

    monkeypatch.setattr(DeviceAdapter, "read_state", track(DeviceAdapter.read_state))
    monkeypatch.setattr(DeviceAdapter, "write", track(DeviceAdapter.write))
    monkeypatch.setattr(DeviceAdapter, "operation_status", track(DeviceAdapter.operation_status))
    monkeypatch.setattr(DeviceAdapter, "effect_events", track(DeviceAdapter.effect_events))
    monkeypatch.setattr(driver_module, "apply", check)
    _, result, _ = run_scenario(FULL_UPDATE, Scenario.CHANGE, (WriteFault.LOSE_REQUEST,), False)
    assert checked > 0
    assert result.evidence == tuple(returned)
    assert {record.kind for record in returned} == {
        EvidenceKind.STATE_READ,
        EvidenceKind.TARGET_RESPONSE,
        EvidenceKind.OPERATION_STATUS,
        EvidenceKind.EFFECT_EVENT,
    }
    assert any(record.assertion is EvidenceAssertion.NOT_FOUND for record in returned)
    assert [
        record.state_version for record in returned if record.kind is EvidenceKind.STATE_READ
    ] == [
        1,
        1,
        2,
    ]


def test_context_reuses_snapshot_until_inputs_change() -> None:
    world, driver, requested = configure(FULL_UPDATE, Scenario.CHANGE, ())
    run = driver.start(FULL_UPDATE, scenario_payload(requested))
    reads = run.query_goal()
    assert reads

    def check(
        snapshot: tuple[EvidenceRecord, ...], previous: TransitionContext | None = None
    ) -> TransitionContext:
        context = driver_module._context(run)
        assert context == TransitionContext(
            run.definition,
            run.adapter.profile,
            run.payload,
            snapshot,
            len(run.evidence),
            world.clock.now,
        )
        assert context is not previous
        assert driver_module._context(run) is context
        return context

    empty = check(())
    run.ingest(reads)
    with_evidence = check(reads, empty)
    run.record_evaluation()
    assert driver_module._context(run) is with_evidence

    state_without_attempt = run.state
    assert run.dispatch() is not None
    run.ingest(run.query_operations())
    state_with_attempt = run.state
    snapshot = tuple(run.evidence)
    assert len(snapshot) > len(reads)

    # Check both states against the same evidence and clock time.
    run.state = state_without_attempt
    without_attempt = check(reads)
    run.state = state_with_attempt
    with_attempt = check(snapshot, without_attempt)

    world.clock.advance(1)
    later = check(snapshot, with_attempt)
    run.state = replace(run.state, tenant_id="other-tenant")
    check((), later)


@pytest.mark.parametrize("full", [False, True])
def test_profile_declarations_match_target_features(full: bool) -> None:
    profile = FULL_PROFILE if full else BARE_PROFILE
    features = FULL_FEATURES if full else BARE_FEATURES
    assert validate_profile(profile) == ()
    assert profile.profile_id == ("lab.device_full" if full else "lab.device_bare")
    assert profile.version == 1
    assert profile.resource_kinds == (ResourceKind("device", IdCase.SENSITIVE),)
    assert (profile.max_clock_skew_ms, profile.max_transit_ms) == (100, 1000)
    assert profile.dedup_window_ms == features.dedup_window_ms == (600_000 if full else None)
    assert (
        profile.operation_key_echo
        == profile.status_applied_means_effect
        == features.operation_records
    )
    capabilities = {TargetCapability.STATE_READ}
    kinds = {EvidenceKind.TARGET_RESPONSE, EvidenceKind.STATE_READ}
    if full:
        capabilities |= {
            TargetCapability.OPERATION_KEY_DEDUP,
            TargetCapability.OPERATION_STATUS_QUERY,
            TargetCapability.DEFINITIVE_REJECTION,
            TargetCapability.EFFECT_EVENTS,
        }
        kinds |= {EvidenceKind.OPERATION_STATUS, EvidenceKind.EFFECT_EVENT}
    assert profile.capabilities == capabilities
    (source,) = profile.sources
    assert source.tenant_binding is TenantBinding.CREDENTIAL
    assert source.read_semantics is ReadSemantics.LIVE
    assert source.verification_key_ref is None
    assert not source.pushes
    assert source.authoritative_for == kinds
    assert source.state_versioned == features.versioned_reads == full


@pytest.mark.parametrize(
    ("definition_id", "profile_id", "kind", "retry", "budget", "bumps", "warnings"),
    [
        (
            "device.update_config",
            "lab.device_full",
            ActionKind.STATE,
            RetrySafety.IDEMPOTENT_WITH_KEY,
            3,
            True,
            (),
        ),
        (
            "device.reboot",
            "lab.device_full",
            ActionKind.EFFECT,
            RetrySafety.RECONCILE_FIRST,
            2,
            False,
            (),
        ),
        (
            "device_bare.update_config",
            "lab.device_bare",
            ActionKind.STATE,
            RetrySafety.RECONCILE_FIRST,
            2,
            False,
            (DefinitionWarning.NO_UNKNOWN_OUTCOME_RESOLUTION,),
        ),
        (
            "device_bare.reboot",
            "lab.device_bare",
            ActionKind.EFFECT,
            RetrySafety.NEVER_RETRY,
            1,
            False,
            (
                DefinitionWarning.NO_UNKNOWN_OUTCOME_RESOLUTION,
                DefinitionWarning.GOAL_NOT_VERIFIABLE,
            ),
        ),
    ],
)
def test_definition_registration_against_section_7(
    definition_id: str,
    profile_id: str,
    kind: ActionKind,
    retry: RetrySafety,
    budget: int,
    bumps: bool,
    warnings: tuple[DefinitionWarning, ...],
) -> None:
    definition, profile = DEFINITIONS[definition_id], PROFILES[profile_id]
    assert validate_definition(definition, profile) == ()
    assert definition_warnings(definition, profile) == warnings
    assert definition.target_profile.profile_id == profile_id
    assert definition.target_profile.version == definition.version == 1
    assert definition.action_kind is kind
    assert definition.retry_safety is retry
    assert definition.attempt_budget == budget
    assert definition.write_bumps_state_version is bumps
    assert definition.command_expiry_ms is None
    assert (
        definition.settle_ms,
        definition.max_evidence_age_ms,
        definition.max_dispatch_latency_ms,
    ) == (500, 60_000, 5000)
    template = ResourceTemplate("device", "/device")
    assert definition.resources == (template,)
    if kind is ActionKind.STATE:
        assert definition.goal == StateGoal(
            template, (GoalPair("/config", PayloadSource("/config")),)
        )
        assert definition.applied_response_classes == {"APPLIED"}
    else:
        assert definition.goal == EffectGoal("device.rebooted")
        assert not definition.applied_response_classes
    assert definition.definitive_rejection_codes == ({"CONFIG_UNSUPPORTED"} if bumps else set())


@pytest.mark.parametrize("mode", ["bare", "new key", "expired key"])
def test_truth_oracle_catches_duplicate_effects_from_naive_resends(mode: str) -> None:
    definition = BARE_UPDATE if mode == "bare" else FULL_UPDATE
    world, result, requested = run_scenario(
        definition, Scenario.CHANGE, (WriteFault.LOSE_RESPONSE,), False
    )
    (attempt,) = result.state.attempts
    request: dict[str, object] = {
        "operation": "update_config",
        "device": DEVICE,
        "config": {"mode": "eco", "interval_s": 30},
    }
    if mode == "new key":
        request["operation_key"] = "naive-new-key"
    if mode == "expired key":
        world.clock.advance(600_000)
        request["operation_key"] = attempt.record.operation_key
    resend = world.transport.send_write(CREDENTIAL, json.dumps(request).encode())
    assert isinstance(resend, Delivered)
    assert json.loads(resend.body) == {"status": "applied"}
    assert world.target.real_state(DEVICE).version == 3
    with pytest.raises(AssertionError, match=r"^O-1: duplicate effects"):
        assert_truth(world, definition, result, requested)


@pytest.mark.parametrize("bare", [False, True])
def test_losses_are_indistinguishable_before_the_first_query(bare: bool) -> None:
    definition = BARE_REBOOT if bare else FULL_REBOOT
    losses = (WriteFault.LOSE_REQUEST, WriteFault.LOSE_RESPONSE)
    results = [run_scenario(definition, Scenario.REBOOT, (loss,), False) for loss in losses]
    first, second = (result for _, result, _ in results)
    assert first.evidence[0] == second.evidence[0]
    assert first.events[:5] == second.events[:5]
    for (world, _, _), loss in zip(results, losses, strict=True):
        trace = world.truth.snapshot()
        assert trace[0].kind is TruthKind.WRITE_SENT
        before_queries = tuple(entry.kind for entry in trace if entry.at <= 2000)
        assert before_queries == (
            (TruthKind.WRITE_SENT, TruthKind.REQUEST_LOST)
            if loss is WriteFault.LOSE_REQUEST
            else (TruthKind.WRITE_SENT, TruthKind.WRITE_ACCEPTED, TruthKind.RESPONSE_LOST)
        )
    raw_results = []
    for loss in losses:
        world = SimulatedWorld(
            FULL_FEATURES, {CREDENTIAL: TENANT}, (DeviceState(TENANT, DEVICE),), (loss,)
        )
        body = json.dumps(
            {"operation": "reboot", "device": DEVICE, "operation_key": "key"}
        ).encode()
        raw_results.append(world.transport.send_write(CREDENTIAL, body))
    assert raw_results == [TimedOut(0, 2000), TimedOut(0, 2000)]


def test_send_start_cutoff_aborts_the_intent_before_any_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    world, driver, _ = configure(FULL_REBOOT, Scenario.REBOOT, ())
    once = True

    def delayed(
        state: ActionState, command: Command, context: TransitionContext
    ) -> TransitionResult:
        nonlocal once
        if once and isinstance(command, RecordSendStarted):
            once = False
            world.clock.advance(4001)
            context = TransitionContext(
                context.definition,
                context.profile,
                context.payload,
                context.evidence,
                context.evidence_watermark,
                world.clock.now,
            )
            result = apply(state, command, context)
            assert result.code is RefusalCode.SEND_CUTOFF_PASSED
            return result
        return apply(state, command, context)

    monkeypatch.setattr(driver_module, "apply", delayed)
    result = driver.run(FULL_REBOOT, to_canonical({"device": DEVICE}))
    assert [attempt.send for attempt in result.state.attempts] == [
        SendState.ABORTED,
        SendState.SENDING,
    ]
    assert result.resolution is ActionResolution.VERIFIED
    assert_truth(world, FULL_REBOOT, result, None)


@pytest.mark.parametrize("refused_starts", [1, 2])
def test_send_start_refreshes_evaluation_and_retries_once(
    monkeypatch: pytest.MonkeyPatch, refused_starts: int
) -> None:
    world, driver, _ = configure(FULL_REBOOT, Scenario.REBOOT, ())
    commands: list[type[Command]] = []
    starts = 0

    def stale(state: ActionState, command: Command, context: TransitionContext) -> TransitionResult:
        nonlocal starts
        commands.append(type(command))
        if isinstance(command, RecordSendStarted):
            starts += 1
            if starts <= refused_starts:
                return TransitionResult(state, None, RefusalCode.EVALUATION_NOT_CURRENT)
        return apply(state, command, context)

    monkeypatch.setattr(driver_module, "apply", stale)
    payload = to_canonical({"device": DEVICE})
    if refused_starts == 1:
        assert driver.run(FULL_REBOOT, payload).resolution is ActionResolution.VERIFIED
        assert sum(entry.kind is TruthKind.WRITE_SENT for entry in world.truth.snapshot()) == 1
    else:
        with pytest.raises(
            RuntimeError, match=r"RecordSendStarted.* returned EVALUATION_NOT_CURRENT"
        ):
            driver.run(FULL_REBOOT, payload)
        assert not world.truth.snapshot()
    first = commands.index(RecordSendStarted)
    assert commands[first : first + 3] == [RecordSendStarted, RecordEvaluation, RecordSendStarted]


@pytest.mark.parametrize(
    ("refused_command", "refusal"),
    [
        (Seal, RefusalCode.CLAIM_TOKEN_MISMATCH),
        (RecordSendStarted, RefusalCode.CLAIM_TOKEN_MISMATCH),
        (RecordSendStarted, RefusalCode.WRITE_NOT_PERMITTED),
    ],
)
def test_unexpected_refusal_raises_without_sending(
    monkeypatch: pytest.MonkeyPatch, refused_command: type[Command], refusal: RefusalCode
) -> None:
    world, driver, _ = configure(FULL_REBOOT, Scenario.REBOOT, ())
    payload = to_canonical({"device": DEVICE})
    run = driver.start(FULL_REBOOT, payload)
    monkeypatch.setattr(driver_module.ActionDriver, "start", lambda *_: run)

    def refused(
        state: ActionState, command: Command, context: TransitionContext
    ) -> TransitionResult:
        if isinstance(command, refused_command):
            return TransitionResult(state, None, refusal)
        return apply(state, command, context)

    monkeypatch.setattr(driver_module, "apply", refused)
    with pytest.raises(
        RuntimeError, match=rf"{refused_command.__name__}.* returned {refusal.value}"
    ):
        driver.run(FULL_REBOOT, payload)
    if refused_command is Seal:
        assert run.state.sealed is None
    else:
        assert not world.truth.snapshot()


def test_st17_abort_probe_raises_for_write_not_permitted(monkeypatch: pytest.MonkeyPatch) -> None:
    world, driver, _ = configure(FULL_REBOOT, Scenario.REBOOT, ())
    contexts: list[TransitionContext] = []

    def refused(
        state: ActionState, command: Command, context: TransitionContext
    ) -> TransitionResult:
        if isinstance(command, RecordSendStarted):
            contexts.append(context)
            return TransitionResult(state, None, RefusalCode.WRITE_NOT_PERMITTED)
        return apply(state, command, context)

    monkeypatch.setattr(run_loop, "apply", refused)
    monkeypatch.setattr(driver_module, "apply", refused)
    with pytest.raises(RuntimeError, match=r"RecordSendStarted probe returned WRITE_NOT_PERMITTED"):
        driver.run(FULL_REBOOT, to_canonical({"device": DEVICE}))
    assert len(contexts) == 2
    assert contexts[0] is contexts[1]
    assert not world.truth.snapshot()


def test_st17_dispatch_raises_for_write_not_permitted(monkeypatch: pytest.MonkeyPatch) -> None:
    world, driver, _ = configure(FULL_REBOOT, Scenario.REBOOT, ())
    run = driver.start(FULL_REBOOT, to_canonical({"device": DEVICE}))

    def refused(
        state: ActionState, command: Command, context: TransitionContext
    ) -> TransitionResult:
        if isinstance(command, RecordSendStarted):
            return TransitionResult(state, None, RefusalCode.WRITE_NOT_PERMITTED)
        return apply(state, command, context)

    monkeypatch.setattr(driver_module, "apply", refused)
    with pytest.raises(RuntimeError, match=r"RecordSendStarted.* returned WRITE_NOT_PERMITTED"):
        run.dispatch()
    assert run.state.attempts[-1].send is SendState.INTENT
    assert not world.truth.snapshot()


def test_mixed_timeout_and_rejection_stops_resending_after_the_rejection() -> None:
    world, result, requested = run_scenario(
        FULL_UPDATE, Scenario.UNSUPPORTED, (WriteFault.LOSE_REQUEST, WriteFault.NONE), False
    )
    first, second = result.state.attempts
    assert first.send is second.send is SendState.SENDING
    assert first.record.operation_key == second.record.operation_key
    assert all(event.event_type is not EventType.SEND_ABORTED for event in result.events)
    context = TransitionContext(
        FULL_UPDATE,
        FULL_PROFILE,
        scenario_payload(requested),
        result.evidence,
        len(result.evidence),
        world.clock.now,
    )
    assert not write_permitted(axes_of(result.state, context))
    assert result.resolution is ActionResolution.IN_DOUBT
    assert result.state.reservation is ReservationState.QUARANTINED
    assert_truth(world, FULL_UPDATE, result, requested)
