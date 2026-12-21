"""Derive reproducible simulation plans from integer seeds."""

from dataclasses import dataclass
from hashlib import sha256
from itertools import count

from lab.simulator.transport import WriteFault

DECLARED_FAULTS = (
    WriteFault.NONE,
    WriteFault.LOSE_REQUEST,
    WriteFault.LOSE_RESPONSE,
    WriteFault.DELAY_REQUEST,
    WriteFault.DUPLICATE_REQUEST,
)


@dataclass(frozen=True, slots=True)
class SimulationPlan:
    """Describe the network, clock and optional offline period for one seed."""

    seed: int
    faults: tuple[WriteFault, ...]
    late_arrival_ms: int
    clock_offset_ms: int
    offline: tuple[int, int] | None


def plan_from_seed(seed: int) -> SimulationPlan:
    """Draw a format-1 simulation plan using the specified SHA-256 sequence."""
    if type(seed) is not int or not 0 <= seed < 2**63:
        raise ValueError("Seed must be an integer from 0 to 2**63 - 1")
    draws = count()

    def below(bound: int) -> int:
        digest = sha256(f"actraforge-lab/1:{seed}:{next(draws)}".encode("ascii")).digest()
        return int.from_bytes(digest[:8], "big") % bound

    faults = tuple(DECLARED_FAULTS[below(5)] for _ in range(below(5)))
    late = 2000 + below(8001)
    offset = below(201) - 100
    offline = (below(5001), 1 + below(10000)) if below(2) else None
    return SimulationPlan(seed, faults, late, offset, offline)
