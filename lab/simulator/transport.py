"""Byte exchanges and deterministic write losses."""

from collections.abc import Sequence
from enum import StrEnum
from itertools import count

from lab.simulator import wire as _wire
from lab.simulator.clock import ManualClock
from lab.simulator.target import FakeDeviceTarget
from lab.simulator.truth import GroundTruth, TruthKind


class WriteFault(StrEnum):
    """Select the delivery behavior of one write exchange."""

    NONE = "NONE"
    LOSE_REQUEST = "LOSE_REQUEST"
    LOSE_RESPONSE = "LOSE_RESPONSE"


class SimulatedTransport:
    """Advance the manual clock and deliver each request at most once."""

    def __init__(
        self,
        clock: ManualClock,
        truth: GroundTruth,
        target: FakeDeviceTarget,
        faults: Sequence[WriteFault] = (),
        *,
        peer_endpoint: str = "lab.device",
        request_ms: int = 20,
        response_ms: int = 20,
        timeout_ms: int = 2000,
    ) -> None:
        if min(request_ms, response_ms) < 0 or timeout_ms < request_ms + response_ms:
            raise ValueError("Invalid transport durations")
        self._clock = clock
        self._truth = truth
        self._target = target
        self._faults = iter(tuple(faults))
        self._writes = count(1)
        self._peer_endpoint = peer_endpoint
        self._request_ms = request_ms
        self._response_ms = response_ms
        self._timeout_ms = timeout_ms

    def _record(self, kind: TruthKind, write_number: int) -> None:
        self._target._complete_due_reboots()
        self._truth._append(self._clock.now, kind, write_number)

    def send_write(self, credential: str, body: bytes) -> _wire.Delivered | _wire.TimedOut:
        """Consume one planned fault and make at most one target call."""
        started = self._clock.now
        fault = next(self._faults, WriteFault.NONE)
        write_number = next(self._writes)
        self._record(TruthKind.WRITE_SENT, write_number)
        if fault is WriteFault.LOSE_REQUEST:
            self._record(TruthKind.REQUEST_LOST, write_number)
            self._clock.advance(self._timeout_ms)
            return _wire.TimedOut(started, self._clock.now)
        self._clock.advance(self._request_ms)
        answer = self._target.handle_write(credential, body, write_number=write_number)
        if fault is WriteFault.LOSE_RESPONSE:
            self._record(TruthKind.RESPONSE_LOST, write_number)
            self._clock.advance(self._timeout_ms - self._request_ms)
            return _wire.TimedOut(started, self._clock.now)
        self._clock.advance(self._response_ms)
        return _wire.Delivered(answer, started, self._clock.now, self._peer_endpoint)

    def send_query(self, credential: str, body: bytes) -> _wire.Delivered:
        """Deliver a query without consuming a write fault."""
        started = self._clock.now
        self._clock.advance(self._request_ms)
        answer = self._target.handle_query(credential, body)
        self._clock.advance(self._response_ms)
        return _wire.Delivered(answer, started, self._clock.now, self._peer_endpoint)
