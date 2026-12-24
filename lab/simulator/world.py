"""Construct the simulator and its test-only access to actual state."""

import json
from collections.abc import Iterable, Mapping, Sequence, Set
from dataclasses import asdict

from lab.simulator.clock import ManualClock
from lab.simulator.schedule import Schedule
from lab.simulator.target import DeviceFeatures, DeviceState, FakeDeviceTarget, TargetDefect
from lab.simulator.transport import SimulatedTransport, WriteFault
from lab.simulator.truth import GroundTruth


class SimulatedWorld:
    """Own the clock, history, target and transport of a single simulation."""

    def __init__(
        self,
        features: DeviceFeatures,
        credentials: Mapping[str, str],
        devices: Iterable[DeviceState],
        faults: Sequence[WriteFault] = (),
        *,
        reboot_duration_ms: int = 3000,
        peer_endpoint: str = "lab.device",
        request_ms: int = 20,
        response_ms: int = 20,
        timeout_ms: int = 2000,
        late_arrival_ms: int = 3000,
        start_ms: int = 0,
        clock_offset_ms: int = 0,
        defects: Set[TargetDefect] = frozenset(),
    ) -> None:
        if start_ms < 0:
            raise ValueError("Start time must be nonnegative")
        self.features = features
        self.defects = frozenset(defects)
        self.clock = ManualClock(start_ms)
        self._schedule = Schedule()
        self.truth = GroundTruth(lambda: self._schedule.run_due(self.clock.now))
        self.target = FakeDeviceTarget(
            self.clock,
            self.truth,
            self._schedule,
            features,
            credentials,
            devices,
            reboot_duration_ms,
            clock_offset_ms,
            self.defects,
        )
        self.transport = SimulatedTransport(
            self.clock,
            self.truth,
            self.target,
            self._schedule,
            faults,
            peer_endpoint=peer_endpoint,
            request_ms=request_ms,
            response_ms=response_ms,
            timeout_ms=timeout_ms,
            late_arrival_ms=late_arrival_ms,
        )

    def queue_fault(self, fault: WriteFault) -> None:
        """Append a fault for a future caller send."""
        self.transport._queue_fault(fault)

    @property
    def false_success_used(self) -> bool:
        """Report whether a write consumed a false success fault."""
        return self.transport._false_success_used

    @property
    def clock_offset_ms(self) -> int:
        """Report the target clock offset for truth checks."""
        return self.target._clock_offset_ms

    def schedule_offline(self, device_id: str, start: int, end: int) -> None:
        """Take a device offline for the specified interval."""
        self.target._schedule_offline(device_id, start, end)

    def drain(self) -> None:
        """Advance through all remaining events, including those they schedule."""
        while (due := self._schedule.next_due) is not None:
            self.clock.advance(max(0, due - self.clock.now))
            self._schedule.run_due(self.clock.now)

    def trace(self) -> bytes:
        """Encode the truth so far as deterministic format-1 JSON."""
        return json.dumps(
            {"format": 1, "truth": [asdict(entry) for entry in self.truth.snapshot()]},
            sort_keys=True,
            separators=(",", ":"),
        ).encode("utf-8")
