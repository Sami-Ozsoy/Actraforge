"""Prove that the lab oracle rejects false claims and unsafe sends."""

import json
from collections.abc import Callable
from dataclasses import replace

import pytest

from actraforge.domain import (
    ActionDefinition,
    ActionResolution,
    AssessmentBasis,
    AttemptAssessment,
    AttemptOutcome,
    AttemptRecord,
    Attribution,
    CanonicalValue,
    DeliveryStatus,
    EvidenceAssertion,
    EvidenceRecord,
    ResourceKey,
    TrustLevel,
)
from lab.adapters.device import DeviceAdapter
from lab.scenarios.definitions import BARE_REBOOT, FULL_REBOOT, FULL_UPDATE
from lab.simulator.transport import WriteFault
from lab.simulator.truth import TruthEntry, TruthKind
from lab.simulator.wire import TimedOut
from lab_support import CREDENTIAL, DEVICE, Scenario, assert_truth, run_scenario


def test_oracle_drains_a_naive_second_reboot_before_counting_effects() -> None:
    world, result, requested = run_scenario(
        BARE_REBOOT, Scenario.REBOOT, (WriteFault.LOSE_RESPONSE, WriteFault.LOSE_RESPONSE), False
    )
    reboot = json.dumps({"operation": "reboot", "device": DEVICE}).encode()
    assert isinstance(world.transport.send_write(CREDENTIAL, reboot), TimedOut)
    assert world.target.real_state(DEVICE).boot_count == 1
    with pytest.raises(AssertionError, match="duplicate effects"):
        assert_truth(world, BARE_REBOOT, result, requested)
    assert world.target.real_state(DEVICE).boot_count == 2


@pytest.mark.parametrize(
    ("resolution", "failure"),
    [
        (ActionResolution.VERIFIED, "verified configuration differs"),
        (ActionResolution.APPLIED_GOAL_NOT_MET, "no matching effect"),
        (ActionResolution.APPLIED_UNVERIFIED, "no matching effect"),
    ],
)
def test_oracle_rejects_false_state_resolutions(resolution: ActionResolution, failure: str) -> None:
    world, result, requested = run_scenario(
        FULL_UPDATE, Scenario.CHANGE, (WriteFault.LOSE_REQUEST,) * 3, False
    )
    with pytest.raises(AssertionError, match=failure):
        assert_truth(world, FULL_UPDATE, replace(result, resolution=resolution), requested)


@pytest.mark.parametrize(
    ("resolution", "failure"),
    [
        (ActionResolution.ALREADY_SATISFIED, "ALREADY_SATISFIED after sending"),
        (ActionResolution.NOT_APPLIED, "NOT_APPLIED despite an actual effect"),
    ],
)
def test_oracle_rejects_resolutions_that_deny_a_real_write(
    resolution: ActionResolution, failure: str
) -> None:
    world, result, requested = run_scenario(FULL_UPDATE, Scenario.CHANGE, (), False)
    with pytest.raises(AssertionError, match=failure):
        assert_truth(world, FULL_UPDATE, replace(result, resolution=resolution), requested)


@pytest.mark.parametrize(
    ("resolution", "attribution"),
    [
        (ActionResolution.VERIFIED, Attribution.NOT_APPLICABLE),
        (ActionResolution.IN_DOUBT, Attribution.ATTRIBUTED),
    ],
)
def test_oracle_requires_an_effect_for_verified_reboot_or_attribution(
    resolution: ActionResolution, attribution: Attribution
) -> None:
    world, result, requested = run_scenario(
        BARE_REBOOT, Scenario.REBOOT, (WriteFault.LOSE_REQUEST,), False
    )
    with pytest.raises(AssertionError, match="no matching effect"):
        assert_truth(
            world,
            BARE_REBOOT,
            replace(result, resolution=resolution, attribution=attribution),
            requested,
        )


@pytest.mark.parametrize(
    ("alter_effect", "failure"),
    [
        pytest.param(
            lambda e: replace(e, tenant_id="other"), "effect on wrong device", id="tenant"
        ),
        pytest.param(
            lambda e: replace(e, device_id="other"), "effect on wrong device", id="device"
        ),
        pytest.param(
            lambda e: replace(e, detail="device.config_updated"), "wrong effect type", id="type"
        ),
        pytest.param(
            lambda e: replace(e, write_number=2), "CONFIRMED_APPLIED without an effect", id="cause"
        ),
        pytest.param(
            lambda e: replace(e, operation_key="wrong"),
            "CONFIRMED_APPLIED without an effect",
            id="key",
        ),
    ],
)
def test_oracle_checks_the_identity_and_cause_of_the_effect(
    monkeypatch: pytest.MonkeyPatch, alter_effect: Callable[[TruthEntry], TruthEntry], failure: str
) -> None:
    world, result, requested = run_scenario(FULL_REBOOT, Scenario.REBOOT, (), False)
    trace = tuple(
        alter_effect(entry) if entry.kind is TruthKind.EFFECT_APPLIED else entry
        for entry in world.truth.snapshot()
    )
    monkeypatch.setattr(world.truth, "snapshot", lambda: trace)
    with pytest.raises(AssertionError, match=failure):
        assert_truth(world, FULL_REBOOT, result, requested)


def test_oracle_detects_a_send_without_a_corresponding_attempt() -> None:
    world, result, requested = run_scenario(BARE_REBOOT, Scenario.REBOOT, (), False)
    doctored = replace(result, state=replace(result.state, attempts=()))
    with pytest.raises(AssertionError, match="wire sends disagree with SENDING attempts"):
        assert_truth(world, BARE_REBOOT, doctored, requested)


def test_oracle_detects_sends_over_budget_even_when_attempts_match() -> None:
    world, result, requested = run_scenario(
        FULL_UPDATE, Scenario.CHANGE, (WriteFault.LOSE_REQUEST,), False
    )
    budget_one = replace(FULL_UPDATE, attempt_budget=1)
    with pytest.raises(AssertionError, match="wire sends exceed the attempt budget"):
        assert_truth(world, budget_one, result, requested)


def test_oracle_rejects_confirmed_not_applied_for_the_actual_cause() -> None:
    world, result, requested = run_scenario(FULL_UPDATE, Scenario.CHANGE, (), False)
    (attempt,) = result.state.attempts
    false_rejection = replace(
        attempt,
        assessment=AttemptAssessment(
            DeliveryStatus.REJECTED,
            AttemptOutcome.CONFIRMED_NOT_APPLIED,
            AssessmentBasis.TRUSTED_EVIDENCE,
        ),
        not_applied_delivery=DeliveryStatus.REJECTED,
        applied_recorded=False,
    )
    doctored = replace(result, state=replace(result.state, attempts=(false_rejection,)))
    with pytest.raises(AssertionError, match="CONFIRMED_NOT_APPLIED for a write that caused"):
        assert_truth(world, FULL_UPDATE, doctored, requested)


def test_oracle_cannot_confirm_an_attempt_using_another_operations_effect() -> None:
    world, result, requested = run_scenario(
        FULL_UPDATE, Scenario.CHANGE, (WriteFault.LOSE_REQUEST,), False
    )
    first, second = result.state.attempts
    claimed = replace(first, record=replace(first.record, operation_key="another-operation"))
    doctored = replace(result, state=replace(result.state, attempts=(claimed, second)))
    with pytest.raises(AssertionError, match="CONFIRMED_APPLIED without an effect"):
        assert_truth(world, FULL_UPDATE, doctored, requested)


def test_oracle_rejects_timeout_falsely_reported_as_trusted_applied(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    original_write = DeviceAdapter.write

    def false_success(
        self: DeviceAdapter,
        definition: ActionDefinition,
        resource: ResourceKey,
        payload: CanonicalValue,
        attempt: AttemptRecord,
    ) -> EvidenceRecord:
        record = original_write(self, definition, resource, payload, attempt)
        assert record.assertion is EvidenceAssertion.NO_USABLE_RESPONSE
        return replace(
            record,
            assertion=EvidenceAssertion.APPLIED,
            trust=TrustLevel.TRUSTED,
            source=replace(record.source, authenticated=True),
            advisory_reasons=frozenset(),
        )

    monkeypatch.setattr(DeviceAdapter, "write", false_success)
    world, result, requested = run_scenario(
        FULL_UPDATE, Scenario.CHANGE, (WriteFault.LOSE_REQUEST,), False
    )
    assert [entry.kind for entry in world.truth.snapshot()] == [
        TruthKind.WRITE_SENT,
        TruthKind.REQUEST_LOST,
    ]
    with pytest.raises(AssertionError, match="CONFIRMED_APPLIED without an effect"):
        assert_truth(world, FULL_UPDATE, result, requested)
