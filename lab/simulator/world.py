"""Construct the simulator and its test-only access to actual state."""

from collections.abc import Iterable, Mapping, Sequence

from lab.simulator.clock import ManualClock
from lab.simulator.target import DeviceFeatures, DeviceState, FakeDeviceTarget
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
    ) -> None:
        self.clock = ManualClock()
        self.truth = GroundTruth()
        self.target = FakeDeviceTarget(
            self.clock, self.truth, features, credentials, devices, reboot_duration_ms
        )
        self.transport = SimulatedTransport(
            self.clock,
            self.truth,
            self.target,
            faults,
            peer_endpoint=peer_endpoint,
            request_ms=request_ms,
            response_ms=response_ms,
            timeout_ms=timeout_ms,
        )

    def drain(self) -> None:
        """Complete all pending effects, advancing only as far as needed."""
        self.target._drain()
