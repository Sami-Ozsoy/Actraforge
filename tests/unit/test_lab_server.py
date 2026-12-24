"""Check the HTTP simulator against the in-memory wire and independent truth oracle."""

import errno
import json
from collections.abc import Iterator
from contextlib import ExitStack
from dataclasses import asdict, dataclass, replace
from http.client import RemoteDisconnected
from io import BytesIO
from socket import socket
from unittest.mock import Mock
from urllib.error import HTTPError
from urllib.request import Request, urlopen

import pytest

from actraforge.domain import ResourceKey
from lab.adapters.device import DeviceAdapter
from lab.scenarios.definitions import FULL_UPDATE
from lab.server.__main__ import (
    CONTROL_HEADER,
    CREDENTIAL_HEADER,
    _ControlHandler,
    _Listener,
    _Simulation,
    serve,
)
from lab.simulator.target import (
    FULL_FEATURES,
    QUEUE_FEATURES,
    DeviceConfig,
    DeviceFeatures,
    DeviceState,
)
from lab.simulator.transport import WriteFault
from lab.simulator.truth import TruthKind
from lab.simulator.wire import Delivered
from lab.simulator.world import SimulatedWorld
from lab_support import (
    CREDENTIAL,
    DEVICE,
    TENANT,
    Scenario,
    TruthView,
    assert_truth_view,
    configure,
    run_scenario,
)

START = 1_800_000_000_000
SECRET = "lab-control-secret"
CONTROL = {CONTROL_HEADER: SECRET}
CREDENTIALS = {CREDENTIAL_HEADER: CREDENTIAL}
INITIAL = DeviceState(TENANT, DEVICE)
QUERY = {"operation": "read_state", "device": DEVICE}
REBOOT = {"operation": "reboot", "device": DEVICE, "operation_key": "reboot-1"}
UPDATE = {
    "operation": "update_config",
    "device": DEVICE,
    "config": {"mode": "eco", "interval_s": 30},
    "operation_key": "write-1",
}


@dataclass(slots=True)
class _Wall:
    now: int = START


@dataclass(frozen=True, slots=True)
class _Server:
    wire: int
    control: int
    wall: _Wall


@pytest.fixture
def server() -> Iterator[_Server]:
    wall = _Wall()
    with ExitStack() as stack:
        try:
            wire, control = stack.enter_context(serve(0, 0, SECRET, wall_ms=lambda: wall.now))
        except PermissionError as error:
            if error.errno not in {errno.EPERM, errno.EACCES}:
                raise
            pytest.skip(f"Local HTTP listeners unavailable: {error}")
        yield _Server(wire, control, wall)


def _request(
    port: int,
    path: str,
    body: object = None,
    *,
    headers: dict[str, str] | None = None,
    method: str | None = None,
) -> tuple[int, bytes]:
    raw = None if body is None else json.dumps(body).encode("utf-8")
    request = Request(f"http://127.0.0.1:{port}{path}", raw, headers or {}, method=method)
    try:
        with urlopen(request, timeout=3) as response:
            return response.status, response.read()
    except HTTPError as error:
        with error:
            return error.code, error.read()


def _settings(features: DeviceFeatures) -> dict[str, object]:
    return {
        "features": asdict(features),
        "credentials": {CREDENTIAL: TENANT},
        "devices": [asdict(INITIAL)],
    }


def _create(server: _Server, features: DeviceFeatures = FULL_FEATURES) -> None:
    assert _request(server.control, "/world", _settings(features), headers=CONTROL) == (201, b"")


def _truth(server: _Server) -> TruthView:
    status, body = _request(server.control, "/truth", headers=CONTROL, method="POST")
    assert status == 200
    return TruthView.from_json(body)


def test_control_requires_secret_on_every_route(server: _Server) -> None:
    settings = _settings(FULL_FEATURES)
    for headers in ({}, {CONTROL_HEADER: "wrong"}):
        assert _request(server.control, "/world", settings, headers=headers)[0] == 403
        assert _request(server.control, "/fault", {"fault": "NONE"}, headers=headers)[0] == 403
        assert _request(server.control, "/truth", headers=headers, method="POST")[0] == 403

    bad_settings = {"profile": "lab.device_full"}
    assert _request(server.control, "/world", bad_settings, headers=CONTROL)[0] == 400
    _create(server)
    assert _request(server.control, "/world", settings, headers=CONTROL)[0] == 409
    assert _request(server.wire, "/truth", headers=CONTROL, method="POST")[0] == 404
    assert _request(server.control, "/write", UPDATE, headers=CONTROL)[0] == 404
    assert not _truth(server).truth


def _truth_request(simulation: _Simulation, method: str, secret: str) -> bytes:
    listener = Mock(spec=_Listener)
    listener.simulation = simulation
    request = Mock(spec=socket)
    request.makefile.return_value = BytesIO(
        f"{method} /truth HTTP/1.0\r\n{CONTROL_HEADER}: {secret}\r\n\r\n".encode("ascii")
    )
    response = BytesIO()
    request.sendall.side_effect = response.write
    _ControlHandler(request, ("127.0.0.1", 0), listener)
    return response.getvalue()


def test_truth_get_is_refused_and_post_ends_the_world() -> None:
    simulation = _Simulation(SECRET, lambda: START)
    simulation.create(json.dumps(_settings(FULL_FEATURES)).encode("utf-8"))
    response = _truth_request(simulation, "GET", SECRET)
    assert response.startswith(b"HTTP/1.0 405 ")
    assert b"\r\nAllow: POST\r\n" in response
    assert simulation.final_truth is None
    assert _truth_request(simulation, "POST", SECRET).startswith(b"HTTP/1.0 200 ")
    assert simulation.final_truth is not None


def test_bad_secret_cannot_advance_the_world_clock_or_drain_due_events() -> None:
    wall = _Wall()
    simulation = _Simulation(SECRET, lambda: wall.now)
    simulation.create(json.dumps(_settings(FULL_FEATURES)).encode("utf-8"))
    world = simulation.world
    assert world is not None
    assert isinstance(
        world.transport.send_write(CREDENTIAL, json.dumps(REBOOT).encode("utf-8")), Delivered
    )
    before = world.trace()
    wall.now = START + 3000
    assert _truth_request(simulation, "POST", "wrong").startswith(b"HTTP/1.0 403 ")
    assert world.clock.now == START
    assert world.trace() == before
    assert simulation.final_truth is None


def test_wire_matches_transport_bytes_and_truth_is_an_oracle_input(server: _Server) -> None:
    _create(server)
    _, result, requested = run_scenario(FULL_UPDATE, Scenario.CHANGE, (), False)
    (attempt,) = result.state.attempts
    write = {**UPDATE, "operation_key": attempt.record.operation_key}
    world = SimulatedWorld(
        FULL_FEATURES,
        {CREDENTIAL: TENANT},
        (INITIAL,),
        start_ms=START,
        request_ms=0,
        response_ms=0,
        timeout_ms=0,
        late_arrival_ms=0,
    )
    expected_write = world.transport.send_write(CREDENTIAL, json.dumps(write).encode("utf-8"))
    expected_query = world.transport.send_query(CREDENTIAL, json.dumps(QUERY).encode("utf-8"))
    assert isinstance(expected_write, Delivered)
    assert _request(server.wire, "/write", write, headers=CREDENTIALS) == (200, expected_write.body)
    assert _request(server.wire, "/query", QUERY, headers=CREDENTIALS) == (200, expected_query.body)
    view = _truth(server)
    assert view == TruthView.from_world(world)
    assert_truth_view(view, FULL_UPDATE, result, requested)
    for route, body in (("/write", write), ("/query", QUERY)):
        with pytest.raises(RemoteDisconnected):
            _request(server.wire, route, body, headers=CREDENTIALS)
    assert _truth(server) == view
    _create(server)
    assert not _truth(server).truth


@pytest.mark.parametrize("fault", list(WriteFault))
def test_control_only_queues_supported_faults(server: _Server, fault: WriteFault) -> None:
    _create(server)
    supported = fault in (WriteFault.NONE, WriteFault.LOSE_REQUEST, WriteFault.LOSE_RESPONSE)
    assert _request(server.control, "/fault", {"fault": fault}, headers=CONTROL)[0] == (
        204 if supported else 400
    )
    if not supported or fault is WriteFault.NONE:
        assert _request(server.wire, "/write", UPDATE, headers=CREDENTIALS)[0] == 200
        return
    with pytest.raises(RemoteDisconnected):
        _request(server.wire, "/write", REBOOT, headers=CREDENTIALS)
    view = _truth(server)
    if fault is WriteFault.LOSE_REQUEST:
        assert [entry.kind for entry in view.truth] == [
            TruthKind.WRITE_SENT,
            TruthKind.REQUEST_LOST,
        ]
        assert view.devices == (INITIAL,)
    else:
        assert [entry.kind for entry in view.truth] == [
            TruthKind.WRITE_SENT,
            TruthKind.WRITE_ACCEPTED,
            TruthKind.RESPONSE_LOST,
            TruthKind.EFFECT_APPLIED,
        ]
        assert view.devices == (replace(INITIAL, boot_count=1),)
        assert view.truth[-1].at == START + 3000
    assert {entry.write_number for entry in view.truth} == {1}


@pytest.mark.parametrize("headers", [{}, {CREDENTIAL_HEADER: "agent-token"}])
def test_w2_refuses_unauthorized_writes_without_acceptance_or_effect(
    server: _Server, headers: dict[str, str]
) -> None:
    _create(server)
    status, body = _request(server.wire, "/write", UPDATE, headers=headers)
    assert status == 200
    assert json.loads(body) == {"status": "rejected", "code": "UNAUTHORIZED"}
    view = _truth(server)
    assert [entry.kind for entry in view.truth] == [TruthKind.WRITE_SENT, TruthKind.WRITE_REFUSED]
    assert view.truth[-1].detail == "UNAUTHORIZED"
    assert view.devices == (INITIAL,)


def test_clock_advances_to_wall_time_drains_due_events_and_never_moves_back(
    server: _Server,
) -> None:
    _create(server, replace(FULL_FEATURES, snapshot_lag_ms=0))
    assert _request(server.wire, "/write", REBOOT, headers=CREDENTIALS)[0] == 200
    for instant, observed, boots in (
        (START + 2999, START + 2999, 0),
        (START + 3000, START + 3000, 1),
        (START - 100, START + 3000, 1),
    ):
        server.wall.now = instant
        status, body = _request(server.wire, "/query", QUERY, headers=CREDENTIALS)
        assert status == 200
        answer = json.loads(body)
        assert (answer["observed_at"], answer["boot_count"]) == (observed, boots)
    view = _truth(server)
    assert [entry.at for entry in view.truth] == [START, START, START + 3000]


def test_adapter_accepts_read_only_clock_and_injected_evidence_ids() -> None:
    _, driver, _ = configure(FULL_UPDATE, Scenario.CHANGE, ())
    resource = ResourceKey(TENANT, "device", DEVICE)
    adapter = DeviceAdapter(
        driver.adapter.tenant_id,
        driver.adapter.credential,
        driver.adapter.profile,
        driver.adapter.transport,
        _Wall(0),
        evidence_ids=iter(("custom-1", "custom-2")),
    )
    first = adapter.read_state(resource, "action-1")
    second = adapter.read_state(resource, "action-2")
    assert [record.evidence_id for record in (*first, *second)] == ["custom-1", "custom-2"]
    default = driver.adapter.read_state(resource, "action-1")
    assert [record.evidence_id for record in default] == ["evidence-1"]
    replacement = replace(driver.adapter).read_state(resource, "action-2")
    assert [record.evidence_id for record in replacement] == ["evidence-1"]


def test_truth_view_json_round_trip_preserves_the_oracle_input() -> None:
    world, result, requested = run_scenario(FULL_UPDATE, Scenario.CHANGE, (), False)
    world.drain()
    view = TruthView.from_world(world)
    decoded = TruthView.from_json(json.dumps(asdict(view)))
    assert decoded == view
    assert_truth_view(decoded, FULL_UPDATE, result, requested)
    assert requested == DeviceConfig("eco", 30)


def test_world_accepts_queue_features() -> None:
    simulation = _Simulation(SECRET, lambda: START)
    simulation.create(json.dumps(_settings(QUEUE_FEATURES)).encode())
    assert simulation.world is not None
    assert simulation.world.features == QUEUE_FEATURES


@pytest.mark.parametrize("name", ["snapshot_lag_ms", "dedup_window_ms"])
def test_world_refuses_negative_feature_times(name: str) -> None:
    simulation = _Simulation(SECRET, lambda: START)
    settings = _settings(DeviceFeatures())
    settings["features"] = asdict(DeviceFeatures()) | {name: -1}
    with pytest.raises(ValueError, match="Invalid device features"):
        simulation.create(json.dumps(settings).encode())
    assert simulation.world is None


def test_body_over_one_mib_is_refused_without_reading_it() -> None:
    class HeadersOnly(BytesIO):
        def read(self, size: int | None = -1, /) -> bytes:
            pytest.fail(f"Unexpected body read of {size} bytes")

    simulation = _Simulation(SECRET, lambda: START)
    listener = Mock(spec=_Listener, simulation=simulation)
    request = Mock(spec=socket)
    headers = (
        f"POST /world HTTP/1.0\r\n{CONTROL_HEADER}: {SECRET}\r\nContent-Length: 1048577\r\n\r\n"
    )
    request.makefile.return_value = HeadersOnly(headers.encode("ascii"))
    response = BytesIO()
    request.sendall.side_effect = response.write
    _ControlHandler(request, ("127.0.0.1", 0), listener)
    assert response.getvalue().startswith(b"HTTP/1.0 413 ")
    assert simulation.world is None
