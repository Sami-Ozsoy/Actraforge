"""Check safety and byte determinism across seeded and generated plans."""

import pytest
from hypothesis import example, given, settings
from hypothesis import strategies as st

from actraforge.domain import ActionDefinition, ActionKind
from lab.scenarios.definitions import DEFINITIONS
from lab.simulator.plan import DECLARED_FAULTS, SimulationPlan, plan_from_seed
from lab.simulator.transport import WriteFault
from lab_support import DEVICE, Scenario, assert_truth, run_scenario

CASES = [
    (definition.definition_id, scenario, retry)
    for definition in DEFINITIONS.values()
    for scenario in Scenario
    if (scenario is Scenario.REBOOT) == (definition.action_kind is ActionKind.EFFECT)
    for retry in (False, True)
]


def _check_plan(
    definition: ActionDefinition,
    scenario: Scenario,
    retry: bool,
    plan: SimulationPlan,
) -> None:
    outcomes = [
        run_scenario(
            definition,
            scenario,
            plan.faults,
            retry,
            late_arrival_ms=plan.late_arrival_ms,
            clock_offset_ms=plan.clock_offset_ms,
            offline=plan.offline,
        )
        for _ in range(2)
    ]
    try:
        for world, result, requested in outcomes:
            assert_truth(world, definition, result, requested)
        (first_world, first, _), (second_world, second, _) = outcomes
        assert first == second
        assert first_world.trace() == second_world.trace()
        assert first_world.target.real_state(DEVICE) == second_world.target.real_state(DEVICE)
    except AssertionError as error:
        error.add_note(f"{definition.definition_id}, {scenario}, retry_first={retry}, {plan}")
        for world, _, _ in outcomes:
            error.add_note(world.trace().decode())
        raise


@pytest.mark.parametrize(("definition_id", "scenario", "retry"), CASES)
@pytest.mark.parametrize("seed", range(200))
def test_seeded_runs_are_safe_and_deterministic(
    definition_id: str,
    scenario: Scenario,
    retry: bool,
    seed: int,
) -> None:
    _check_plan(DEFINITIONS[definition_id], scenario, retry, plan_from_seed(seed))


PLANS = st.builds(
    SimulationPlan,
    st.integers(0, 2**63 - 1),
    st.lists(st.sampled_from(DECLARED_FAULTS), max_size=4).map(tuple),
    st.integers(2000, 10000),
    st.integers(-100, 100),
    st.none() | st.tuples(st.integers(0, 5000), st.integers(1, 10000)),
)


@pytest.mark.parametrize(("definition_id", "scenario", "retry"), CASES)
@settings(max_examples=30)
@given(plan=PLANS)
@example(plan=SimulationPlan(0, (), 2000, -100, (0, 10000)))
@example(plan=SimulationPlan(0, (WriteFault.DUPLICATE_REQUEST,), 10000, 100, (5000, 1)))
def test_generated_plans_are_safe_and_deterministic(
    definition_id: str,
    scenario: Scenario,
    retry: bool,
    plan: SimulationPlan,
) -> None:
    _check_plan(DEFINITIONS[definition_id], scenario, retry, plan)
