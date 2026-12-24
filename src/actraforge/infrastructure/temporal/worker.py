"""Build a Temporal worker and manage its environment-configured dependencies."""

import asyncio
import os
import time
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from pathlib import Path

from sqlalchemy import Engine
from sqlalchemy.orm import Session, sessionmaker
from temporalio.client import Client
from temporalio.worker import Worker

from actraforge.application.ports import SendDeadline, TargetAdapter
from actraforge.infrastructure.db import (
    ClockSkewRefused,
    Definitions,
    database_time_ms,
    make_engine,
    make_session_factory,
)
from actraforge.infrastructure.db.repository import MAX_CLOCK_SKEW_MS
from actraforge.infrastructure.definitions import DEFINITIONS_FILE_ENV, load_definitions
from actraforge.infrastructure.temporal.activities import Activities
from actraforge.infrastructure.temporal.workflow import ActionWorkflow

TASK_QUEUE = "actraforge"
NAMESPACE = "default"
DEFAULT_ADDRESS = "127.0.0.1:7233"
ADDRESS_ENV = "TEMPORAL_ADDRESS"


def make_worker_engine(dsn: str | None = None) -> Engine:
    """Use PostgreSQL timeouts below the worker's activity timeouts."""
    return make_engine(dsn, options="-c lock_timeout=5s -c statement_timeout=10s")


def check_clock(session_factory: sessionmaker[Session], wall: Callable[[], float]) -> None:
    """Refuse to start when PostgreSQL falls outside the wall clock tolerance."""
    with session_factory() as session:
        # Bracket the SQL reading so round-trip latency does not look like skew.
        before = int(wall() * 1000)
        database = database_time_ms(session)
        after = int(wall() * 1000)
    if before - database > MAX_CLOCK_SKEW_MS or database - after > MAX_CLOCK_SKEW_MS:
        raise ClockSkewRefused("Worker and PostgreSQL clocks differ by more than 50 ms")


def create_worker(
    client: Client,
    *,
    session_factory: sessionmaker[Session],
    definitions: Definitions,
    adapter_factory: Callable[[SendDeadline | None], TargetAdapter],
    monotonic: Callable[[], float] = time.monotonic,
    wall: Callable[[], float] = time.time,
    task_queue: str = TASK_QUEUE,
    skew_refused: asyncio.Event | None = None,
    activity_executor: ThreadPoolExecutor | None = None,
) -> Worker:
    """Build a worker. The adapter factory must share the supplied wall clock with ingestion."""
    check_clock(session_factory, wall)
    loop = asyncio.get_running_loop()

    def on_skew_refused() -> None:
        if skew_refused is not None:
            loop.call_soon_threadsafe(skew_refused.set)

    activities = Activities(
        session_factory,
        definitions,
        adapter_factory,
        monotonic,
        lambda: int(wall() * 1000),
        on_skew_refused,
    )
    return Worker(
        client,
        task_queue=task_queue,
        workflows=[ActionWorkflow],
        activities=[
            activities.claim,
            activities.step,
            activities.reconcile,
            activities.observe,
            activities.send,
        ],
        activity_executor=activity_executor or ThreadPoolExecutor(max_workers=8),
        max_concurrent_activities=8,
    )


@asynccontextmanager
async def create_worker_from_environment(
    *,
    definitions_file: Path,
    adapter_factory: Callable[[SendDeadline | None], TargetAdapter],
    wall: Callable[[], float],
    skew_refused: asyncio.Event,
) -> AsyncIterator[Worker]:
    """Build the CLI worker and own the database and activity executor lifetimes."""
    definitions = load_definitions(os.environ.get(DEFINITIONS_FILE_ENV, str(definitions_file)))
    engine = make_worker_engine()
    try:
        client = await Client.connect(
            os.environ.get(ADDRESS_ENV, DEFAULT_ADDRESS), namespace=NAMESPACE
        )
        with ThreadPoolExecutor(max_workers=8) as executor:
            yield create_worker(
                client,
                session_factory=make_session_factory(engine),
                definitions=definitions,
                adapter_factory=adapter_factory,
                wall=wall,
                skew_refused=skew_refused,
                activity_executor=executor,
            )
    finally:
        engine.dispose()
