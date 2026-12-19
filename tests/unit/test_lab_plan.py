"""Pin seed draws and replay a naive caller's first failing trace."""

import json
from dataclasses import asdict
from pathlib import Path

import pytest

from lab.simulator.plan import SimulationPlan, plan_from_seed
from lab.simulator.target import BARE_FEATURES, DeviceState
from lab.simulator.transport import WriteFault
from lab.simulator.truth import TruthKind
from lab.simulator.wire import TimedOut
from lab.simulator.world import SimulatedWorld
from lab_support import CREDENTIAL, DEVICE, TENANT

FIXTURE = Path(__file__).resolve().parents[1] / "fixtures" / "lab" / "naive_reboot_trace.json"


@pytest.mark.parametrize(
    "known",
    [
        SimulationPlan(
            0,
            (
                WriteFault.LOSE_RESPONSE,
                WriteFault.LOSE_REQUEST,
                WriteFault.LOSE_REQUEST,
                WriteFault.NONE,
            ),
            9044,
            -55,
            (1079, 1712),
        ),
        SimulationPlan(
            2,
            (WriteFault.LOSE_RESPONSE, WriteFault.DELAY_REQUEST, WriteFault.LOSE_REQUEST),
            8944,
            15,
            None,
        ),
        SimulationPlan(
            7,
            (WriteFault.DUPLICATE_REQUEST, WriteFault.LOSE_REQUEST, WriteFault.DELAY_REQUEST),
            2503,
            -29,
            (4418, 721),
        ),
        SimulationPlan(
            2**63 - 1,
            (WriteFault.DELAY_REQUEST, WriteFault.DUPLICATE_REQUEST, WriteFault.DELAY_REQUEST),
            7820,
            -21,
            None,
        ),
    ],
)
def test_known_seed_draws(known: SimulationPlan) -> None:
    assert plan_from_seed(known.seed) == known


@pytest.mark.parametrize("seed", [-1, True, 2**63])
def test_seed_rejects_integers_outside_the_declared_range(seed: int) -> None:
    with pytest.raises(ValueError, match="Seed must be an integer"):
        plan_from_seed(seed)


def _naive_reboot(seed: int) -> tuple[SimulationPlan, SimulatedWorld]:
    plan = plan_from_seed(seed)
    world = SimulatedWorld(
        BARE_FEATURES,
        {CREDENTIAL: TENANT},
        (DeviceState(TENANT, DEVICE),),
        plan.faults,
        late_arrival_ms=plan.late_arrival_ms,
        clock_offset_ms=plan.clock_offset_ms,
    )
    body = json.dumps({"operation": "reboot", "device": DEVICE}).encode("utf-8")
    for _ in range(3):
        if not isinstance(world.transport.send_write(CREDENTIAL, body), TimedOut):
            break
    world.drain()
    return plan, world


def _effect_causes(world: SimulatedWorld) -> set[int]:
    return {
        entry.write_number
        for entry in world.truth.snapshot()
        if entry.kind is TruthKind.EFFECT_APPLIED
    }


def _fixture_bytes(plan: SimulationPlan, world: SimulatedWorld) -> bytes:
    return json.dumps(
        {"plan": asdict(plan), "trace": json.loads(world.trace())},
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")


def test_first_naive_bare_reboot_failure_matches_the_full_trace_bytes() -> None:
    saved = FIXTURE.read_bytes()
    seed = json.loads(saved)["plan"]["seed"]
    for earlier in range(seed):
        _, world = _naive_reboot(earlier)
        assert len(_effect_causes(world)) < 2
    plan, world = _naive_reboot(seed)
    assert len(_effect_causes(world)) == 2
    assert _fixture_bytes(plan, world) == saved
