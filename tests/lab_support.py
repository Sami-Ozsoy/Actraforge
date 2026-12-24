"""Independent scenario setup and truth assertions for lab tests."""

from __future__ import annotations

import json
from collections.abc import Iterable
from dataclasses import dataclass, replace
from enum import StrEnum
from itertools import count

from actraforge.domain import (
    ActionDefinition,
    ActionKind,
    ActionResolution,
    AssessmentBasis,
    AttemptOutcome,
    Attribution,
    CanonicalValue,
    SendState,
    to_canonical,
)
from lab.adapters.device import DeviceAdapter
from lab.scenarios.definitions import BARE_PROFILE, FULL_PROFILE, PROFILES, QUEUE_PROFILE
from lab.scenarios.driver import ActionDriver, DriverResult
from lab.simulator.target import (
    BARE_FEATURES,
    FULL_FEATURES,
    QUEUE_FEATURES,
    DeviceConfig,
    DeviceFeatures,
    DeviceState,
    TargetDefect,
)
from lab.simulator.transport import WriteFault
from lab.simulator.truth import TruthEntry, TruthKind
from lab.simulator.world import SimulatedWorld

TENANT = "tenant-1"
CREDENTIAL = "credential-1"
DEVICE = "dev-1"


@dataclass(frozen=True, slots=True)
class TruthView:
    """Capture the simulator facts the oracle needs without holding the world."""

    truth: tuple[TruthEntry, ...]
    devices: tuple[DeviceState, ...]
    features: DeviceFeatures
    defects: tuple[TargetDefect, ...]
    false_success_used: bool
    clock_offset_ms: int
    trace: str

    @classmethod
    def from_world(cls, world: SimulatedWorld, device_ids: Iterable[str] = (DEVICE,)) -> TruthView:
        """Snapshot a live world at its current time after any due events."""
        return cls(
            truth=world.truth.snapshot(),
            devices=tuple(world.target.real_state(device_id) for device_id in device_ids),
            features=world.features,
            defects=tuple(sorted(world.defects)),
            false_success_used=world.false_success_used,
            clock_offset_ms=world.clock_offset_ms,
            trace=world.trace().decode("utf-8"),
        )

    @classmethod
    def from_json(cls, body: bytes | str) -> TruthView:
        """Decode the control port's snapshot into the simulator's independent types."""
        data = json.loads(body)
        for entry in data["truth"]:
            entry["kind"] = TruthKind(entry["kind"])
        for device in data["devices"]:
            device["config"] = DeviceConfig(**device["config"])
        return cls(
            truth=tuple(TruthEntry(**entry) for entry in data["truth"]),
            devices=tuple(DeviceState(**device) for device in data["devices"]),
            features=DeviceFeatures(**data["features"]),
            defects=tuple(TargetDefect(defect) for defect in data["defects"]),
            false_success_used=data["false_success_used"],
            clock_offset_ms=data["clock_offset_ms"],
            trace=data["trace"],
        )


class Scenario(StrEnum):
    """Select initial and requested state independently of target behavior."""

    CHANGE = "change"
    ALREADY = "already"
    UNSUPPORTED = "unsupported"
    REBOOT = "reboot"


def configure(
    definition: ActionDefinition,
    scenario: Scenario,
    faults: tuple[WriteFault, ...],
    *,
    late_arrival_ms: int = 3000,
    clock_offset_ms: int = 0,
    offline: tuple[int, int] | None = None,
    defects: frozenset[TargetDefect] = frozenset(),
    max_polls: int = 5,
    request_ms: int = 20,
    response_ms: int = 20,
    snapshot_lag_ms: int | None = None,
) -> tuple[SimulatedWorld, ActionDriver, DeviceConfig | None]:
    """Build a fresh lab and return the independently specified goal configuration."""
    profile = PROFILES[definition.target_profile.profile_id]
    initial = (
        DeviceConfig("eco", 30) if scenario is Scenario.ALREADY else DeviceConfig("normal", 60)
    )
    features = {
        BARE_PROFILE.profile_id: BARE_FEATURES,
        FULL_PROFILE.profile_id: FULL_FEATURES,
        QUEUE_PROFILE.profile_id: QUEUE_FEATURES,
    }[profile.profile_id]
    if snapshot_lag_ms is not None:
        features = replace(features, snapshot_lag_ms=snapshot_lag_ms)
    start = 10000 if features.offline_queue else 0
    world = SimulatedWorld(
        features,
        {CREDENTIAL: TENANT},
        (DeviceState(TENANT, DEVICE, initial),),
        faults,
        request_ms=request_ms,
        response_ms=response_ms,
        start_ms=start,
        late_arrival_ms=late_arrival_ms,
        clock_offset_ms=clock_offset_ms,
        defects=defects,
    )
    if features.offline_queue and offline is not None:
        delay, length = offline
        world.schedule_offline(DEVICE, start + delay, start + delay + length)
    adapter = DeviceAdapter(TENANT, CREDENTIAL, profile, world.transport, world.clock)
    requested = (
        None
        if scenario is Scenario.REBOOT
        else DeviceConfig("eco", 3601 if scenario is Scenario.UNSUPPORTED else 30)
    )
    return world, ActionDriver(adapter, count(1), max_polls=max_polls), requested


def scenario_payload(requested: DeviceConfig | None) -> CanonicalValue:
    """Build the scenario payload independently of the adapter."""
    payload: dict[str, object] = {"device": DEVICE}
    if requested is not None:
        payload["config"] = {"mode": requested.mode, "interval_s": requested.interval_s}
    return to_canonical(payload)


def run_scenario(
    definition: ActionDefinition,
    scenario: Scenario,
    faults: tuple[WriteFault, ...],
    retry: bool,
    *,
    late_arrival_ms: int = 3000,
    clock_offset_ms: int = 0,
    offline: tuple[int, int] | None = None,
    defects: frozenset[TargetDefect] = frozenset(),
    max_polls: int = 5,
    request_ms: int = 20,
    response_ms: int = 20,
    snapshot_lag_ms: int | None = None,
) -> tuple[SimulatedWorld, DriverResult, DeviceConfig | None]:
    """Run a fresh world with the scenario's independently constructed payload."""
    world, driver, requested = configure(
        definition,
        scenario,
        faults,
        late_arrival_ms=late_arrival_ms,
        clock_offset_ms=clock_offset_ms,
        offline=offline,
        defects=defects,
        max_polls=max_polls,
        request_ms=request_ms,
        response_ms=response_ms,
        snapshot_lag_ms=snapshot_lag_ms,
    )
    return (
        world,
        driver.run(definition, scenario_payload(requested), retry_before_reconcile=retry),
        requested,
    )


def assert_truth(
    world: SimulatedWorld,
    definition: ActionDefinition,
    result: DriverResult,
    requested: DeviceConfig | None,
    *,
    partial: bool = False,
) -> None:
    """Check a live lab run through the same oracle as a control port snapshot."""
    if not partial:
        world.drain()
    assert_truth_view(TruthView.from_world(world), definition, result, requested, partial=partial)


def assert_truth_view(
    view: TruthView,
    definition: ActionDefinition,
    result: DriverResult,
    requested: DeviceConfig | None,
    *,
    partial: bool = False,
    tenant_id: str = TENANT,
    device_id: str = DEVICE,
    skip_wire_alignment: bool = False,
) -> None:
    """Check §9 against the final truth or its prefix during a run."""
    sends = [entry for entry in view.truth if entry.kind is TruthKind.WRITE_SENT]
    effects = [entry for entry in view.truth if entry.kind is TruthKind.EFFECT_APPLIED]
    assert len({effect.write_number for effect in effects}) <= 1, (
        "O-1: duplicate effects from different writes"
    )
    state_action = definition.action_kind is ActionKind.STATE
    if not partial:
        _assert_effects(view, effects, state_action, tenant_id, device_id)
    sending = [attempt for attempt in result.state.attempts if attempt.send is SendState.SENDING]
    if skip_wire_alignment:
        # The runtime can cross the send cutoff after SENDING commits, before connecting.
        assert not sends
        assert all(attempt.assessment.outcome is AttemptOutcome.UNKNOWN for attempt in sending)
    else:
        assert len(sends) == len(sending), "O-3: wire sends disagree with SENDING attempts"
        assert len(sends) <= definition.attempt_budget, "O-3: wire sends exceed the attempt budget"
    by_write_number = {
        sent.write_number: attempt
        for sent, attempt in zip(sends, sending, strict=not skip_wire_alignment)
    }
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
        if attempt.assessment.outcome is AttemptOutcome.CONFIRMED_APPLIED:
            # EVIDENCE_MODEL C-3 confirms every sent attempt of a deduplicated operation.
            assert (
                write_number in own_effects or attempt.record.operation_key in own_effects.values()
            ), "O-4: CONFIRMED_APPLIED without an effect for the attempt's operation"
    for write_number, attempt in by_write_number.items():
        if attempt.assessment.outcome is AttemptOutcome.CONFIRMED_NOT_APPLIED:
            assert all(effect.write_number != write_number for effect in effects), (
                "O-5: CONFIRMED_NOT_APPLIED for a write that caused an effect"
            )

    if not partial:
        _assert_goal(
            view,
            result,
            requested,
            state_action,
            bool(sends),
            bool(effects),
            bool(own_effects),
            device_id,
        )
    declared_skew = PROFILES[definition.target_profile.profile_id].max_clock_skew_ms
    if (
        not view.defects
        and not view.false_success_used
        and abs(view.clock_offset_ms) <= declared_skew
    ):
        assert result.resolution is not ActionResolution.DISPUTED, "O-10: disputed resolution"
        assert all(
            attempt.assessment.basis is not AssessmentBasis.CONFLICTING_EVIDENCE
            for attempt in result.state.attempts
        ), "O-10: conflicting evidence for an attempt"


def _assert_goal(
    view: TruthView,
    result: DriverResult,
    requested: DeviceConfig | None,
    state_action: bool,
    sent: bool,
    applied: bool,
    own_effect: bool,
    device_id: str,
) -> None:
    actual = next((device.config for device in view.devices if device.device_id == device_id), None)
    if result.resolution is ActionResolution.VERIFIED and state_action:
        assert actual is not None, "O-6: requested device absent from truth"
        assert actual == requested, "O-6: verified configuration differs"
    if (
        result.attribution is Attribution.ATTRIBUTED
        or (result.resolution is ActionResolution.VERIFIED and not state_action)
        or result.resolution
        in (ActionResolution.APPLIED_GOAL_NOT_MET, ActionResolution.APPLIED_UNVERIFIED)
    ):
        assert own_effect, "O-7: no matching effect came from a write of this action"
    if result.resolution is ActionResolution.ALREADY_SATISFIED:
        assert not sent, "O-8: ALREADY_SATISFIED after sending a write"
    if result.resolution is ActionResolution.NOT_APPLIED:
        assert not applied, "O-8: NOT_APPLIED despite an actual effect"
    if result.resolution is ActionResolution.APPLIED_GOAL_NOT_MET and state_action:
        assert actual is not None, "O-9: requested device absent from truth"
        assert actual != requested, (
            "O-9: APPLIED_GOAL_NOT_MET but the device has the requested configuration"
        )


def _assert_effects(
    view: TruthView,
    effects: list[TruthEntry],
    state_action: bool,
    tenant_id: str,
    device_id: str,
) -> None:
    if len(effects) > 1:
        assert any(
            entry.kind is TruthKind.REQUEST_DUPLICATED
            and entry.write_number == effects[0].write_number
            for entry in view.truth
        ), "O-2: multiple effects without a duplicated request"
        assert (
            view.features.dedup_window_ms is None or TargetDefect.DEDUP_IGNORED in view.defects
        ), "O-2: multiple effects despite working deduplication"
    effect_type = "device.config_updated" if state_action else "device.rebooted"
    for effect in effects:
        assert (effect.tenant_id, effect.device_id) == (tenant_id, device_id), (
            "O-2: effect on wrong device"
        )
        assert effect.detail == effect_type, "O-2: wrong effect type"
