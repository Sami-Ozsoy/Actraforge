"""Send one device wire exchange using a fresh HTTP connection."""

import socket
from collections.abc import Callable
from dataclasses import dataclass, field

import httpx

from actraforge.application.ports import SendDeadline
from lab.simulator.clock import Clock
from lab.simulator.wire import Delivered, TimedOut, Transport


def _connection() -> httpx.BaseTransport:
    return httpx.HTTPTransport(retries=0, limits=httpx.Limits(max_keepalive_connections=0))


@dataclass(frozen=True, slots=True)
class HttpTransport(Transport):
    """Translate single HTTP exchanges into device wire results timed by the worker clock."""

    url: str
    clock: Clock
    max_transit_ms: int
    peer_endpoint: str
    deadline: SendDeadline | None = None
    connection_factory: Callable[[], httpx.BaseTransport] = field(default=_connection, repr=False)

    def send_write(self, credential: str, body: bytes) -> Delivered | TimedOut:
        """Send once, with both clocks inside the send deadline."""
        return self._exchange("/write", credential, body, self.deadline)

    def send_query(self, credential: str, body: bytes) -> Delivered | TimedOut:
        """Read once without a write deadline."""
        return self._exchange("/query", credential, body, None)

    def _exchange(
        self, path: str, credential: str, body: bytes, deadline: SendDeadline | None
    ) -> Delivered | TimedOut:
        started = self.clock.now
        url = httpx.URL(self.url + path)
        original_host = url.raw_host.decode("ascii")
        port = url.port if url.port is not None else (443 if url.scheme == "https" else 80)
        try:
            addresses = socket.getaddrinfo(original_host, port, type=socket.SOCK_STREAM)
        except OSError:
            return TimedOut(started, max(started, self.clock.now))
        if not addresses:
            return TimedOut(started, max(started, self.clock.now))
        if deadline is not None and deadline.passed():
            return TimedOut(started, max(started, self.clock.now))
        host = f"[{original_host}]" if ":" in original_host else original_host
        address = addresses[0][4][0]
        with httpx.Client(transport=self.connection_factory(), trust_env=False) as client:
            request = client.build_request(
                "POST",
                url.copy_with(host=address),
                content=body,
                headers={
                    "Host": f"{host}:{port}",
                    "X-Target-Credential": credential,
                    "Connection": "close",
                },
                extensions={"sni_hostname": original_host},
            )
            connect = 5.0
            if deadline is not None:
                # Sample again after preparing the client, just before handing it the request.
                connect = min(
                    deadline.monotonic_deadline - deadline.monotonic(),
                    (deadline.wall_deadline_ms - deadline.wall_ms()) / 1000,
                )
                if connect <= 0:
                    return TimedOut(started, max(started, self.clock.now))
            request.extensions["timeout"] = httpx.Timeout(
                connect=connect, pool=connect, write=self.max_transit_ms / 1000, read=10
            ).as_dict()
            try:
                response = client.send(request)
            except httpx.TransportError:
                return TimedOut(started, max(started, self.clock.now))
            arrived = self.clock.now
            if response.status_code != 200 or arrived < started:
                return TimedOut(started, max(started, arrived))
            return Delivered(response.content, started, arrived, self.peer_endpoint)
