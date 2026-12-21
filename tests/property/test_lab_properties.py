"""Check the truth oracle and trace determinism across the week-four input space."""

from itertools import product

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from actraforge.domain import ActionKind, ActionResolution
from lab.scenarios.definitions import DEFINITIONS, QUEUE_PROFILE
from lab.simulator.transport import WriteFault
from lab_support import DEVICE, Scenario, assert_truth, run_scenario

SCENARIOS = [
    (definition.definition_id, scenario, retry)
    for definition in DEFINITIONS.values()
    if definition.target_profile.profile_id != QUEUE_PROFILE.profile_id
    for scenario in Scenario
    if (scenario is Scenario.REBOOT) == (definition.action_kind is ActionKind.EFFECT)
    for retry in (False, True)
]


WEEK_FOUR_FAULTS = (WriteFault.NONE, WriteFault.LOSE_REQUEST, WriteFault.LOSE_RESPONSE)
FAULT_PLANS = tuple(
    plan for length in range(5) for plan in product(WEEK_FOUR_FAULTS, repeat=length)
)


@pytest.mark.parametrize(("definition_id", "scenario", "retry"), SCENARIOS)
@settings(max_examples=len(FAULT_PLANS))
@given(faults=st.sampled_from(FAULT_PLANS))
@example(faults=(WriteFault.LOSE_REQUEST,))
def test_truth_oracle_and_trace_determinism(
    definition_id: str, scenario: Scenario, retry: bool, faults: tuple[WriteFault, ...]
) -> None:
    definition = DEFINITIONS[definition_id]
    first_world, first, requested = run_scenario(definition, scenario, faults, retry)
    second_world, second, _ = run_scenario(definition, scenario, faults, retry)
    for world, result in ((first_world, first), (second_world, second)):
        assert_truth(world, definition, result, requested)
    assert first == second
    assert first_world.truth.snapshot() == second_world.truth.snapshot()
    assert first_world.target.real_state(DEVICE) == second_world.target.real_state(DEVICE)


@pytest.mark.parametrize(
    ("scenario", "faults", "expected"),
    [
        (Scenario.CHANGE, (), ActionResolution.VERIFIED),
        (Scenario.CHANGE, (WriteFault.LOSE_REQUEST,) * 3, ActionResolution.IN_DOUBT),
        (Scenario.UNSUPPORTED, (), ActionResolution.NOT_APPLIED),
        (Scenario.ALREADY, (), ActionResolution.ALREADY_SATISFIED),
    ],
)
def test_property_space_reaches_all_required_resolutions(
    scenario: Scenario, faults: tuple[WriteFault, ...], expected: ActionResolution
) -> None:
    definition = DEFINITIONS["device.update_config"]
    world, result, requested = run_scenario(definition, scenario, faults, False)
    assert result.resolution is expected
    assert_truth(world, definition, result, requested)
