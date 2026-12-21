"""Byte exchanges and deterministic write faults."""

from collections import deque
from collections.abc import Sequence
from enum import StrEnum
from itertools import count

from lab.simulator import wire as _wire
from lab.simulator.clock import ManualClock
from lab.simulator.schedule import Schedule
from lab.simulator.target import FakeDeviceTarget
from lab.simulator.truth import GroundTruth, TruthKind


class WriteFault(StrEnum):
    """Select the delivery behavior of one write exchange."""

    NONE = "NONE"
    LOSE_REQUEST = "LOSE_REQUEST"
    LOSE_RESPONSE = "LOSE_RESPONSE"
    DELAY_REQUEST = "DELAY_REQUEST"
    DUPLICATE_REQUEST = "DUPLICATE_REQUEST"
    FALSE_SUCCESS = "FALSE_SUCCESS"


class SimulatedTransport:
    """Advance the manual clock and deliver writes according to their faults."""

    def __init__(
        self,
        clock: ManualClock,
        truth: GroundTruth,
        target: FakeDeviceTarget,
        schedule: Schedule,
        faults: Sequence[WriteFault] = (),
        *,
        peer_endpoint: str = "lab.device",
        request_ms: int = 20,
        response_ms: int = 20,
        timeout_ms: int = 2000,
        late_arrival_ms: int = 3000,
    ) -> None:
        if (
            min(request_ms, response_ms) < 0
            or timeout_ms < request_ms + response_ms
            or late_arrival_ms < timeout_ms
        ):
            raise ValueError("Invalid transport durations")
        self._clock = clock
        self._truth = truth
        self._target = target
        self._schedule = schedule
        self._faults = deque(faults)
        self._false_success_used = False
        self._writes = count(1)
        self._peer_endpoint = peer_endpoint
        self._request_ms = request_ms
        self._response_ms = response_ms
        self._timeout_ms = timeout_ms
        self._late_arrival_ms = late_arrival_ms

    def _queue_fault(self, fault: WriteFault) -> None:
        """Append a fault after any remaining planned faults."""
        self._faults.append(fault)

    def send_write(self, credential: str, body: bytes) -> _wire.Delivered | _wire.TimedOut:
        """Consume one planned fault for this caller send."""
        started = self._clock.now
        fault = self._faults.popleft() if self._faults else WriteFault.NONE
        self._false_success_used |= fault is WriteFault.FALSE_SUCCESS
        write_number = next(self._writes)
        self._truth._append(started, TruthKind.WRITE_SENT, write_number)

        def deliver_late(at: int) -> None:
            self._target._handle_write(credential, body, write_number, at)

        if fault in (WriteFault.LOSE_REQUEST, WriteFault.DELAY_REQUEST):
            if fault is WriteFault.LOSE_REQUEST:
                self._truth._append(started, TruthKind.REQUEST_LOST, write_number)
            else:
                self._truth._append(started, TruthKind.REQUEST_DELAYED, write_number)
                self._schedule.add(started + self._late_arrival_ms, deliver_late)
            self._clock.advance(self._timeout_ms)
            return _wire.TimedOut(started, self._clock.now)

        if fault is WriteFault.DUPLICATE_REQUEST:
            replies: list[bytes] = []

            def deliver_first(at: int) -> None:
                replies.append(self._target._handle_write(credential, body, write_number, at))

            self._truth._append(started, TruthKind.REQUEST_DUPLICATED, write_number)
            self._schedule.add(started + self._request_ms, deliver_first)
            self._schedule.add(started + self._late_arrival_ms, deliver_late)
            self._clock.advance(self._request_ms)
            self._schedule.run_due(self._clock.now)
            (answer,) = replies
        else:
            self._clock.advance(self._request_ms)
            answer = self._target.handle_write(
                credential,
                body,
                write_number=write_number,
                false_success=fault is WriteFault.FALSE_SUCCESS,
            )
        if fault is WriteFault.LOSE_RESPONSE:
            self._truth._append(self._clock.now, TruthKind.RESPONSE_LOST, write_number)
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
