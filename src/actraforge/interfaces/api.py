"""Expose the tenant-scoped action admission and status endpoints."""

import asyncio
import logging
import os
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from dataclasses import dataclass
from typing import Annotated, Protocol, cast
from uuid import uuid4

from fastapi import FastAPI, HTTPException, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ConfigDict, Field
from sqlalchemy.orm import Session, sessionmaker
from temporalio.client import Client
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy

from actraforge.domain import (
    ActionRuleError,
    CanonicalValueError,
    Principal,
    RequestStart,
    StateMachineError,
    TransitionContext,
    admit,
    axes_of,
    derive_attribution,
    derive_resolution,
    resource_keys,
    to_canonical,
)
from actraforge.infrastructure.db import (
    CommandOutcome,
    Definitions,
    database_time_ms,
    has_grant,
    insert_action,
    load_action,
    load_events,
    make_engine,
    make_session_factory,
    run_command_in_session,
)
from actraforge.infrastructure.definitions import DEFINITIONS_FILE_ENV, load_definitions
from actraforge.infrastructure.temporal.messages import ActionInput, dumps
from actraforge.infrastructure.temporal.worker import (
    ADDRESS_ENV,
    DEFAULT_ADDRESS,
    NAMESPACE,
    TASK_QUEUE,
)
from actraforge.infrastructure.temporal.workflow import ActionWorkflow
from actraforge.interfaces.auth import AuthConfig, load_auth

_LOG = logging.getLogger(__name__)


class WorkflowClient(Protocol):
    """Start an action workflow using the slice's fixed identity policies."""

    async def start_workflow(
        self,
        workflow: str,
        arg: str,
        *,
        id: str,
        task_queue: str,
        id_reuse_policy: WorkflowIDReusePolicy,
        id_conflict_policy: WorkflowIDConflictPolicy,
    ) -> object: ...


@dataclass(frozen=True, slots=True)
class _Services:
    session_factory: sessionmaker[Session]
    temporal_client_factory: Callable[[], Awaitable[WorkflowClient]]
    definitions: Definitions
    auth: AuthConfig
    target_tenant: str
    task_queue: str = TASK_QUEUE


class _DeviceConfig(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    mode: str
    interval_s: int


class _Payload(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    device: Annotated[str, Field(min_length=1, max_length=256)]
    config: _DeviceConfig


class _ActionRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    definition: str
    payload: _Payload


def _principal(request: Request, auth: AuthConfig) -> Principal:
    principal = auth.authenticate(request.headers.get("Authorization"))
    if principal is None:
        raise HTTPException(401, "Invalid bearer token", headers={"WWW-Authenticate": "Bearer"})
    return principal


def _admit(services: _Services, principal: Principal, body: _ActionRequest) -> ActionInput:
    if principal.tenant != services.target_tenant:
        raise HTTPException(403, "Target access denied")
    pair = services.definitions.get(body.definition)
    if pair is None:
        raise HTTPException(422, "Invalid action request")
    definition, profile = pair
    action = ActionInput(principal.tenant, str(uuid4()))
    try:
        payload = to_canonical(body.payload.model_dump())
        (resource,) = resource_keys(principal.tenant, definition, profile, payload)
        with services.session_factory.begin() as session:
            if not has_grant(session, principal.tenant, principal.id, resource.resource_id):
                raise HTTPException(403, "Target access denied")
            admission = admit(
                action.tenant_id,
                action.action_id,
                definition,
                profile,
                payload,
                database_time_ms(session),
            )
            insert_action(session, body.definition, principal, payload, admission)
            start = run_command_in_session(
                session,
                action.tenant_id,
                action.action_id,
                RequestStart(),
                run_token=None,
                expected_sequence=admission.state.sequence,
                definitions=services.definitions,
            )
            if start.outcome is not CommandOutcome.APPLIED:
                raise RuntimeError(f"RequestStart refused: {start.refusal_code}")
    except (ActionRuleError, CanonicalValueError, StateMachineError):
        raise HTTPException(422, "Invalid action request") from None
    return action


def _status(services: _Services, tenant_id: str, action_id: str) -> dict[str, object]:
    with services.session_factory() as session:
        stored = load_action(session, tenant_id, action_id)
        if stored is None:
            raise HTTPException(404, "Action not found")
        pair = services.definitions.get(stored.definition_name)
        if pair is None:
            raise HTTPException(500, "Internal server error")
        state = stored.state
        events = load_events(session, state)
        definition, profile = pair
        context = TransitionContext(
            definition,
            profile,
            stored.payload,
            (),
            state.evidence_watermark,
            database_time_ms(session),
        )
        axes = axes_of(state, context)
    return {
        "lifecycle": state.lifecycle,
        "resolution": state.sealed or derive_resolution(axes).resolution,
        "attribution": derive_attribution(axes.verification, axes.history),
        "attempts": [
            {
                "number": attempt.record.attempt_number,
                "send_state": attempt.send,
                "outcome": attempt.assessment.outcome,
            }
            for attempt in state.attempts
        ],
        "events": events,
    }


def _app(configure: Callable[[], AbstractAsyncContextManager[_Services]]) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI) -> AsyncIterator[None]:
        async with configure() as services:
            with services.session_factory.begin() as session:
                services.auth.seed(session)
            app.state.services = services
            yield

    api = FastAPI(lifespan=lifespan)

    @api.exception_handler(RequestValidationError)
    async def validation_error(request: Request, error: Exception) -> JSONResponse:
        return JSONResponse({"detail": "Invalid action request"}, status_code=422)

    @api.post("/v1/actions", status_code=202)
    async def post_action(request: Request) -> dict[str, str]:
        services = cast(_Services, request.app.state.services)
        principal = _principal(request, services.auth)
        try:
            body = _ActionRequest.model_validate_json(await request.body())
        except ValueError:
            raise HTTPException(422, "Invalid action request") from None
        action = await asyncio.to_thread(_admit, services, principal, body)
        try:
            client = await services.temporal_client_factory()
            await client.start_workflow(
                ActionWorkflow.__name__,
                dumps(action),
                id=action.workflow_id,
                task_queue=services.task_queue,
                id_reuse_policy=WorkflowIDReusePolicy.REJECT_DUPLICATE,
                id_conflict_policy=WorkflowIDConflictPolicy.FAIL,
            )
        except Exception:
            # The admission is already durable. ADR 0007 S-1 leaves recovery to the outbox.
            _LOG.warning("Could not start workflow for action %s", action.action_id)
        return {"action_id": action.action_id}

    @api.get("/v1/actions/{action_id}")
    def get_action(request: Request, action_id: str) -> dict[str, object]:
        services = cast(_Services, request.app.state.services)
        principal = _principal(request, services.auth)
        return _status(services, principal.tenant, action_id)

    return api


def create_app(
    *,
    session_factory: sessionmaker[Session],
    temporal_client_factory: Callable[[], Awaitable[WorkflowClient]],
    definitions: Definitions,
    auth: AuthConfig,
    target_tenant: str,
    task_queue: str = TASK_QUEUE,
) -> FastAPI:
    """Create the API with injected persistence and workflow services."""

    @asynccontextmanager
    async def configure() -> AsyncIterator[_Services]:
        yield _Services(
            session_factory, temporal_client_factory, definitions, auth, target_tenant, task_queue
        )

    return _app(configure)


@asynccontextmanager
async def _environment() -> AsyncIterator[_Services]:
    target_tenant = os.environ["ACTRAFORGE_TARGET_TENANT"]
    if not target_tenant:
        raise ValueError("ACTRAFORGE_TARGET_TENANT must not be empty")
    definitions = load_definitions(os.environ[DEFINITIONS_FILE_ENV])
    auth = load_auth(os.environ["ACTRAFORGE_AUTH_FILE"])
    address = os.environ.get(ADDRESS_ENV, DEFAULT_ADDRESS)

    connection: Client | None = None
    connecting = asyncio.Lock()

    async def connect() -> Client:
        nonlocal connection
        async with connecting:
            if connection is None:
                connection = await Client.connect(address, namespace=NAMESPACE)
            return connection

    engine = make_engine()
    try:
        yield _Services(make_session_factory(engine), connect, definitions, auth, target_tenant)
    finally:
        engine.dispose()


app = _app(_environment)
