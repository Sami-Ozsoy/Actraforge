"""Temporal runtime composition."""

import asyncio
from collections.abc import AsyncIterator, Callable
from contextlib import asynccontextmanager
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    from temporalio.worker import Worker

    from actraforge.application.ports import SendDeadline, TargetAdapter


@asynccontextmanager
async def create_worker_from_env(
    *,
    definitions_file: Path,
    adapter_factory: "Callable[[SendDeadline | None], TargetAdapter]",
    wall: Callable[[], float],
    skew_refused: asyncio.Event,
) -> AsyncIterator["Worker"]:
    """Build the environment-configured worker for the process entry point."""
    from actraforge.infrastructure.temporal.worker import create_worker_from_environment

    async with create_worker_from_environment(
        definitions_file=definitions_file,
        adapter_factory=adapter_factory,
        wall=wall,
        skew_refused=skew_refused,
    ) as worker:
        yield worker
