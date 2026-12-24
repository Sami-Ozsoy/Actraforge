"""ADR 0007 acceptance against Temporal, PostgreSQL and the simulator wire."""

import asyncio
import json
import os
import time
from base64 import b64decode
from collections.abc import AsyncIterator, Callable
from concurrent.futures import ThreadPoolExecutor
from contextlib import asynccontextmanager
from dataclasses import asdict, dataclass
from threading import Event, Lock
from typing import cast
from unittest.mock import Mock
from uuid import UUID, uuid4

import httpx
import pytest
from sqlalchemy import Engine, select, text
from sqlalchemy.orm import Session, sessionmaker
from temporalio import activity
from temporalio.client import (
    Client,
    WorkflowExecutionStatus,
    WorkflowFailureError,
    WorkflowHandle,
    WorkflowHistory,
)
from temporalio.exceptions import ActivityError, ApplicationError
from temporalio.worker import Worker

from actraforge.application.ports import SendDeadline, TargetAdapter
from actraforge.domain import (
    ActionDefinition,
    ActionResolution,
    AttemptOutcome,
    Attribution,
    CanonicalObject,
    CanonicalValue,
    DecisionKind,
    DispatchPlan,
    DispatchStep,
    EvidenceRecord,
    Principal,
    PrincipalKind,
    RejectionReason,
    ResourceKey,
    SendState,
    TransitionContext,
    axes_of,
    canonical_object,
    derive_attribution,
    derive_resolution,
)
from actraforge.infrastructure.db import (
    ClockSkewAmbiguous,
    database_time_ms,
    load_action,
    load_events,
    make_session_factory,
    revoke_device,
)
from actraforge.infrastructure.db.models import EvidenceRow
from actraforge.infrastructure.temporal.messages import (
    ActionInput,
    ActivityResult,
    StepResult,
    StepStatus,
    dumps,
    loads,
)
from actraforge.infrastructure.temporal.worker import create_worker, make_worker_engine
from actraforge.infrastructure.temporal.workflow import ActionWorkflow
from actraforge.interfaces.api import create_app
from actraforge.interfaces.auth import AuthConfig, Grant
from lab.runtime.worker import make_adapter_factory
from lab.scenarios.definitions import QUEUE_PROFILE, QUEUE_UPDATE
from lab.scenarios.driver import DriverResult
from lab.simulator.target import QUEUE_FEATURES, DeviceConfig, DeviceState
from lab.simulator.transport import WriteFault
from lab.simulator.truth import TruthKind
from lab_support import DEVICE, TruthView, assert_truth_view

DEFINITION = QUEUE_UPDATE.definition_id
DEFINITIONS = {DEFINITION: (QUEUE_UPDATE, QUEUE_PROFILE)}
MODE = DeviceConfig("eco", 30)
_INITIAL = DeviceConfig()
AGENT = "runtime-agent"
TOKEN = "runtime-token"
OTHER_TOKEN = "other-tenant-token"
HEADERS = {"Authorization": f"Bearer {TOKEN}"}


@dataclass(frozen=True, slots=True)
class Simulator:
    """Manage the single simulator world served by Compose."""

    control: httpx.AsyncClient
    wire_url: str
    credential: str
    initial: DeviceState

    async def create(self) -> None:
        result = await self.control.post(
            "/world",
            json={
                "features": asdict(QUEUE_FEATURES),
                "credentials": {self.credential: self.initial.tenant_id},
                "devices": [asdict(self.initial)],
            },
        )
        assert result.status_code == 201, result.text

    async def fault(self, fault: WriteFault) -> None:
        assert (await self.control.post("/fault", json={"fault": fault})).status_code == 204

    async def truth(self) -> TruthView:
        result = await self.control.post("/truth")
        assert result.status_code == 200, result.text
        return TruthView.from_json(result.content)


@asynccontextmanager
async def simulator(
    tenant: str,
    initial: DeviceConfig = _INITIAL,
    *,
    credential: str | None = None,
) -> AsyncIterator[Simulator]:
    """Set up an independent world and end it at teardown."""
    url = os.environ.get("ACTRAFORGE_SIMULATOR_CONTROL_URL", "http://127.0.0.1:18082")
    wire = os.environ.get("ACTRAFORGE_SIMULATOR_WIRE_URL", "http://127.0.0.1:18081")
    secret = os.environ.get("ACTRAFORGE_CONTROL_SECRET", "dev-control-secret")
    async with httpx.AsyncClient(base_url=url, headers={"X-Control-Secret": secret}) as control:
        target = Simulator(
            control, wire, credential or uuid4().hex, DeviceState(tenant, DEVICE, initial)
        )
        await target.create()
        try:
            yield target
        finally:
            await target.truth()


@dataclass(slots=True)
class _Runtime:
    db: sessionmaker[Session]
    worker_db: sessionmaker[Session]
    temporal: Client
    queue: str
    tenant: str
    api: httpx.AsyncClient
    target: Simulator
    workflows: list[WorkflowHandle[object, None]]

    async def post(
        self, *, device: str = DEVICE, headers: dict[str, str] = HEADERS
    ) -> httpx.Response:
        return await self.api.post(
            "/v1/actions",
            headers=headers,
            json={
                "definition": DEFINITION,
                "payload": {"device": device, "config": asdict(MODE)},
            },
        )

    async def admit(self) -> tuple[str, WorkflowHandle[object, None]]:
        response = await self.post()
        assert response.status_code == 202, response.text
        action_id = cast(str, response.json()["action_id"])
        handle = self.temporal.get_workflow_handle(f"action/{self.tenant}/{action_id}")
        self.workflows.append(handle)
        return action_id, handle

    def evidence_ids(self) -> list[str]:
        with self.db() as session:
            return list(
                session.scalars(
                    select(EvidenceRow.evidence_id)
                    .where(EvidenceRow.tenant_id == self.tenant)
                    .order_by(EvidenceRow.watermark)
                )
            )

    def stored(self, action_id: str) -> DriverResult:
        with self.db() as session:
            stored = load_action(session, self.tenant, action_id)
            assert stored is not None
            state = stored.state
            events = load_events(session, state)
            context = TransitionContext(
                QUEUE_UPDATE,
                QUEUE_PROFILE,
                stored.payload,
                (),
                state.evidence_watermark,
                database_time_ms(session),
            )
            axes = axes_of(state, context)
        return DriverResult(
            state,
            state.sealed or derive_resolution(axes).resolution,
            derive_attribution(axes.verification, axes.history),
            events,
            (),
        )

    def adapter_factory(
        self, wall: Callable[[], float]
    ) -> Callable[[SendDeadline | None], TargetAdapter]:
        return make_adapter_factory(self.target.wire_url, self.target.credential, self.tenant, wall)

    @asynccontextmanager
    async def worker(
        self,
        *,
        monotonic: Callable[[], float] = time.monotonic,
        wall: Callable[[], float] = time.time,
        factory: Callable[[SendDeadline | None], TargetAdapter] | None = None,
    ) -> AsyncIterator[Worker]:
        with ThreadPoolExecutor(max_workers=8) as executor:
            worker = create_worker(
                self.temporal,
                session_factory=self.worker_db,
                definitions=DEFINITIONS,
                adapter_factory=factory or self.adapter_factory(wall),
                task_queue=self.queue,
                monotonic=monotonic,
                wall=wall,
                activity_executor=executor,
            )
            async with worker:
                yield worker

    async def get(self, action_id: str, headers: dict[str, str] = HEADERS) -> httpx.Response:
        return await self.api.get(f"/v1/actions/{action_id}", headers=headers)


@asynccontextmanager
async def _runtime(engine: Engine, initial: DeviceConfig = _INITIAL) -> AsyncIterator[_Runtime]:
    tenant = uuid4().hex
    sessions = make_session_factory(engine)
    client = await Client.connect(
        os.environ.get("TEMPORAL_ADDRESS", "127.0.0.1:7233"), namespace="default"
    )
    queue = f"actraforge-test-{uuid4().hex}"
    other = f"other-{tenant}"
    auth = AuthConfig(
        (
            (TOKEN.encode(), Principal(PrincipalKind.AGENT, AGENT, tenant, "test", None)),
            (OTHER_TOKEN.encode(), Principal(PrincipalKind.AGENT, AGENT, other, "test", None)),
        ),
        (Grant(tenant, AGENT, DEVICE), Grant(other, AGENT, DEVICE)),
    )

    async def connected() -> Client:
        return client

    app = create_app(
        session_factory=sessions,
        temporal_client_factory=connected,
        definitions=DEFINITIONS,
        auth=auth,
        target_tenant=tenant,
        task_queue=queue,
    )
    worker_engine = make_worker_engine(engine.url.render_as_string(hide_password=False))
    try:
        async with (
            simulator(tenant, initial) as target,
            app.router.lifespan_context(app),
            httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://api") as api,
        ):
            state = _Runtime(
                sessions,
                make_session_factory(worker_engine),
                client,
                queue,
                tenant,
                api,
                target,
                [],
            )
            try:
                yield state
            finally:
                for handle in state.workflows:
                    if (await handle.describe()).status is WorkflowExecutionStatus.RUNNING:
                        await handle.terminate("Integration test finished")
    finally:
        worker_engine.dispose()


def assert_published_row(
    result: DriverResult,
    truth: TruthView,
    *,
    writes: int,
    deliveries: int,
    tenant: str,
) -> None:
    """Keep the independent oracle and the published F-01/F-04/F-05 results."""
    assert_truth_view(truth, QUEUE_UPDATE, result, MODE, tenant_id=tenant)
    assert result.resolution is ActionResolution.VERIFIED
    assert result.attribution is Attribution.ATTRIBUTED
    assert sum(entry.kind is TruthKind.WRITE_SENT for entry in truth.truth) == writes
    assert sum(entry.kind is TruthKind.WRITE_ACCEPTED for entry in truth.truth) == deliveries


def _history_contains(node: object, needle: bytes) -> bool:
    if isinstance(node, dict):
        return any(
            needle in name.encode() or _history_contains(value, needle)
            for name, value in node.items()
        )
    if isinstance(node, list):
        return any(_history_contains(value, needle) for value in node)
    if isinstance(node, str):
        if needle in node.encode():
            return True
        try:
            # Protobuf JSON represents payload data and other bytes fields as base64.
            return needle in b64decode(node, validate=True)
        except ValueError:
            return False
    return False


def _assert_history_omits_operation_keys(history: WorkflowHistory, result: DriverResult) -> None:
    encoded = history.to_json()
    events = json.loads(encoded)
    start = history.events[0].workflow_execution_started_event_attributes
    (workflow_input,) = start.input.payloads
    # The same search must find the execution input, which only appears encoded.
    assert workflow_input.data
    assert workflow_input.data not in encoded.encode()
    assert _history_contains(events, workflow_input.data)
    assert result.state.attempts
    for attempt in result.state.attempts:
        assert not _history_contains(events, attempt.record.operation_key.encode())


@pytest.mark.parametrize(
    ("fault", "writes", "deliveries"),
    [
        pytest.param(WriteFault.NONE, 1, 1, id="F-01"),
        pytest.param(WriteFault.LOSE_REQUEST, 2, 1, id="F-04"),
        pytest.param(WriteFault.LOSE_RESPONSE, 1, 1, id="F-05"),
    ],
)
def test_published_rows_through_api(
    isolated_db_engine: Engine, fault: WriteFault, writes: int, deliveries: int
) -> None:
    async def run() -> None:
        async with _runtime(isolated_db_engine) as runtime:
            async with runtime.worker():
                await runtime.target.fault(fault)
                action_id, handle = await runtime.admit()
                finished = True
                try:
                    await asyncio.wait_for(handle.result(), 18)
                except TimeoutError:
                    finished = False
            response = await runtime.get(action_id)
            assert response.status_code == 200
            result = runtime.stored(action_id)
            assert response.json()["resolution"] == result.resolution.value
            assert response.json()["attribution"] == result.attribution.value
            view = await runtime.target.truth()
            assert_published_row(
                result, view, writes=writes, deliveries=deliveries, tenant=runtime.tenant
            )
            assert finished
            history = await handle.fetch_history()
            sends = [
                event.activity_task_scheduled_event_attributes
                for event in history.events
                if event.activity_task_scheduled_event_attributes.activity_type.name == "send"
            ]
            assert len(sends) == sum(
                attempt.send is SendState.SENDING for attempt in result.state.attempts
            )
            assert all(send.retry_policy.maximum_attempts == 1 for send in sends)
            _assert_history_omits_operation_keys(history, result)

    asyncio.run(run())


@asynccontextmanager
async def _paused_reconciliation(
    runtime: _Runtime,
    *,
    monotonic: Callable[[], float] = time.monotonic,
    wall: Callable[[], float] = time.time,
    factory: Callable[[SendDeadline | None], TargetAdapter] | None = None,
) -> AsyncIterator[asyncio.Event]:
    """Hold the first worker at the operation query after its send completes."""
    base = factory or runtime.adapter_factory(wall)
    loop = asyncio.get_running_loop()
    paused = asyncio.Event()
    release = Event()

    def pause(*args: object) -> tuple[EvidenceRecord, ...]:
        loop.call_soon_threadsafe(paused.set)
        if not release.wait(timeout=25):
            raise AssertionError("The test did not release reconciliation")
        raise ClockSkewAmbiguous("Hand off reconciliation to the replacement worker")

    def wrap(deadline: SendDeadline | None) -> TargetAdapter:
        adapter = base(deadline)
        if deadline is not None:
            return adapter
        proxy = Mock(spec=TargetAdapter, wraps=adapter)
        proxy.operation_status.side_effect = pause
        return cast(TargetAdapter, proxy)

    async with runtime.worker(monotonic=monotonic, wall=wall, factory=wrap):
        try:
            yield paused
        finally:
            release.set()


def test_evidence_ids_survive_worker_restart_mid_action(isolated_db_engine: Engine) -> None:
    async def run() -> None:
        async with _runtime(isolated_db_engine) as runtime:
            await runtime.target.fault(WriteFault.LOSE_RESPONSE)
            async with _paused_reconciliation(runtime) as paused:
                action_id, handle = await runtime.admit()
                await asyncio.wait_for(paused.wait(), 15)
                await _assert_first_send_ran_once(handle, failed=False)
                assert (await handle.describe()).status is WorkflowExecutionStatus.RUNNING
                (attempt,) = runtime.stored(action_id).state.attempts
                assert attempt.send is SendState.SENDING
                assert attempt.assessment.outcome is AttemptOutcome.UNKNOWN
                before = runtime.evidence_ids()
                assert before
            async with runtime.worker():
                await asyncio.wait_for(handle.result(), 15)
            assert (await handle.describe()).status is WorkflowExecutionStatus.COMPLETED
            after = runtime.evidence_ids()
            assert after[: len(before)] == before
            assert len(after) > len(before)
            assert len(set(after)) == len(after)
            assert all(UUID(value).version == 4 for value in after)
            result = runtime.stored(action_id)
            assert_published_row(
                result,
                await runtime.target.truth(),
                writes=1,
                deliveries=1,
                tenant=runtime.tenant,
            )
            _assert_history_omits_operation_keys(await handle.fetch_history(), result)

    asyncio.run(run())


@pytest.mark.parametrize("activity_name", ["reconcile", "send"])
def test_worker_shutdown_drains_running_activity(
    isolated_db_engine: Engine, activity_name: str
) -> None:
    async def run() -> None:
        async with _runtime(isolated_db_engine) as runtime:
            loop = asyncio.get_running_loop()
            entered: asyncio.Queue[str] = asyncio.Queue()
            shutdown_received = asyncio.Event()
            release = Event()
            errors: list[BaseException] = []
            base = runtime.adapter_factory(time.time)

            def hold_response[**P, T](exchange: Callable[P, T]) -> Callable[P, T]:
                def blocked(*args: P.args, **kwargs: P.kwargs) -> T:
                    try:
                        # Keep the activity in the adapter after the wire exchange.
                        response = exchange(*args, **kwargs)
                        loop.call_soon_threadsafe(entered.put_nowait, activity.info().activity_id)
                        activity.wait_for_cancelled_sync(timeout=10)
                        details = activity.cancellation_details()
                        assert details is not None
                        assert details.worker_shutdown
                        loop.call_soon_threadsafe(shutdown_received.set)
                        assert release.wait(timeout=10), "The test did not release the adapter"
                        return response
                    except BaseException as error:
                        errors.append(error)
                        loop.call_soon_threadsafe(shutdown_received.set)
                        raise

                return blocked

            def factory(deadline: SendDeadline | None) -> TargetAdapter:
                adapter = base(deadline)
                proxy = Mock(spec=TargetAdapter, wraps=adapter)
                if activity_name == "reconcile":
                    proxy.operation_status.side_effect = hold_response(adapter.operation_status)
                else:
                    proxy.write.side_effect = hold_response(adapter.write)
                return cast(TargetAdapter, proxy)

            async with runtime.worker(factory=factory) as worker:
                shutdown: asyncio.Task[None] | None = None
                try:
                    action_id, handle = await runtime.admit()
                    activity_id = await asyncio.wait_for(entered.get(), 15)
                    shutdown = asyncio.create_task(worker.shutdown())
                    await asyncio.wait_for(shutdown_received.wait(), 12)
                    assert not errors, errors
                    assert not shutdown.done()
                finally:
                    release.set()
                    if shutdown is not None:
                        await asyncio.wait_for(shutdown, 15)

            assert not errors, errors
            assert (await handle.describe()).status is WorkflowExecutionStatus.RUNNING

            async with runtime.worker():
                await asyncio.wait_for(handle.result(), 15)
            assert (await handle.describe()).status is WorkflowExecutionStatus.COMPLETED
            history = await handle.fetch_history()
            (schedule,) = (
                event
                for event in history.events
                if event.activity_task_scheduled_event_attributes.activity_id == activity_id
            )
            assert schedule.activity_task_scheduled_event_attributes.activity_type.name == (
                activity_name
            )
            (start,) = (
                event
                for event in history.events
                if event.activity_task_started_event_attributes.scheduled_event_id
                == schedule.event_id
            )
            assert start.activity_task_started_event_attributes.attempt == 1
            assert any(
                event.activity_task_completed_event_attributes.started_event_id == start.event_id
                for event in history.events
            )
            assert_published_row(
                runtime.stored(action_id),
                await runtime.target.truth(),
                writes=1,
                deliveries=1,
                tenant=runtime.tenant,
            )

    asyncio.run(run())


def test_bypass_credentials_are_refused_without_accepted_writes(isolated_db_engine: Engine) -> None:
    async def run() -> None:
        async with _runtime(isolated_db_engine) as runtime:
            async with httpx.AsyncClient(base_url=runtime.target.wire_url) as wire:
                for headers in ({"X-Target-Credential": TOKEN}, {}):
                    answer = await wire.post(
                        "/write",
                        headers=headers,
                        json={
                            "operation": "update_config",
                            "device": DEVICE,
                            "config": asdict(MODE),
                            "operation_key": "wire-bypass",
                        },
                    )
                    assert answer.json() == {"status": "rejected", "code": "UNAUTHORIZED"}
            truth = await runtime.target.truth()
            assert truth.devices == (runtime.target.initial,)
            assert [entry.kind for entry in truth.truth] == [
                TruthKind.WRITE_SENT,
                TruthKind.WRITE_REFUSED,
                TruthKind.WRITE_SENT,
                TruthKind.WRITE_REFUSED,
            ]

    asyncio.run(run())


def test_admission_is_tenant_scoped_and_revocation_prevents_dispatch(
    isolated_db_engine: Engine,
) -> None:
    async def run() -> None:
        async with _runtime(isolated_db_engine) as runtime:
            other = {"Authorization": f"Bearer {OTHER_TOKEN}"}
            assert (await runtime.post(headers=other)).status_code == 403
            assert (await runtime.post(device="ungranted")).status_code == 403
            action_id, handle = await runtime.admit()
            foreign = await runtime.get(action_id, other)
            missing = await runtime.get("missing", other)
            assert foreign.status_code == missing.status_code == 404
            assert foreign.json() == missing.json()
            with runtime.db.begin() as session:
                revoke_device(session, runtime.tenant, AGENT, DEVICE)
            async with runtime.worker():
                await asyncio.wait_for(handle.result(), 15)
            stored = runtime.stored(action_id)
            assert stored.resolution is ActionResolution.REJECTED
            assert stored.state.rejection is RejectionReason.AUTHORIZATION_DENIED
            assert not stored.state.attempts
            assert not (await runtime.target.truth()).truth

    asyncio.run(run())


@pytest.mark.parametrize("failure", ["revocation", "hash-mismatch"])
def test_send_rechecks_the_committed_intent(isolated_db_engine: Engine, failure: str) -> None:
    async def run() -> None:
        async with _runtime(isolated_db_engine) as runtime:
            base = runtime.adapter_factory(time.time)
            renders = 0

            def factory(deadline: SendDeadline | None) -> TargetAdapter:
                adapter = base(deadline)
                if deadline is not None:
                    return adapter

                def render(
                    definition: ActionDefinition,
                    resource: ResourceKey,
                    payload: CanonicalValue,
                    key: str,
                    expires_at: int | None = None,
                ) -> CanonicalObject:
                    nonlocal renders
                    renders += 1
                    result = adapter.render(definition, resource, payload, key, expires_at)
                    if renders == 2:
                        # The second render is send step 1. The intent has committed and the
                        # pre-dispatch grant check can no longer see this revocation.
                        if failure == "revocation":
                            with runtime.db.begin() as session:
                                revoke_device(session, runtime.tenant, AGENT, DEVICE)
                        else:
                            return canonical_object((("different-request", True),))
                    return result

                proxy = Mock(spec=TargetAdapter, wraps=adapter)
                proxy.render.side_effect = render
                return cast(TargetAdapter, proxy)

            async with runtime.worker(factory=factory):
                action_id, handle = await runtime.admit()
                if failure == "revocation":
                    await asyncio.wait_for(handle.result(), 15)
                else:
                    with pytest.raises(WorkflowFailureError) as failed:
                        await asyncio.wait_for(handle.result(), 15)
                    assert isinstance(failed.value.cause, ActivityError)
                    defect = failed.value.cause.cause
                    assert isinstance(defect, ApplicationError)
                    assert defect.type == "RequestHashMismatch"
                    assert defect.non_retryable
                    assert (await handle.describe()).status is WorkflowExecutionStatus.FAILED
            assert renders == 2
            stored = runtime.stored(action_id)
            (attempt,) = stored.state.attempts
            assert attempt.send is SendState.ABORTED
            assert not (await runtime.target.truth()).truth
            if failure == "revocation":
                history = await handle.fetch_history()
                (schedule,) = (
                    event
                    for event in history.events
                    if event.activity_task_scheduled_event_attributes.activity_type.name == "send"
                )
                (completion,) = (
                    event.activity_task_completed_event_attributes
                    for event in history.events
                    if event.activity_task_completed_event_attributes.scheduled_event_id
                    == schedule.event_id
                )
                (payload,) = completion.result.payloads
                send = loads(json.loads(payload.data), ActivityResult)
                # Without the grant check, send either starts the write or is refused.
                # A later step aborting an expired intent cannot satisfy this assertion.
                assert send.command_committed
                assert not send.applied
                assert stored.resolution is ActionResolution.REJECTED
                assert stored.state.rejection is RejectionReason.AUTHORIZATION_DENIED
            else:
                _assert_history_omits_operation_keys(await handle.fetch_history(), stored)

    asyncio.run(run())


def test_workflow_fails_if_record_step_raises() -> None:
    @activity.defn(name="claim")
    async def claim(encoded: str) -> str:
        return dumps(ActivityResult(StepStatus.CURRENT, 1, True))

    @activity.defn(name="step")
    async def broken_step(encoded: str) -> str:
        # An applied dispatch missing its attempt id provokes a real record_step error.
        return dumps(
            StepResult(
                ActivityResult(StepStatus.CURRENT, 2, True),
                DispatchStep(DispatchPlan(DecisionKind.DISPATCH)),
            )
        )

    async def run() -> None:
        client = await Client.connect(
            os.environ.get("TEMPORAL_ADDRESS", "127.0.0.1:7233"), namespace="default"
        )
        queue = f"actraforge-test-{uuid4().hex}"
        action = ActionInput("tenant", uuid4().hex)
        async with Worker(
            client, task_queue=queue, workflows=[ActionWorkflow], activities=[claim, broken_step]
        ):
            handle = await client.start_workflow(
                ActionWorkflow.run, dumps(action), id=action.workflow_id, task_queue=queue
            )
            try:
                with pytest.raises(WorkflowFailureError) as failed:
                    await asyncio.wait_for(handle.result(), 15)
                assert isinstance(failed.value.cause, ApplicationError)
                assert failed.value.cause.type == "NextStepError"
                assert (await handle.describe()).status is WorkflowExecutionStatus.FAILED
            finally:
                if (await handle.describe()).status is WorkflowExecutionStatus.RUNNING:
                    await handle.terminate("Integration test finished")

    asyncio.run(run())


def test_worker_sessions_have_database_timeouts(isolated_db_engine: Engine) -> None:
    worker_engine = make_worker_engine(isolated_db_engine.url.render_as_string(hide_password=False))
    try:
        worker_db = make_session_factory(worker_engine)
        with worker_db() as session:
            assert session.execute(text("SHOW lock_timeout")).scalar_one() == "5s"
            assert session.execute(text("SHOW statement_timeout")).scalar_one() == "10s"
        with isolated_db_engine.connect() as connection:
            assert connection.execute(text("SHOW lock_timeout")).scalar_one() == "0"
            assert connection.execute(text("SHOW statement_timeout")).scalar_one() == "0"
    finally:
        worker_engine.dispose()


async def _assert_first_send_ran_once(
    handle: WorkflowHandle[object, None], *, failed: bool
) -> None:
    history = await handle.fetch_history()
    schedule = next(
        event
        for event in history.events
        if event.activity_task_scheduled_event_attributes.activity_type.name == "send"
    )
    assert schedule.activity_task_scheduled_event_attributes.retry_policy.maximum_attempts == 1
    (start,) = (
        event.activity_task_started_event_attributes
        for event in history.events
        if event.activity_task_started_event_attributes.scheduled_event_id == schedule.event_id
    )
    assert start.attempt == 1
    assert any(
        (
            event.activity_task_failed_event_attributes
            if failed
            else event.activity_task_completed_event_attributes
        ).scheduled_event_id
        == schedule.event_id
        for event in history.events
    )


@pytest.mark.parametrize("clock", ["monotonic", "wall"])
def test_send_deadline_jump_leaves_unknown_without_connecting(
    isolated_db_engine: Engine, clock: str
) -> None:
    async def run() -> None:
        async with _runtime(isolated_db_engine) as runtime:
            lock = Lock()
            sample = 0

            def reading(real: Callable[[], float], *, matches: bool) -> float:
                nonlocal sample
                with lock:
                    if matches and sample > 0:
                        sample -= 1
                        if sample == 0:
                            return real() + 60
                return real()

            def wall() -> float:
                return reading(time.time, matches=clock == "wall")

            def monotonic() -> float:
                return reading(time.monotonic, matches=clock == "monotonic")

            base = runtime.adapter_factory(wall)

            def factory(deadline: SendDeadline | None) -> TargetAdapter:
                nonlocal sample
                if deadline is not None:
                    # The wall clock also records the exchange start before the deadline check.
                    with lock:
                        sample = 2 if clock == "wall" else 1
                return base(deadline)

            async with _paused_reconciliation(
                runtime, monotonic=monotonic, wall=wall, factory=factory
            ) as paused:
                action_id, handle = await runtime.admit()
                await asyncio.wait_for(paused.wait(), 15)
                await _assert_first_send_ran_once(handle, failed=False)
                result = runtime.stored(action_id)
                (attempt,) = result.state.attempts
                assert attempt.send is SendState.SENDING
                assert attempt.assessment.outcome is AttemptOutcome.UNKNOWN
                assert sample == 0
                view = await runtime.target.truth()
                assert not view.truth
                assert_truth_view(
                    view,
                    QUEUE_UPDATE,
                    result,
                    MODE,
                    tenant_id=runtime.tenant,
                    skip_wire_alignment=True,
                )

    asyncio.run(run())


def test_failed_send_activity_runs_exactly_once(isolated_db_engine: Engine) -> None:
    async def run() -> None:
        async with _runtime(isolated_db_engine) as runtime:
            base = runtime.adapter_factory(time.time)
            calls = 0

            def factory(deadline: SendDeadline | None) -> TargetAdapter:
                nonlocal calls
                if deadline is not None:
                    calls += 1
                    raise ClockSkewAmbiguous(
                        "Injected retryable failure after the committed send start"
                    )
                return base(None)

            async with _paused_reconciliation(runtime, factory=factory) as paused:
                action_id, handle = await runtime.admit()
                await asyncio.wait_for(paused.wait(), 15)
                await _assert_first_send_ran_once(handle, failed=True)
                assert calls == 1
                (attempt,) = runtime.stored(action_id).state.attempts
                assert attempt.send is SendState.SENDING
                assert attempt.assessment.outcome is AttemptOutcome.UNKNOWN
                assert not (await runtime.target.truth()).truth

    asyncio.run(run())
