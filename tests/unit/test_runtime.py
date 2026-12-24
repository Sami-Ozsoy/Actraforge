"""Docker-free checks of the runtime's transport, timing and error boundaries."""

import asyncio
import json
import socket
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from dataclasses import asdict, replace
from pathlib import Path
from types import SimpleNamespace
from typing import cast
from unittest.mock import MagicMock, Mock
from uuid import UUID

import httpx
import psycopg
import pytest
from psycopg import errors as pg_errors
from sqlalchemy import create_engine
from sqlalchemy.exc import DBAPIError, OperationalError
from sqlalchemy.orm import Session, sessionmaker
from temporalio import activity, workflow
from temporalio.exceptions import ApplicationError
from temporalio.worker.workflow_sandbox import SandboxedWorkflowRunner

from actraforge.application.ports import SendDeadline, TargetAdapter
from actraforge.domain import (
    ActionResolution,
    AttemptRecord,
    Claim,
    Command,
    DecisionKind,
    DispatchPlan,
    DispatchStep,
    EvidenceRecord,
    FinishedStep,
    NextStepError,
    NoChangeCode,
    Principal,
    PrincipalKind,
    ReconcileStep,
    RecordDispatchIntent,
    RecordSendAborted,
    RecordSendStarted,
    RefusalCode,
    RequestStart,
    ResourceKey,
    RunPolicy,
    RunProgress,
    StartSendStep,
    TransitionContext,
    admit,
    apply,
    canonical_bytes,
    canonical_object,
    next_step,
    target_request_hash,
)
from actraforge.infrastructure import codec
from actraforge.infrastructure.db import (
    ActionNotFoundError,
    ClockSkewAmbiguous,
    ClockSkewRefused,
    CommandChooser,
    CommandOutcome,
    CommandResult,
    CommandScope,
    EvidenceIdConflict,
    EvidenceTenantMismatch,
    IngestionError,
    StoredAction,
)
from actraforge.infrastructure.definitions import load_definitions
from actraforge.infrastructure.temporal import activities, worker
from actraforge.infrastructure.temporal.activities import (
    Activities,
    ClaimContentionError,
    ClockRegressionError,
    RequestHashMismatch,
    SendDefect,
    is_retryable,
    send_cutoff,
)
from actraforge.infrastructure.temporal.messages import (
    ActionInput,
    ActivityResult,
    RunInput,
    SendInput,
    StepInput,
    StepResult,
    StepStatus,
    dumps,
    loads,
)
from actraforge.infrastructure.temporal.workflow import ActionWorkflow
from lab.runtime.transport import HttpTransport
from lab.runtime.worker import WallClock, make_adapter_factory
from lab.runtime.worker import _run as run_worker
from lab.scenarios.definitions import FULL_PROFILE, FULL_UPDATE, QUEUE_PROFILE, QUEUE_UPDATE
from lab.server.__main__ import _Simulation
from lab.simulator.target import QUEUE_FEATURES, DeviceConfig, DeviceState
from lab.simulator.wire import Delivered, TimedOut
from lab_support import CREDENTIAL, DEVICE, TENANT, scenario_payload

DEFINITIONS_FILE = Path(__file__).resolve().parents[2] / "lab" / "runtime" / "definitions.json"
_ACTION = ActionInput(TENANT, "action")
_TOKEN = "claim"
_RENDERING = canonical_object((("request", "rendered"),))


def test_definitions_match_lab_codec_bytes() -> None:
    definitions = load_definitions(DEFINITIONS_FILE)
    assert definitions == {QUEUE_UPDATE.definition_id: (QUEUE_UPDATE, QUEUE_PROFILE)}
    expected = {name: codec.encode(value) for name, value in definitions.items()}
    assert DEFINITIONS_FILE.read_bytes() == (
        json.dumps(expected, sort_keys=True, separators=(",", ":")) + "\n"
    ).encode("ascii")


def test_queue_world_accepts_rendered_command_with_expiry() -> None:
    simulation = _Simulation("control", lambda: 1_000_000)
    settings = {
        "features": asdict(QUEUE_FEATURES),
        "credentials": {CREDENTIAL: TENANT},
        "devices": [asdict(DeviceState(TENANT, DEVICE))],
    }
    simulation.create(json.dumps(settings).encode())
    assert simulation.world is not None
    factory = make_adapter_factory("http://simulator", CREDENTIAL, TENANT, lambda: 1000)
    expiry = QUEUE_UPDATE.command_expiry_ms
    assert expiry is not None
    expires_at = 1_000_000 + expiry
    config = DeviceConfig("eco", 30)
    request = factory(None).render(
        QUEUE_UPDATE,
        ResourceKey(TENANT, "device", DEVICE),
        scenario_payload(config),
        "key",
        expires_at,
    )
    body = canonical_bytes(request)
    assert json.loads(body)["expires_at"] == expires_at
    reply = simulation.world.transport.send_write(CREDENTIAL, body)
    assert isinstance(reply, Delivered)
    assert json.loads(reply.body) == {"status": "applied"}
    assert simulation.world.target.real_state(DEVICE).config == config


def test_adapter_factory_never_uses_sequential_evidence_ids() -> None:
    ids: set[str] = set()

    def wall() -> float:
        return 1000.025

    for _ in range(3):
        factory = make_adapter_factory("http://simulator", "credential", "tenant", wall)
        bound = SendDeadline(1.0, 1000100, lambda: 0.0, lambda: 1000025)
        for adapter in (factory(None), factory(bound)):
            assert adapter.clock.now == 1000025
            assert adapter.evidence_ids is not None
            for _ in range(10):
                evidence_id = next(adapter.evidence_ids)
                assert UUID(evidence_id).version == 4
                assert evidence_id not in ids
                ids.add(evidence_id)


def test_worker_environment_requires_target_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ACTRAFORGE_TARGET_URL", "http://device")
    monkeypatch.setenv("ACTRAFORGE_TARGET_CREDENTIAL", "credential")
    monkeypatch.delenv("ACTRAFORGE_TARGET_TENANT", raising=False)
    with pytest.raises(KeyError, match="ACTRAFORGE_TARGET_TENANT"):
        asyncio.run(run_worker())


def test_worker_environment_rejects_empty_target_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ACTRAFORGE_TARGET_TENANT", "")
    with pytest.raises(ValueError, match="ACTRAFORGE_TARGET_TENANT must not be empty"):
        asyncio.run(run_worker())


@pytest.mark.parametrize("clock", ["monotonic", "wall"])
def test_deadline_jump_at_either_boundary_opens_no_connection(clock: str) -> None:
    readings = {"monotonic": 0.0, "wall": 500.0}
    deadline = SendDeadline(
        1.0, 501_000, lambda: readings["monotonic"], lambda: int(readings["wall"] * 1000)
    )
    connection = Mock(side_effect=AssertionError("Deadline was checked after creating transport"))
    transport = HttpTransport(
        "http://127.0.0.1",
        WallClock(lambda: readings["wall"]),
        1000,
        "device",
        deadline,
        connection,
    )
    readings[clock] = 1 if clock == "monotonic" else 501
    assert isinstance(transport.send_write("credential", b"{}"), TimedOut)
    connection.assert_not_called()


@pytest.mark.parametrize("failure", [False, True], ids=["dns-expires", "dns-fails"])
def test_dns_cannot_open_a_connection_after_the_deadline(
    failure: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    now = 0.0

    def monotonic() -> float:
        return now

    def resolve(host: str, port: int, *, type: socket.SocketKind) -> list[object]:
        nonlocal now
        assert (host, port, type) == ("device", 8081, socket.SOCK_STREAM)
        if failure:
            raise socket.gaierror("DNS failure")
        now = 2.0
        return [(socket.AF_INET, type, 6, "", ("192.0.2.1", port))]

    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    connection = Mock()
    deadline = SendDeadline(1.0, 1000, monotonic, lambda: 0)
    transport = HttpTransport(
        "http://device:8081", WallClock(lambda: 0), 250, "device", deadline, connection
    )
    assert isinstance(transport.send_write("credential", b"{}"), TimedOut)
    connection.assert_not_called()


@pytest.mark.parametrize("kind", ["ok", "timeout", "connection", "non_200"])
def test_http_exchange_uses_a_fresh_connection_and_conservative_timeouts(
    kind: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests: list[httpx.Request] = []

    def respond(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if kind == "timeout":
            raise httpx.ReadTimeout("response lost", request=request)
        if kind == "connection":
            raise httpx.ConnectError("connection failed", request=request)
        return httpx.Response(200 if kind == "ok" else 503, content=b"{}")

    connection = Mock(side_effect=lambda: httpx.MockTransport(respond))
    resolve = Mock(
        return_value=[
            (socket.AF_INET6, socket.SOCK_STREAM, 6, "", ("2001:db8::1", 8081, 0, 0)),
            (socket.AF_INET, socket.SOCK_STREAM, 6, "", ("192.0.2.1", 8081)),
        ]
    )
    monkeypatch.setattr(socket, "getaddrinfo", resolve)
    clock = WallClock(lambda: 5)
    deadline = SendDeadline(1.5, 6000, lambda: 1.0, lambda: clock.now)
    transport = HttpTransport("http://device:8081", clock, 250, "device", deadline, connection)
    write = transport.send_write("credential", b"{}")
    query = transport.send_query("credential", b"{}")
    assert isinstance(write, Delivered if kind == "ok" else TimedOut)
    assert isinstance(query, Delivered if kind == "ok" else TimedOut)
    assert connection.call_count == 2
    assert resolve.call_count == 2
    assert [request.url.path for request in requests] == ["/write", "/query"]
    for request in requests:
        assert request.url.host == "2001:db8::1"
        assert request.headers["Host"] == "device:8081"
        assert request.headers["X-Target-Credential"] == "credential"
        assert request.headers["Connection"] == "close"
        assert request.extensions["timeout"]["read"] == 10
        assert request.extensions["timeout"]["write"] == 0.25
    assert requests[0].extensions["timeout"]["connect"] == 0.5
    assert requests[0].extensions["timeout"]["pool"] == 0.5
    assert requests[1].extensions["timeout"]["connect"] == 5


@pytest.mark.parametrize("delta", [1000, 599_000])
def test_send_cutoff_uses_action_contract_and_recovery_window(delta: int) -> None:
    first = AttemptRecord("one", "action", 1, "key", 100, None, "v1:sha256:" + 64 * "0")
    resend = AttemptRecord("two", "action", 2, "key", 100 + delta, None, first.target_request_hash)
    # ACTION_CONTRACT §8.2: 5,000 ms dispatch latency minus 1,000 ms transit.
    assert send_cutoff(first, first, FULL_UPDATE, FULL_PROFILE) == 4100
    assert send_cutoff(first, first, QUEUE_UPDATE, QUEUE_PROFILE) == 4100
    # RECOVERY §5: latest send start also fits within the 600,000 ms dedup window,
    # measured from the first intent, with 5,000 ms dispatch and 100 ms clock margin.
    assert send_cutoff(resend, first, FULL_UPDATE, FULL_PROFILE) == min(4100 + delta, 595_000)


def test_activity_error_classes_follow_the_adr_retry_table() -> None:
    expected: dict[type[Exception], bool] = {
        ActionNotFoundError: False,
        ClaimContentionError: True,
        ClockRegressionError: True,
        ClockSkewAmbiguous: True,
        ClockSkewRefused: False,
        codec.CodecError: False,
        EvidenceIdConflict: False,
        EvidenceTenantMismatch: False,
        IngestionError: False,
        RequestHashMismatch: False,
        SendDefect: False,
    }
    for kind, retryable in expected.items():
        assert kind.__dict__["retryable"] is retryable
        assert is_retryable(kind()) is retryable
    assert is_retryable(OperationalError(None, None, Exception()))
    invalid = NextStepError("The action must be claimed before entering the run loop")
    assert not is_retryable(invalid)

    class DerivedClockSkew(ClockSkewAmbiguous):
        pass

    assert not is_retryable(DerivedClockSkew())


@pytest.mark.parametrize("error_type", [pg_errors.LockNotAvailable, pg_errors.QueryCanceled])
def test_postgresql_timeouts_are_retryable_as_raised_by_sqlalchemy(
    error_type: type[psycopg.OperationalError],
) -> None:
    original = error_type()
    dialect = create_engine("postgresql+psycopg://").dialect
    wrapped = DBAPIError.instance("SELECT 1", (), original, psycopg.Error, dialect=dialect)
    assert type(wrapped) is OperationalError
    assert wrapped.orig is original
    assert is_retryable(wrapped)
    assert is_retryable(original)


def _pending_scope() -> CommandScope:
    payload = scenario_payload(DeviceConfig("eco", 30))
    context = TransitionContext(FULL_UPDATE, FULL_PROFILE, payload, (), 0, 1000)
    state = admit(TENANT, _ACTION.action_id, FULL_UPDATE, FULL_PROFILE, payload, 1000).state
    key = "stored-operation-key"
    digest = target_request_hash(
        FULL_PROFILE.adapter_id, FULL_PROFILE.adapter_version, key, _RENDERING
    )
    attempt = AttemptRecord("attempt", _ACTION.action_id, 1, key, 1000, None, digest)
    for command in (RequestStart(), Claim(_TOKEN), RecordDispatchIntent(_TOKEN, attempt)):
        transition = apply(state, command, context)
        assert transition.event is not None, transition.code
        state = transition.state
    principal = Principal(PrincipalKind.AGENT, "agent", TENANT, "test", None)
    stored = StoredAction(FULL_UPDATE.definition_id, principal, payload, state, 1000)
    return CommandScope(Mock(spec=Session), stored, state, context)


def _activities(
    factory: Callable[[SendDeadline | None], TargetAdapter],
    monotonic: Callable[[], float] = lambda: 1.0,
    wall_ms: Callable[[], int] = lambda: 1000,
) -> Activities:
    return Activities(
        Mock(spec=sessionmaker),
        {FULL_UPDATE.definition_id: (FULL_UPDATE, FULL_PROFILE)},
        factory,
        monotonic,
        wall_ms,
        Mock(),
    )


def test_domain_clock_regression_next_step_error_is_retryable() -> None:
    scope = _pending_scope()
    progress = RunProgress(pending_send="attempt")
    # RUN_LOOP rule 3.4: the pending intent is now dated after runtime_time.
    with pytest.raises(NextStepError, match="CLOCK_REGRESSION") as refused:
        next_step(scope.state, replace(scope.context, runtime_time=999), progress, RunPolicy())
    assert is_retryable(refused.value)


@pytest.mark.parametrize("repository_refusal", [True, False], ids=["repository", "domain"])
def test_send_start_clock_regression_returns_unapplied_sequence(
    repository_refusal: bool, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = _pending_scope()
    regressed = replace(scope.context, runtime_time=999)
    adapter = Mock(spec=TargetAdapter)
    adapter.render.return_value = _RENDERING

    def transact(
        sessions: object, tenant: str, action: str, chooser: CommandChooser[bool], **kwargs: object
    ) -> CommandResult[bool]:
        if repository_refusal:
            return CommandResult(
                CommandOutcome.REFUSED,
                scope.state.sequence,
                refusal_code=RefusalCode.CLOCK_REGRESSION,
            )
        command, value = chooser(replace(scope, context=regressed))
        assert isinstance(command, RecordSendStarted)
        transition = apply(scope.state, command, regressed)
        assert transition.code is RefusalCode.CLOCK_REGRESSION
        return CommandResult(
            CommandOutcome.REFUSED, scope.state.sequence, refusal_code=transition.code, value=value
        )

    monkeypatch.setattr(Activities, "_read", lambda *_: scope.stored)
    monkeypatch.setattr(activities, "_grant", lambda _: True)
    monkeypatch.setattr(activities, "run_command", transact)
    factory = Mock(return_value=adapter)
    request = SendInput(RunInput(_ACTION, _TOKEN, scope.state.sequence), "attempt")
    result = loads(_activities(factory).send(dumps(request)), ActivityResult)
    assert result == ActivityResult(StepStatus.CURRENT, scope.state.sequence)
    factory.assert_called_once_with(None)
    adapter.write.assert_not_called()


@pytest.mark.parametrize(
    "code", [code for code in RefusalCode if code is not RefusalCode.CLOCK_REGRESSION]
)
def test_refused_send_start_does_not_write_even_with_true_chooser_value(
    code: RefusalCode, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = _pending_scope()
    adapter = Mock(spec=TargetAdapter)
    adapter.render.return_value = _RENDERING
    factory = Mock(return_value=adapter)
    ingest = Mock()

    def transact(
        sessions: object, tenant: str, action: str, chooser: CommandChooser[bool], **kwargs: object
    ) -> CommandResult[bool]:
        command, value = chooser(scope)
        assert command == RecordSendStarted(_TOKEN, "attempt")
        assert value is True
        # The repository carries the chooser's value even when applying its command was refused.
        return CommandResult(
            CommandOutcome.REFUSED,
            scope.state.sequence,
            refusal_code=code,
            runtime_time=scope.context.runtime_time,
            value=value,
        )

    monkeypatch.setattr(Activities, "_read", lambda *_: scope.stored)
    monkeypatch.setattr(Activities, "_ingest", ingest)
    monkeypatch.setattr(activities, "_grant", lambda _: True)
    monkeypatch.setattr(activities, "run_command", transact)
    request = SendInput(RunInput(_ACTION, _TOKEN, scope.state.sequence), "attempt")

    result = loads(_activities(factory).send(dumps(request)), ActivityResult)

    adapter.write.assert_not_called()
    factory.assert_called_once_with(None)
    ingest.assert_not_called()
    assert result == ActivityResult(StepStatus.CURRENT, scope.state.sequence)


@pytest.mark.parametrize("failure", ["attempt-lookup", "cutoff"])
def test_pre_start_programming_errors_are_non_retryable_send_defects(
    failure: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = _pending_scope()
    adapter = Mock(spec=TargetAdapter)
    adapter.render.return_value = _RENDERING
    factory = Mock(return_value=adapter)
    transaction = Mock()
    ingest = Mock()
    cutoff = Mock(side_effect=ValueError("A resend requires a declared idempotency window"))
    monkeypatch.setattr(Activities, "_read", lambda *_: scope.stored)
    monkeypatch.setattr(Activities, "_ingest", ingest)
    monkeypatch.setattr(activities, "run_command", transaction)
    monkeypatch.setattr(activities, "send_cutoff", cutoff)

    attempt_id = "missing" if failure == "attempt-lookup" else "attempt"
    request = SendInput(RunInput(_ACTION, _TOKEN, scope.state.sequence), attempt_id)
    with pytest.raises(ApplicationError) as caught:
        _activities(factory).send(dumps(request))

    assert caught.value.type == "SendDefect"
    assert caught.value.non_retryable
    if failure == "attempt-lookup":
        factory.assert_not_called()
        cutoff.assert_not_called()
    else:
        cutoff.assert_called_once()
    transaction.assert_not_called()
    adapter.write.assert_not_called()
    ingest.assert_not_called()


def test_interrupted_send_start_returns_no_sequence_without_writing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scope = _pending_scope()
    adapter = Mock(spec=TargetAdapter)
    adapter.render.return_value = _RENDERING
    factory = Mock(return_value=adapter)
    transaction = Mock(side_effect=OperationalError(None, None, psycopg.OperationalError()))
    ingest = Mock()
    monkeypatch.setattr(Activities, "_read", lambda *_: scope.stored)
    monkeypatch.setattr(Activities, "_ingest", ingest)
    monkeypatch.setattr(activities, "run_command", transaction)

    request = SendInput(RunInput(_ACTION, _TOKEN, scope.state.sequence), "attempt")
    result = loads(_activities(factory).send(dumps(request)), ActivityResult)

    assert result == ActivityResult(StepStatus.CURRENT, None)
    transaction.assert_called_once()
    factory.assert_called_once_with(None)
    adapter.write.assert_not_called()
    ingest.assert_not_called()


def test_database_failure_during_hash_mismatch_abort_still_fails_as_hash_mismatch(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scope = _pending_scope()
    adapter = Mock(spec=TargetAdapter)
    adapter.render.return_value = canonical_object((("request", "changed"),))
    transaction = Mock(side_effect=OperationalError(None, None, psycopg.OperationalError()))
    monkeypatch.setattr(Activities, "_read", lambda *_: scope.stored)
    monkeypatch.setattr(Activities, "_command", transaction)
    run = RunInput(_ACTION, _TOKEN, scope.state.sequence)

    with pytest.raises(ApplicationError) as caught:
        _activities(Mock(return_value=adapter)).send(dumps(SendInput(run, "attempt")))

    assert caught.value.type == "RequestHashMismatch"
    assert caught.value.non_retryable
    transaction.assert_called_once_with(run, RecordSendAborted(_TOKEN, "attempt"))
    adapter.write.assert_not_called()


@pytest.mark.parametrize(
    "error", [None, ClockSkewRefused, EvidenceIdConflict, EvidenceTenantMismatch, codec.CodecError]
)
def test_send_uses_pre_transaction_deadline_and_surfaces_post_write_defects(
    error: type[Exception] | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    scope = _pending_scope()
    runtime = replace(scope.context, runtime_time=1010)
    adapter = Mock(spec=TargetAdapter)
    adapter.render.return_value = _RENDERING
    monotonic = Mock(return_value=1.0)
    wall_ms = Mock(return_value=1000)
    ingest = Mock(side_effect=None if error is None else error())

    def transact(
        sessions: object,
        tenant: str,
        action: str,
        command: Command | CommandChooser[bool],
        **kwargs: object,
    ) -> CommandResult[bool]:
        if callable(command):
            selected, value = command(replace(scope, context=runtime))
            assert isinstance(selected, RecordSendStarted)
            transition = apply(scope.state, selected, runtime)
            assert transition.event is not None, transition.code
            # Delay the commit acknowledgement after the chooser and database time sample.
            monotonic.return_value = 1.25
            wall_ms.return_value = 1250
            return CommandResult(
                CommandOutcome.APPLIED, transition.state.sequence, runtime_time=1010, value=value
            )
        return CommandResult(CommandOutcome.APPLIED, scope.state.sequence + 2)

    monkeypatch.setattr(Activities, "_read", lambda *_: scope.stored)
    monkeypatch.setattr(Activities, "_ingest", ingest)
    monkeypatch.setattr(activities, "_grant", lambda _: True)
    monkeypatch.setattr(activities, "run_command", transact)
    factory = Mock(return_value=adapter)
    request = dumps(SendInput(RunInput(_ACTION, _TOKEN, scope.state.sequence), "attempt"))
    bound = _activities(factory, monotonic, wall_ms)
    if error is None:
        assert loads(bound.send(request), ActivityResult).applied
    else:
        with pytest.raises(ApplicationError) as failure:
            bound.send(request)
        assert failure.value.type == error.__name__
        assert failure.value.non_retryable
    # ADR §5: cutoff 5000, database time 1010, so both pre-transaction readings add 3990 ms.
    assert factory.call_args_list[-1].args == (SendDeadline(4.99, 4990, monotonic, wall_ms),)
    adapter.write.assert_called_once()
    ingest.assert_called_once()
    assert cast(Mock, bound.on_skew_refused).call_count == (1 if error is ClockSkewRefused else 0)


def test_resend_activity_deadline_uses_first_intent_for_the_operation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scope = _pending_scope()
    first = scope.state.attempts[0].record
    started = apply(scope.state, RecordSendStarted(_TOKEN, first.attempt_id), scope.context)
    assert started.event is not None, started.code
    runtime = replace(scope.context, runtime_time=594_000)
    resend = replace(first, attempt_id="resend", attempt_number=2, intent_at=runtime.runtime_time)
    intent = apply(started.state, RecordDispatchIntent(_TOKEN, resend), runtime)
    assert intent.event is not None, intent.code

    adapter = Mock(spec=TargetAdapter)
    adapter.render.return_value = _RENDERING
    factory = Mock(return_value=adapter)
    monkeypatch.setattr(Activities, "_read", lambda *_: replace(scope.stored, state=intent.state))
    monkeypatch.setattr(Activities, "_ingest", Mock())
    monkeypatch.setattr(activities, "_grant", lambda _: True)

    def transact(
        sessions: object,
        tenant: str,
        action: str,
        command: Command | CommandChooser[bool],
        **kwargs: object,
    ) -> CommandResult[bool]:
        if not callable(command):
            return CommandResult(CommandOutcome.APPLIED, intent.state.sequence + 2)
        selected, value = command(replace(scope, state=intent.state, context=runtime))
        assert selected == RecordSendStarted(_TOKEN, resend.attempt_id)
        transition = apply(intent.state, selected, runtime)
        assert transition.event is not None, transition.code
        return CommandResult(
            CommandOutcome.APPLIED,
            transition.state.sequence,
            runtime_time=runtime.runtime_time,
            value=value,
        )

    monkeypatch.setattr(activities, "run_command", transact)
    bound = _activities(factory)
    request = SendInput(RunInput(_ACTION, _TOKEN, intent.state.sequence), resend.attempt_id)
    assert loads(bound.send(dumps(request)), ActivityResult).applied

    # The first intent at 1000 ms gives a cutoff of 595900 ms, 1900 ms after database time.
    factory.assert_called_with(SendDeadline(2.9, 2900, bound.monotonic, bound.wall_ms))
    adapter.write.assert_called_once()


type _StartedSend = tuple[Activities, SendInput, Mock, Mock]


@pytest.fixture
def started_send(monkeypatch: pytest.MonkeyPatch) -> _StartedSend:
    scope = _pending_scope()
    adapter = Mock(spec=TargetAdapter)
    adapter.render.return_value = _RENDERING
    adapter.write.return_value = Mock(spec=EvidenceRecord)
    transaction = Mock(
        return_value=CommandResult(
            CommandOutcome.APPLIED, scope.state.sequence + 1, runtime_time=1000, value=True
        )
    )
    monkeypatch.setattr(Activities, "_read", lambda *_: scope.stored)
    monkeypatch.setattr(activities, "run_command", transaction)
    request = SendInput(RunInput(_ACTION, _TOKEN, scope.state.sequence), "attempt")
    return _activities(Mock(return_value=adapter)), request, adapter, transaction


@pytest.mark.parametrize(
    "failure",
    ["retry-limit", "deadline-after-ingest", "non-retryable"],
)
def test_send_persistence_returns_lost_result_without_evaluation(
    failure: str, started_send: _StartedSend, monkeypatch: pytest.MonkeyPatch
) -> None:
    bound, request, adapter, transaction = started_send
    clock = Mock(return_value=1.0)
    sleep = Mock()
    ingest = Mock()
    match failure:
        case "retry-limit":
            ingest.side_effect = OperationalError(None, None, psycopg.OperationalError())
        case "deadline-after-ingest":

            def finish_at_deadline(*args: object) -> None:
                clock.return_value = 41.0

            ingest.side_effect = finish_at_deadline
        case "non-retryable":
            ingest.side_effect = IngestionError()
    monkeypatch.setattr(Activities, "_ingest", ingest)
    monkeypatch.setattr(activities, "time", SimpleNamespace(sleep=sleep))

    result = loads(replace(bound, monotonic=clock).send(dumps(request)), ActivityResult)

    transaction.assert_called_once()
    assert ingest.call_count == (6 if failure == "retry-limit" else 1)
    assert [call.args for call in sleep.call_args_list] == (
        [(0.2,)] * 5 if failure == "retry-limit" else []
    )
    adapter.write.assert_called_once()
    assert result == ActivityResult(StepStatus.CURRENT, None, applied=True, command_committed=True)


def test_lost_send_result_reconciles_without_resending(
    started_send: _StartedSend, monkeypatch: pytest.MonkeyPatch
) -> None:
    bound, request, adapter, transaction = started_send
    assert request.run.sequence is not None
    sequence = request.run.sequence
    claim_sequence = sequence - 1
    ingest = Mock(side_effect=IngestionError())
    monkeypatch.setattr(Activities, "_ingest", ingest)
    monkeypatch.setattr(workflow, "uuid4", lambda: _TOKEN)
    calls = iter(["claim", "step", "step", "send", "step", "step", "reconcile", "observe", "step"])

    async def execute(name: str, encoded: str, **kwargs: object) -> str:
        assert name == next(calls)
        if name == "send":
            assert loads(encoded, SendInput) == request
            result = bound.send(encoded)
            assert loads(result, ActivityResult) == ActivityResult(
                StepStatus.CURRENT, None, applied=True, command_committed=True
            )
            return result
        if name == "claim":
            assert loads(encoded, RunInput) == replace(request.run, sequence=None)
            return dumps(ActivityResult(StepStatus.CURRENT, claim_sequence, applied=True))
        if name in {"reconcile", "observe"}:
            run = loads(encoded, RunInput)
            assert run == replace(request.run, sequence=sequence + 1)
            return dumps(ActivityResult(StepStatus.CURRENT, sequence + 1))
        assert name == "step"
        step = loads(encoded, StepInput)
        if step.progress == RunProgress():
            assert step.run.sequence == claim_sequence
            return dumps(
                StepResult(
                    ActivityResult(StepStatus.CURRENT, sequence, applied=True),
                    DispatchStep(DispatchPlan(DecisionKind.DISPATCH)),
                    request.attempt_id,
                )
            )
        if step.progress.pending_send == request.attempt_id:
            assert step.run.sequence == sequence
            return dumps(
                StepResult(ActivityResult(StepStatus.CURRENT, sequence), StartSendStep("attempt"))
            )
        if step.progress.observed:
            return dumps(
                StepResult(
                    ActivityResult(StepStatus.CURRENT, sequence + 1),
                    FinishedStep(ActionResolution.VERIFIED),
                )
            )
        assert step.progress == RunProgress(reconcile_due=True, after_send=True)
        if step.run.sequence is None:
            return dumps(StepResult(ActivityResult(StepStatus.STALE, sequence + 1)))
        assert step.run.sequence == sequence + 1
        return dumps(StepResult(ActivityResult(StepStatus.CURRENT, sequence + 1), ReconcileStep(0)))

    async def sleep(_: object) -> None:
        return

    monkeypatch.setattr(workflow, "execute_activity", execute)
    monkeypatch.setattr(workflow, "sleep", sleep)
    asyncio.run(ActionWorkflow()._run(request.run.action))

    assert next(calls, None) is None
    adapter.write.assert_called_once()
    transaction.assert_called_once()
    ingest.assert_called_once()


def test_send_persistence_budget_stops_at_forty_seconds_from_activity_start(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    scope = _pending_scope()
    now = 100.0
    ingest_times: list[float] = []
    sleeps: list[float] = []
    evidence = Mock(spec=EvidenceRecord)
    adapter = Mock(spec=TargetAdapter)
    adapter.render.return_value = _RENDERING

    def read(*args: object) -> StoredAction:
        nonlocal now
        now = 130.0
        return scope.stored

    def write(*args: object) -> EvidenceRecord:
        nonlocal now
        now = 139.75
        return evidence

    def ingest(*args: object) -> None:
        nonlocal now
        ingest_times.append(now)
        now += 0.125
        raise OperationalError(None, None, psycopg.OperationalError())

    def sleep(delay: float) -> None:
        nonlocal now
        sleeps.append(delay)
        now += delay

    adapter.write.side_effect = write
    transaction = Mock(
        return_value=CommandResult(
            CommandOutcome.APPLIED, scope.state.sequence + 1, runtime_time=1000, value=True
        )
    )
    monkeypatch.setattr(Activities, "_read", read)
    monkeypatch.setattr(Activities, "_ingest", ingest)
    monkeypatch.setattr(activities, "run_command", transaction)
    monkeypatch.setattr(activities, "time", SimpleNamespace(sleep=sleep))

    request = SendInput(RunInput(_ACTION, _TOKEN, scope.state.sequence), "attempt")
    result = loads(_activities(lambda _: adapter, lambda: now).send(dumps(request)), ActivityResult)

    assert now == 140.0
    assert sleeps == [0.125]
    assert ingest_times == [139.75]
    assert result == ActivityResult(StepStatus.CURRENT, None, applied=True, command_committed=True)
    transaction.assert_called_once()
    adapter.write.assert_called_once()


def test_resend_step_result_omits_the_stored_operation_key(monkeypatch: pytest.MonkeyPatch) -> None:
    scope = _pending_scope()
    transition = apply(scope.state, RecordSendStarted(_TOKEN, "attempt"), scope.context)
    assert transition.event is not None, transition.code
    scope = replace(scope, state=transition.state)
    record = scope.state.attempts[0].record
    adapter = Mock(spec=TargetAdapter)
    adapter.render.return_value = _RENDERING

    def transact(
        sessions: object,
        tenant: str,
        action: str,
        chooser: CommandChooser[tuple[DispatchStep, str | None]],
        **kwargs: object,
    ) -> CommandResult[tuple[DispatchStep, str | None]]:
        command, value = chooser(scope)
        assert isinstance(command, RecordDispatchIntent)
        assert command.attempt.operation_key == record.operation_key
        return CommandResult(CommandOutcome.APPLIED, scope.state.sequence + 1, value=value)

    monkeypatch.setattr(activities, "_grant", lambda _: True)
    monkeypatch.setattr(activities, "run_command", transact)
    progress = RunProgress(observed=True, reconcile_due=True, after_send=True)
    request = StepInput(
        RunInput(_ACTION, _TOKEN, scope.state.sequence),
        progress,
        RunPolicy(resend_before_reconcile=True),
    )
    encoded = _activities(Mock(return_value=adapter)).step(dumps(request))
    assert record.operation_key not in encoded
    answer = loads(encoded, StepResult)
    assert answer.result.applied
    assert answer.step == DispatchStep(DispatchPlan(DecisionKind.RETRY_SAME_OPERATION_KEY))


@pytest.mark.parametrize(
    ("code", "status", "applied"),
    [
        (NoChangeCode.CLAIM_ALREADY_HELD, StepStatus.CURRENT, True),
        (RefusalCode.CLAIM_HELD_BY_OTHER_RUN, StepStatus.NOT_CLAIMED, False),
        (RefusalCode.LIFECYCLE_NOT_ALLOWED, StepStatus.NOT_CLAIMED, False),
    ],
)
def test_claim_maps_domain_result(
    code: NoChangeCode | RefusalCode,
    status: StepStatus,
    applied: bool,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    command = Mock(return_value=CommandResult(CommandOutcome.REFUSED, 4, refusal_code=code))
    monkeypatch.setattr(Activities, "_command", command)
    answer = _activities(Mock()).claim(dumps(RunInput(_ACTION, _TOKEN)))
    assert loads(answer, ActivityResult) == ActivityResult(status, 4, applied)


def test_claim_bounds_stale_retries(monkeypatch: pytest.MonkeyPatch) -> None:
    command = Mock(
        side_effect=[CommandResult(CommandOutcome.STALE, sequence) for sequence in range(1, 12)]
    )
    monkeypatch.setattr(Activities, "_command", command)
    with pytest.raises(ApplicationError) as error:
        _activities(Mock()).claim(dumps(RunInput(_ACTION, _TOKEN)))
    assert error.value.type == "ClaimContentionError"
    assert not error.value.non_retryable
    assert [call.args[0].sequence for call in command.call_args_list] == [None, *range(1, 11)]


@pytest.mark.parametrize("delta", [-51, -50, 50, 51])
def test_worker_clock_refuses_skew_in_either_direction(
    delta: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    factory = MagicMock()
    sessions = cast(sessionmaker[Session], factory)

    def db_clock(_: Session) -> int:
        return 100_000 + delta

    monkeypatch.setattr(worker, "database_time_ms", db_clock)
    if abs(delta) > 50:
        with pytest.raises(ClockSkewRefused):
            worker.check_clock(sessions, lambda: 100.0)
    else:
        worker.check_clock(sessions, lambda: 100.0)


def test_worker_registers_activities_with_thread_cancellation_disabled(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    worker_type = Mock()
    monkeypatch.setattr(worker, "Worker", worker_type)
    monkeypatch.setattr(worker, "check_clock", Mock())

    async def create() -> None:
        with ThreadPoolExecutor() as executor:
            worker.create_worker(
                Mock(),
                session_factory=Mock(),
                definitions=load_definitions(DEFINITIONS_FILE),
                adapter_factory=Mock(),
                activity_executor=executor,
            )

    asyncio.run(create())

    worker_type.assert_called_once()
    registered = worker_type.call_args.kwargs["activities"]
    assert registered
    for handler in registered:
        definition = activity._Definition.must_from_callable(handler)
        assert definition.no_thread_cancel_exception, definition.name


def test_workflow_loads_in_temporal_sandbox() -> None:
    async def prepare() -> None:
        definition = workflow._Definition.must_from_class(ActionWorkflow)
        SandboxedWorkflowRunner().prepare_workflow(definition)

    asyncio.run(prepare())
