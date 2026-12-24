"""Serve device bytes and lab controls on separate HTTP listeners."""

import json
import os
from collections.abc import Callable, Iterator
from contextlib import ExitStack, contextmanager, suppress
from dataclasses import asdict
from hmac import compare_digest
from http import HTTPStatus
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from threading import Event, Lock, Thread
from time import time_ns

from lab.simulator.target import DeviceConfig, DeviceFeatures, DeviceState
from lab.simulator.transport import WriteFault
from lab.simulator.wire import TimedOut
from lab.simulator.world import SimulatedWorld

CREDENTIAL_HEADER = "X-Target-Credential"
CONTROL_HEADER = "X-Control-Secret"
_MAX_BODY_BYTES = 1024 * 1024
_SUPPORTED_FAULTS = frozenset({WriteFault.NONE, WriteFault.LOSE_REQUEST, WriteFault.LOSE_RESPONSE})


def _wall_ms() -> int:
    return time_ns() // 1_000_000


class _Simulation:
    def __init__(self, control_secret: str, wall_ms: Callable[[], int]) -> None:
        if not control_secret:
            raise ValueError("The control secret must not be empty")
        self.secret = control_secret.encode("utf-8")
        self.wall_ms = wall_ms
        self.lock = Lock()
        self.world: SimulatedWorld | None = None
        self.device_ids: tuple[str, ...] = ()
        self.final_truth: bytes | None = None

    def advance(self) -> None:
        if self.world is not None and self.final_truth is None:
            self.world.clock.advance(max(0, self.wall_ms() - self.world.clock.now))
            self.world.truth.snapshot()  # Flush only events that are due at the new time.

    def create(self, body: bytes) -> None:
        data = json.loads(body)
        if not isinstance(data, dict) or data.keys() != {"features", "credentials", "devices"}:
            raise ValueError("Expected features, credentials and devices")
        credentials = data["credentials"]
        if not isinstance(credentials, dict) or any(
            not key or not isinstance(tenant, str) for key, tenant in credentials.items()
        ):
            raise ValueError("Expected a mapping of nonempty credentials to tenant ids")
        features = DeviceFeatures(**data["features"])
        if any(
            (value is not None and (type(value) is not int or value < 0))
            if name.endswith("_ms")
            else type(value) is not bool
            for name, value in asdict(features).items()
        ):
            raise ValueError("Invalid device features")
        if not isinstance(data["devices"], list):
            raise ValueError("Expected a list of devices")
        devices = tuple(_device_state(item) for item in data["devices"])
        self.world = SimulatedWorld(
            features,
            credentials,
            devices,
            request_ms=0,
            response_ms=0,
            timeout_ms=0,
            late_arrival_ms=0,
            start_ms=self.wall_ms(),
        )
        self.device_ids = tuple(device.device_id for device in devices)
        self.final_truth = None

    def finish(self, world: SimulatedWorld) -> bytes:
        if self.final_truth is None:
            world.drain()
            self.final_truth = json.dumps(
                {
                    "truth": [asdict(entry) for entry in world.truth.snapshot()],
                    "devices": [
                        asdict(world.target.real_state(device_id)) for device_id in self.device_ids
                    ],
                    "features": asdict(world.features),
                    "defects": sorted(world.defects),
                    "false_success_used": world.false_success_used,
                    "clock_offset_ms": world.clock_offset_ms,
                    "trace": world.trace().decode("utf-8"),
                }
            ).encode("utf-8")
        return self.final_truth


def _device_state(value: object) -> DeviceState:
    if not isinstance(value, dict):
        raise ValueError("Expected a device object")
    fields = value.copy()
    config = DeviceConfig(**fields.pop("config", {}))
    state = DeviceState(**fields, config=config)
    if (
        not isinstance(state.tenant_id, str)
        or not isinstance(state.device_id, str)
        or not isinstance(config.mode, str)
        or type(config.interval_s) is not int
        or type(state.version) is not int
        or type(state.boot_count) is not int
    ):
        raise ValueError("Invalid device state")
    return state


class _Listener(ThreadingHTTPServer):
    def __init__(
        self,
        address: tuple[str, int],
        handler: type[BaseHTTPRequestHandler],
        simulation: _Simulation,
    ) -> None:
        self.simulation = simulation
        super().__init__(address, handler)


# A missing reply closes the socket without sending even an HTTP status line.
type _Reply = tuple[HTTPStatus, bytes] | None


class _Handler(BaseHTTPRequestHandler):
    server: _Listener

    def do_GET(self) -> None:
        self._dispatch()

    def do_POST(self) -> None:
        self._dispatch()

    def _authorized(self, simulation: _Simulation) -> bool:
        return True

    def _dispatch(self) -> None:
        simulation = self.server.simulation
        authorized = self._authorized(simulation)
        body = b""
        body_error: HTTPStatus | None = None
        if authorized and self.command == "POST":
            try:
                length = int(self.headers.get("Content-Length", "0"))
                if length < 0:
                    raise ValueError("Negative Content-Length")
            except ValueError:
                body_error = HTTPStatus.BAD_REQUEST
            else:
                if length > _MAX_BODY_BYTES:
                    body_error = HTTPStatus.REQUEST_ENTITY_TOO_LARGE
                    self.close_connection = True
                else:
                    body = self.rfile.read(length)
                    if len(body) != length:
                        body_error = HTTPStatus.BAD_REQUEST

        if not authorized:
            reply: _Reply = (HTTPStatus.FORBIDDEN, b"")
        elif body_error is not None:
            reply = (body_error, b"")
        else:
            with simulation.lock:
                simulation.advance()
                reply = self._request(simulation, body)

        if reply is None:
            self.close_connection = True
            return
        status, response = reply
        self.send_response(status)
        self.send_header("Content-Length", str(len(response)))
        if status == HTTPStatus.METHOD_NOT_ALLOWED:
            self.send_header("Allow", "POST")
        if response:
            self.send_header("Content-Type", "application/json")
        self.end_headers()
        self.wfile.write(response)

    def _request(self, simulation: _Simulation, body: bytes) -> _Reply:
        raise NotImplementedError


class _WireHandler(_Handler):
    def _request(self, simulation: _Simulation, body: bytes) -> _Reply:
        if simulation.final_truth is not None:
            return None
        if self.command != "POST" or self.path not in {"/write", "/query"}:
            return HTTPStatus.NOT_FOUND, b""
        world = simulation.world
        if world is None:
            return HTTPStatus.CONFLICT, b""
        credential = self.headers.get(CREDENTIAL_HEADER, "")
        if self.path == "/write":
            exchange = world.transport.send_write(credential, body)
        else:
            exchange = world.transport.send_query(credential, body)
        if isinstance(exchange, TimedOut):
            return None
        return HTTPStatus.OK, exchange.body


class _ControlHandler(_Handler):
    def _authorized(self, simulation: _Simulation) -> bool:
        secret = self.headers.get(CONTROL_HEADER, "").encode("utf-8")
        return compare_digest(secret, simulation.secret)

    def _request(self, simulation: _Simulation, body: bytes) -> _Reply:
        world = simulation.world
        match self.command, self.path:
            case "POST", "/world":
                if world is not None and simulation.final_truth is None:
                    return HTTPStatus.CONFLICT, b""
                try:
                    simulation.create(body)
                except (TypeError, ValueError, RecursionError):
                    return HTTPStatus.BAD_REQUEST, b""
                return HTTPStatus.CREATED, b""
            case "POST", "/fault":
                try:
                    fault = WriteFault(json.loads(body)["fault"])
                except (KeyError, TypeError, ValueError, RecursionError):
                    return HTTPStatus.BAD_REQUEST, b""
                if fault not in _SUPPORTED_FAULTS:
                    return HTTPStatus.BAD_REQUEST, b""
                if world is None or simulation.final_truth is not None:
                    return HTTPStatus.CONFLICT, b""
                world.queue_fault(fault)
                return HTTPStatus.NO_CONTENT, b""
            case "POST", "/truth":
                if world is None:
                    return HTTPStatus.CONFLICT, b""
                return HTTPStatus.OK, simulation.finish(world)
            case "GET", "/truth":
                return HTTPStatus.METHOD_NOT_ALLOWED, b""
            case _:
                return HTTPStatus.NOT_FOUND, b""


@contextmanager
def serve(
    wire_port: int,
    control_port: int,
    control_secret: str,
    *,
    host: str = "127.0.0.1",
    wall_ms: Callable[[], int] = _wall_ms,
) -> Iterator[tuple[int, int]]:
    """Start both listeners and yield their bound wire and control ports."""
    simulation = _Simulation(control_secret, wall_ms)
    with ExitStack() as stack:
        wire = stack.enter_context(_Listener((host, wire_port), _WireHandler, simulation))
        control = stack.enter_context(_Listener((host, control_port), _ControlHandler, simulation))
        for listener in (wire, control):
            thread = Thread(target=listener.serve_forever)
            thread.start()
            stack.callback(thread.join)
            stack.callback(listener.shutdown)
        yield wire.server_port, control.server_port


def main() -> None:
    """Run the simulator process with environment-configured ports and secret."""
    with (
        suppress(KeyboardInterrupt),
        serve(
            int(os.environ["ACTRAFORGE_WIRE_PORT"]),
            int(os.environ["ACTRAFORGE_CONTROL_PORT"]),
            os.environ["ACTRAFORGE_CONTROL_SECRET"],
            host=os.environ.get("ACTRAFORGE_SIMULATOR_HOST", "0.0.0.0"),
        ),
    ):
        Event().wait()


if __name__ == "__main__":
    main()
