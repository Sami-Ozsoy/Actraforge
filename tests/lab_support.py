"""Independent scenario setup and truth assertions for lab tests."""

from enum import StrEnum
from itertools import count

from actraforge.domain import (
    ActionDefinition,
    ActionKind,
    ActionResolution,
    AttemptOutcome,
    Attribution,
    SendState,
    to_canonical,
)
from lab.adapters.device import DeviceAdapter
from lab.scenarios.definitions import BARE_PROFILE, PROFILES
from lab.scenarios.driver import ActionDriver, DriverResult
from lab.simulator.target import BARE_FEATURES, FULL_FEATURES, DeviceConfig, DeviceState
from lab.simulator.transport import WriteFault
from lab.simulator.truth import TruthKind
from lab.simulator.world import SimulatedWorld

TENANT = "tenant-1"
CREDENTIAL = "credential-1"
DEVICE = "dev-1"


class Scenario(StrEnum):
    """Select initial and requested state independently of target behavior."""

    CHANGE = "change"
    ALREADY = "already"
    UNSUPPORTED = "unsupported"
    REBOOT = "reboot"


def configure(
    definition: ActionDefinition, scenario: Scenario, faults: tuple[WriteFault, ...]
) -> tuple[SimulatedWorld, ActionDriver, DeviceConfig | None]:
    """Build a fresh lab and return the independently specified goal configuration."""
    profile = PROFILES[definition.target_profile.profile_id]
    initial = (
        DeviceConfig("eco", 30) if scenario is Scenario.ALREADY else DeviceConfig("normal", 60)
    )
    world = SimulatedWorld(
        BARE_FEATURES if profile is BARE_PROFILE else FULL_FEATURES,
        {CREDENTIAL: TENANT},
        (DeviceState(TENANT, DEVICE, initial),),
        faults,
    )
    adapter = DeviceAdapter(TENANT, CREDENTIAL, profile, world.transport, world.clock)
    requested = (
        None
        if scenario is Scenario.REBOOT
        else DeviceConfig("eco", 3601 if scenario is Scenario.UNSUPPORTED else 30)
    )
    return world, ActionDriver(adapter, count(1)), requested


def run_scenario(
    definition: ActionDefinition, scenario: Scenario, faults: tuple[WriteFault, ...], retry: bool
) -> tuple[SimulatedWorld, DriverResult, DeviceConfig | None]:
    """Run a fresh world with the scenario's independently constructed payload."""
    world, driver, requested = configure(definition, scenario, faults)
    payload: dict[str, object] = {"device": DEVICE}
    if requested is not None:
        payload["config"] = {"mode": requested.mode, "interval_s": requested.interval_s}
    return (
        world,
        driver.run(definition, to_canonical(payload), retry_before_reconcile=retry),
        requested,
    )


def assert_truth(
    world: SimulatedWorld,
    definition: ActionDefinition,
    result: DriverResult,
    requested: DeviceConfig | None,
) -> None:
    """Check §10 using actual target outcomes and the caller's final report."""
    world.drain()
    trace = world.truth.snapshot()
    sends = [entry for entry in trace if entry.kind is TruthKind.WRITE_SENT]
    effects = [entry for entry in trace if entry.kind is TruthKind.EFFECT_APPLIED]
    assert len(effects) <= 1, "duplicate effects"
    sending = [attempt for attempt in result.state.attempts if attempt.send is SendState.SENDING]
    assert len(sends) == len(sending), "wire sends disagree with SENDING attempts"
    assert len(sends) <= definition.attempt_budget, "wire sends exceed the attempt budget"
    by_write_number = {
        sent.write_number: attempt for sent, attempt in zip(sends, sending, strict=True)
    }
    state_action = definition.action_kind is ActionKind.STATE
    effect_type = "device.config_updated" if state_action else "device.rebooted"
    for effect in effects:
        assert (effect.tenant_id, effect.device_id) == (TENANT, DEVICE), "effect on wrong device"
        assert effect.detail == effect_type, "wrong effect type"

    own_effects = {
        effect.write_number: effect.operation_key
        for effect in effects
        if effect.write_number in by_write_number
        and (
            effect.operation_key is None
            or effect.operation_key == by_write_number[effect.write_number].record.operation_key
        )
    }
    for write_number, attempt in by_write_number.items():
        outcome = attempt.assessment.outcome
        if outcome is AttemptOutcome.CONFIRMED_APPLIED:
            # EVIDENCE_MODEL C-3 confirms every sent attempt of a deduplicated operation.
            assert (
                write_number in own_effects or attempt.record.operation_key in own_effects.values()
            ), "CONFIRMED_APPLIED without an effect for the attempt's operation"
        if outcome is AttemptOutcome.CONFIRMED_NOT_APPLIED:
            assert all(effect.write_number != write_number for effect in effects), (
                "CONFIRMED_NOT_APPLIED for a write that caused an effect"
            )

    if result.resolution is ActionResolution.VERIFIED and state_action:
        assert world.target.real_state(DEVICE).config == requested, "verified configuration differs"
    if result.resolution is ActionResolution.ALREADY_SATISFIED:
        assert not sends, "ALREADY_SATISFIED after sending a write"
    if result.resolution is ActionResolution.NOT_APPLIED:
        assert not effects, "NOT_APPLIED despite an actual effect"
    if (
        result.attribution is Attribution.ATTRIBUTED
        or (result.resolution is ActionResolution.VERIFIED and not state_action)
        or result.resolution
        in (ActionResolution.APPLIED_GOAL_NOT_MET, ActionResolution.APPLIED_UNVERIFIED)
    ):
        assert own_effects, "no matching effect came from a write of this action"
