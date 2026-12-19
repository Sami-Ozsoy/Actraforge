"""Fake device protocol, state, and target-owned operation records."""

import json
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from heapq import heappop, heappush
from itertools import count
from typing import cast

from lab.simulator.clock import ManualClock
from lab.simulator.truth import GroundTruth, TruthKind


@dataclass(frozen=True, slots=True)
class DeviceFeatures:
    """Select the device's optional deduplication, queries and read versions."""

    dedup_window_ms: int | None = None
    operation_records: bool = False
    versioned_reads: bool = False


FULL_FEATURES = DeviceFeatures(600_000, True, True)
BARE_FEATURES = DeviceFeatures()


@dataclass(frozen=True, slots=True)
class DeviceConfig:
    """Hold a complete device configuration."""

    mode: str = "normal"
    interval_s: int = 60

    def _supported(self) -> bool:
        return self.mode in ("eco", "normal", "boost") and 1 <= self.interval_s <= 3600


@dataclass(frozen=True, slots=True)
class DeviceState:
    """Hold a device's actual state, including counters hidden by bare reads."""

    tenant_id: str
    device_id: str
    config: DeviceConfig = DeviceConfig()
    version: int = 1
    boot_count: int = 0


class _Operation(StrEnum):
    UPDATE_CONFIG = "update_config"
    REBOOT = "reboot"
    READ_STATE = "read_state"
    OPERATION_STATUS = "operation_status"
    EFFECT_EVENTS = "effect_events"


@dataclass(frozen=True, slots=True)
class _Write:
    operation: _Operation
    device_id: str
    operation_key: str | None
    config: DeviceConfig | None


@dataclass(frozen=True, slots=True)
class _Acceptance:
    request: _Write
    accepted_at: int
    applied: bool


@dataclass(frozen=True, slots=True)
class _Effect:
    operation_key: str
    effect_type: str


def _unique_object(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for name, value in pairs:
        if name in result:
            raise ValueError("Duplicate JSON member")
        result[name] = value
    return result


def _invalid_constant(token: str) -> None:
    raise ValueError(f"Invalid JSON constant {token}")


def _decode(body: bytes) -> dict[str, object]:
    value: object = json.loads(
        body.decode("utf-8"), object_pairs_hook=_unique_object, parse_constant=_invalid_constant
    )
    if not isinstance(value, dict):
        raise ValueError("Expected a JSON object")
    return cast(dict[str, object], value)


def _answer(status: str, **fields: object) -> bytes:
    return json.dumps({"status": status, **fields}, separators=(",", ":")).encode("utf-8")


def _address(request: dict[str, object]) -> tuple[str, str, str | None]:
    operation = request.get("operation")
    device = request.get("device")
    key = request.get("operation_key")
    if (
        not isinstance(operation, str)
        or not isinstance(device, str)
        or not device
        or ("operation_key" in request and (not isinstance(key, str) or not key))
    ):
        raise ValueError("Invalid request address")
    return operation, device, key if isinstance(key, str) else None


def _parse_write(body: bytes) -> _Write:
    request = _decode(body)
    op_name, device, key = _address(request)
    operation = _Operation(op_name)
    fields = {"operation", "device"}
    if key is not None:
        fields.add("operation_key")
    config = None
    if operation is _Operation.UPDATE_CONFIG:
        fields.add("config")
        raw = request.get("config")
        if not isinstance(raw, dict) or raw.keys() != {"mode", "interval_s"}:
            raise ValueError("Expected a complete configuration")
        config_fields = cast(dict[str, object], raw)
        mode, interval = config_fields["mode"], config_fields["interval_s"]
        if not isinstance(mode, str) or type(interval) is not int:
            raise ValueError("Invalid configuration field types")
        config = DeviceConfig(mode, interval)
    if operation not in (_Operation.REBOOT, _Operation.UPDATE_CONFIG) or request.keys() != fields:
        raise ValueError("Invalid write fields")
    return _Write(operation, device, key, config)


class FakeDeviceTarget:
    """Serve several tenant-owned devices, recording every actual effect."""

    def __init__(
        self,
        clock: ManualClock,
        truth: GroundTruth,
        features: DeviceFeatures,
        credentials: Mapping[str, str],
        devices: Iterable[DeviceState],
        reboot_duration_ms: int = 3000,
    ) -> None:
        if reboot_duration_ms < 0:
            raise ValueError("Reboot duration must be nonnegative")
        self._devices: dict[str, DeviceState] = {}
        for device in devices:
            if device.device_id in self._devices:
                raise ValueError(f"Duplicate device id: {device.device_id}")
            self._devices[device.device_id] = device
        self._clock = clock
        self._truth = truth
        self._features = features
        self._credentials = dict(credentials)
        self._reboot_duration_ms = reboot_duration_ms
        self._acceptances: dict[tuple[str, str], _Acceptance] = {}
        self._effects: dict[tuple[str, str], list[_Effect]] = {}
        self._reboots: list[tuple[int, int, int, _Acceptance]] = []
        self._reboot_order = count()
        self._truth._flush_due = self._complete_due_reboots

    def real_state(self, device_id: str) -> DeviceState:
        """Read actual state for a test after completing due reboots."""
        self._complete_due_reboots()
        return self._devices[device_id]

    def _drain(self) -> None:
        if self._reboots:
            last_due = max(due for due, _, _, _ in self._reboots)
            self._clock.advance(max(0, last_due - self._clock.now))
            self._complete_due_reboots()

    def _complete_due_reboots(self) -> None:
        while self._reboots and self._reboots[0][0] <= self._clock.now:
            due, _, write_number, acceptance = heappop(self._reboots)
            request = acceptance.request
            device = self._devices[request.device_id]
            self._devices[request.device_id] = replace(device, boot_count=device.boot_count + 1)
            if (key := request.operation_key) is not None and self._features.operation_records:
                index = (device.tenant_id, key)
                if self._acceptances[index] is acceptance:
                    self._acceptances[index] = replace(acceptance, applied=True)
            self._record_effect(due, write_number, device.tenant_id, request, "device.rebooted")

    def _record_effect(
        self, at: int, write_number: int, tenant: str, request: _Write, effect_type: str
    ) -> None:
        if (key := request.operation_key) is not None and self._features.operation_records:
            self._effects.setdefault((tenant, key), []).append(_Effect(key, effect_type))
        self._truth._append(
            at,
            TruthKind.EFFECT_APPLIED,
            write_number,
            tenant_id=tenant,
            device_id=request.device_id,
            operation_key=request.operation_key,
            detail=effect_type,
        )

    def _refuse(
        self, write_number: int, code: str, tenant: str | None = None, request: _Write | None = None
    ) -> bytes:
        self._truth._append(
            self._clock.now,
            TruthKind.WRITE_REFUSED,
            write_number,
            tenant_id=tenant,
            device_id=request.device_id if request else None,
            operation_key=request.operation_key if request else None,
            detail=code,
        )
        return _answer("rejected", code=code)

    def handle_write(self, credential: str, body: bytes, *, write_number: int) -> bytes:
        """Handle one write with the ordered checks W-1 through W-6."""
        self._complete_due_reboots()
        try:
            request = _parse_write(body)
        except (ValueError, RecursionError):
            return self._refuse(write_number, "BAD_REQUEST")
        tenant = self._credentials.get(credential)
        if tenant is None:
            return self._refuse(write_number, "UNAUTHORIZED", request=request)
        device = self._devices.get(request.device_id)
        if device is None or device.tenant_id != tenant:
            return self._refuse(write_number, "UNKNOWN_DEVICE", tenant, request)

        instant = self._clock.now
        key = request.operation_key
        index = (tenant, key) if key is not None else None
        previous = self._acceptances.get(index) if index is not None else None
        window = self._features.dedup_window_ms
        status = "applied" if request.config is not None else "accepted"
        if window is not None and previous is not None and instant < previous.accepted_at + window:
            if request != previous.request:
                return self._refuse(write_number, "KEY_CONFLICT", tenant, request)
            self._truth._append(
                instant,
                TruthKind.DUPLICATE_SUPPRESSED,
                write_number,
                tenant_id=tenant,
                device_id=request.device_id,
                operation_key=key,
            )
            return _answer(status)
        if request.config is not None and not request.config._supported():
            return self._refuse(write_number, "CONFIG_UNSUPPORTED", tenant, request)

        acceptance = _Acceptance(request, instant, request.config is not None)
        if index is not None and (window is not None or self._features.operation_records):
            self._acceptances[index] = acceptance
        self._truth._append(
            instant,
            TruthKind.WRITE_ACCEPTED,
            write_number,
            tenant_id=tenant,
            device_id=request.device_id,
            operation_key=key,
        )
        if request.config is not None:
            self._devices[request.device_id] = replace(
                device, config=request.config, version=device.version + 1
            )
            self._record_effect(instant, write_number, tenant, request, "device.config_updated")
        else:
            due = instant + self._reboot_duration_ms
            heappush(self._reboots, (due, next(self._reboot_order), write_number, acceptance))
        return _answer(status)

    def handle_query(self, credential: str, body: bytes) -> bytes:
        """Handle a scoped read using device state or target-owned records."""
        self._complete_due_reboots()
        try:
            request = _decode(body)
            operation, device_id, key = _address(request)
        except (ValueError, RecursionError):
            return _answer("rejected", code="BAD_REQUEST")
        tenant = self._credentials.get(credential)
        if tenant is None:
            return _answer("rejected", code="UNAUTHORIZED")
        device = self._devices.get(device_id)
        if device is None or device.tenant_id != tenant:
            return _answer("rejected", code="UNKNOWN_DEVICE")

        if operation == _Operation.READ_STATE:
            if request.keys() != {"operation", "device"}:
                return _answer("rejected", code="BAD_REQUEST")
            version = {"version": device.version} if self._features.versioned_reads else {}
            return _answer(
                "ok",
                config={"mode": device.config.mode, "interval_s": device.config.interval_s},
                boot_count=device.boot_count,
                **version,
            )
        if operation not in (_Operation.OPERATION_STATUS, _Operation.EFFECT_EVENTS):
            return _answer("rejected", code="UNSUPPORTED")
        if not self._features.operation_records:
            return _answer("rejected", code="UNSUPPORTED")
        if key is None or request.keys() != {"operation", "device", "operation_key"}:
            return _answer("rejected", code="BAD_REQUEST")
        index = (tenant, key)
        if operation == _Operation.OPERATION_STATUS:
            record = self._acceptances.get(index)
            if record is None:
                return _answer("not_found")
            return _answer(
                "applied" if record.applied else "pending",
                operation_key=record.request.operation_key,
            )
        return _answer(
            "ok",
            events=[
                {"operation_key": effect.operation_key, "effect_type": effect.effect_type}
                for effect in self._effects.get(index, ())
            ],
        )
