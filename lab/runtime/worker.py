"""Run the Temporal worker with the simulator's HTTP device adapter."""

import asyncio
import os
import time
from collections.abc import Callable
from dataclasses import dataclass
from itertools import count
from pathlib import Path
from uuid import uuid4

from actraforge.application.ports import SendDeadline
from actraforge.infrastructure.temporal import create_worker_from_env
from lab.adapters.device import DeviceAdapter
from lab.runtime.transport import HttpTransport
from lab.scenarios.definitions import QUEUE_PROFILE


@dataclass(frozen=True, slots=True)
class WallClock:
    """Expose the injected wall clock in epoch milliseconds."""

    wall: Callable[[], float]

    @property
    def now(self) -> int:
        """Return the wall clock reading in whole milliseconds."""
        return int(self.wall() * 1000)


def make_adapter_factory(
    url: str, credential: str, tenant: str, wall: Callable[[], float]
) -> Callable[[SendDeadline | None], DeviceAdapter[WallClock]]:
    """Build fresh adapters and transports using the same wall callable as ingestion."""
    clock = WallClock(wall)

    def make_adapter(deadline: SendDeadline | None) -> DeviceAdapter[WallClock]:
        transport = HttpTransport(
            url.rstrip("/"),
            clock,
            QUEUE_PROFILE.max_transit_ms,
            QUEUE_PROFILE.sources[0].endpoint,
            deadline,
        )
        return DeviceAdapter(
            tenant,
            credential,
            QUEUE_PROFILE,
            transport,
            clock,
            evidence_ids=(str(uuid4()) for _ in count()),
        )

    return make_adapter


async def _run() -> None:
    tenant = os.environ["ACTRAFORGE_TARGET_TENANT"]
    if not tenant:
        raise ValueError("ACTRAFORGE_TARGET_TENANT must not be empty")
    wall = time.time
    factory = make_adapter_factory(
        os.environ["ACTRAFORGE_TARGET_URL"],
        os.environ["ACTRAFORGE_TARGET_CREDENTIAL"],
        tenant,
        wall,
    )
    skew_refused = asyncio.Event()
    async with create_worker_from_env(
        definitions_file=Path(__file__).with_name("definitions.json"),
        adapter_factory=factory,
        wall=wall,
        skew_refused=skew_refused,
    ) as worker:
        async with worker:
            await skew_refused.wait()
        raise SystemExit("Worker stopped after refusing clock skew")


if __name__ == "__main__":
    asyncio.run(_run())
