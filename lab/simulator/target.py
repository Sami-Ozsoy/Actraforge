"""Fake device protocol, state, and target-owned operation records."""

import json
from collections.abc import Iterable, Mapping, Set
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import cast

from lab.simulator.clock import ManualClock
from lab.simulator.schedule import Schedule, ScheduledEvent
from lab.simulator.truth import GroundTruth, TruthKind


@dataclass(frozen=True, slots=True)
class DeviceFeatures:
    """Select the device's optional behavior and query capabilities."""

    dedup_window_ms: int | None = None
    operation_records: bool = False
    versioned_reads: bool = False
    command_expiry: bool = False
    offline_queue: bool = False
    snapshot_lag_ms: int | None = None
    fencing: bool = False


FULL_FEATURES = DeviceFeatures(600_000, True, True)
BARE_FEATURES = DeviceFeatures()
QUEUE_FEATURES = DeviceFeatures(
    operation_records=True,
    versioned_reads=True,
    command_expiry=True,
    offline_queue=True,
    snapshot_lag_ms=200,
)


class TargetDefect(StrEnum):
    """Select target behavior that breaks a declaration."""

    DEDUP_IGNORED = "DEDUP_IGNORED"
    EXPIRY_IGNORED = "EXPIRY_IGNORED"
    STALE_READS = "STALE_READS"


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
    expires_at: int | None
    fence: int | None


@dataclass(eq=False, slots=True)
class _Acceptance:
    request: _Write
    accepted_at: int
    write_number: int
    tenant: str
    answer: str
    status: str = "pending"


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


def _parse_write(body: bytes, features: DeviceFeatures) -> _Write:
    request = _decode(body)
    op_name, device, key = _address(request)
    operation = _Operation(op_name)
    fields = {"operation", "device"}
    if key is not None:
        fields.add("operation_key")
    expires_at = request.get("expires_at")
    if "expires_at" in request:
        if not features.command_expiry or type(expires_at) is not int:
            raise ValueError("Invalid command deadline")
        fields.add("expires_at")
    fence = request.get("fence")
    if "fence" in request:
        if not features.fencing or type(fence) is not int or fence < 1:
            raise ValueError("Invalid fence")
        fields.add("fence")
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
    return _Write(
        operation, device, key, config, cast(int | None, expires_at), cast(int | None, fence)
    )


class FakeDeviceTarget:
    """Serve several tenant-owned devices, recording every actual effect."""

    def __init__(
        self,
        clock: ManualClock,
        truth: GroundTruth,
        schedule: Schedule,
        features: DeviceFeatures,
        credentials: Mapping[str, str],
        devices: Iterable[DeviceState],
        reboot_duration_ms: int,
        clock_offset_ms: int,
        defects: Set[TargetDefect],
    ) -> None:
        if reboot_duration_ms < 0:
            raise ValueError("Reboot duration must be nonnegative")
        if features.snapshot_lag_ms is not None and features.snapshot_lag_ms < 0:
            raise ValueError("Snapshot lag must be nonnegative")
        self._devices: dict[str, DeviceState] = {}
        for device in devices:
            if device.device_id in self._devices:
                raise ValueError(f"Duplicate device id: {device.device_id}")
            self._devices[device.device_id] = device
        self._clock = clock
        self._truth = truth
        self._schedule = schedule
        self._features = features
        self._credentials = dict(credentials)
        self._reboot_duration_ms = reboot_duration_ms
        self._clock_offset_ms = clock_offset_ms
        self._defects = frozenset(defects)
        self._history = {
            device_id: [(clock.now, device)] for device_id, device in self._devices.items()
        }
        self._offline: dict[str, list[tuple[int, int]]] = {}
        self._queued: dict[tuple[str, int], dict[_Acceptance, ScheduledEvent | None]] = {}
        self._fences: dict[str, int] = {}
        self._acceptances: dict[tuple[str, str], list[_Acceptance]] = {}
        self._expired_keys: set[tuple[str, str]] = set()
        self._effects: dict[tuple[str, str], list[_Effect]] = {}

    def real_state(self, device_id: str) -> DeviceState:
        """Read actual state for a test after handling due events."""
        self._schedule.run_due(self._clock.now)
        return self._devices[device_id]

    def _schedule_offline(self, device_id: str, start: int, end: int) -> None:
        if not self._features.offline_queue or device_id not in self._devices:
            raise ValueError("Device does not support offline periods")
        if type(start) is not int or type(end) is not int or not self._clock.now <= start < end:
            raise ValueError("Invalid offline period")
        periods = self._offline.setdefault(device_id, [])
        if any(start < old_end and old_start < end for old_start, old_end in periods):
            raise ValueError("Offline periods overlap")
        periods.append((start, end))
        self._schedule.add(end, lambda at: self._reconnect(device_id, at))

    def _offline_period(self, device_id: str, at: int) -> tuple[int, int] | None:
        return next(
            (period for period in self._offline.get(device_id, ()) if period[0] <= at < period[1]),
            None,
        )

    def _deadline(self, request: _Write) -> int | None:
        if request.expires_at is None or TargetDefect.EXPIRY_IGNORED in self._defects:
            return None
        return request.expires_at - self._clock_offset_ms

    def _queue(self, acceptance: _Acceptance, at: int, reconnect_at: int) -> None:
        queue = self._queued.setdefault((acceptance.request.device_id, reconnect_at), {})
        deadline = self._deadline(acceptance.request)

        def expire(due: int) -> None:
            del queue[acceptance]
            acceptance.status = "never_executed"
            self._record(
                due,
                TruthKind.COMMAND_EXPIRED,
                acceptance.write_number,
                acceptance.tenant,
                acceptance.request,
            )

        queue[acceptance] = self._schedule.add(deadline, expire) if deadline is not None else None
        self._record(
            at,
            TruthKind.COMMAND_QUEUED,
            acceptance.write_number,
            acceptance.tenant,
            acceptance.request,
        )

    def _reconnect(self, device_id: str, at: int) -> None:
        queue = self._queued.pop((device_id, at), {})
        for acceptance, expiry in tuple(queue.items()):
            deadline = self._deadline(acceptance.request)
            if deadline is not None and deadline <= at:
                # The expiry event owns the drop, including a tie with reconnection.
                continue
            del queue[acceptance]
            if expiry is not None:
                expiry.cancel()
            self._execute(acceptance, at)

    def _execute(self, acceptance: _Acceptance, at: int) -> None:
        if acceptance.request.config is not None:
            self._apply_effect(acceptance, at)
        else:
            self._schedule.add(
                at + self._reboot_duration_ms, lambda due: self._apply_effect(acceptance, due)
            )

    def _apply_effect(self, acceptance: _Acceptance, at: int) -> None:
        request = acceptance.request
        device = self._devices[request.device_id]
        if request.config is not None:
            device = replace(device, config=request.config, version=device.version + 1)
            effect_type = "device.config_updated"
        else:
            device = replace(device, boot_count=device.boot_count + 1)
            effect_type = "device.rebooted"
        self._devices[request.device_id] = device
        self._history[request.device_id].append((at, device))
        acceptance.status = "applied"
        if (key := request.operation_key) is not None and self._features.operation_records:
            self._effects.setdefault((acceptance.tenant, key), []).append(_Effect(key, effect_type))
        self._record(
            at,
            TruthKind.EFFECT_APPLIED,
            acceptance.write_number,
            acceptance.tenant,
            request,
            effect_type,
        )

    def _record(
        self,
        at: int,
        kind: TruthKind,
        write_number: int,
        tenant: str | None,
        request: _Write | None,
        detail: str | None = None,
    ) -> None:
        self._truth._append(
            at,
            kind,
            write_number,
            tenant_id=tenant,
            device_id=request.device_id if request else None,
            operation_key=request.operation_key if request else None,
            detail=detail,
        )

    def _refuse(
        self,
        at: int,
        write_number: int,
        code: str,
        tenant: str | None = None,
        request: _Write | None = None,
    ) -> bytes:
        self._record(at, TruthKind.WRITE_REFUSED, write_number, tenant, request, code)
        return _answer("rejected", code=code)

    def handle_write(
        self,
        credential: str,
        body: bytes,
        *,
        write_number: int,
        false_success: bool = False,
    ) -> bytes:
        """Flush due work and handle a write arriving at the runtime clock."""
        self._schedule.run_due(self._clock.now)
        return self._handle_write(credential, body, write_number, self._clock.now, false_success)

    def _handle_write(
        self,
        credential: str,
        body: bytes,
        write_number: int,
        at: int,
        false_success: bool = False,
    ) -> bytes:
        try:
            request = _parse_write(body, self._features)
        except (ValueError, RecursionError):
            return self._refuse(at, write_number, "BAD_REQUEST")
        tenant = self._credentials.get(credential)
        if tenant is None:
            return self._refuse(at, write_number, "UNAUTHORIZED", request=request)
        device = self._devices.get(request.device_id)
        if device is None or device.tenant_id != tenant:
            return self._refuse(at, write_number, "UNKNOWN_DEVICE", tenant, request)

        highest = self._fences.get(request.device_id)
        if highest is not None and (request.fence is None or request.fence < highest):
            return self._refuse(at, write_number, "STALE_FENCE", tenant, request)
        if request.fence is not None:
            self._fences[request.device_id] = request.fence

        key = request.operation_key
        index = (tenant, key) if key is not None else None
        deadline = self._deadline(request)
        if deadline is not None and not at < deadline:
            if index is not None and self._features.operation_records:
                self._expired_keys.add(index)
            return self._refuse(at, write_number, "EXPIRED", tenant, request)

        records = self._acceptances.get(index) if index is not None else None
        window = self._features.dedup_window_ms
        if window is not None and records and TargetDefect.DEDUP_IGNORED not in self._defects:
            previous = records[-1]
            if at < previous.accepted_at + window:
                if request != previous.request:
                    return self._refuse(at, write_number, "KEY_CONFLICT", tenant, request)
                self._record(at, TruthKind.DUPLICATE_SUPPRESSED, write_number, tenant, request)
                return _answer(previous.answer)
        if request.config is not None and not request.config._supported():
            return self._refuse(at, write_number, "CONFIG_UNSUPPORTED", tenant, request)

        status = "applied" if request.config is not None else "accepted"
        if false_success:
            self._record(at, TruthKind.SUCCESS_WITHOUT_EFFECT, write_number, tenant, request)
            return _answer(status)
        offline = self._offline_period(request.device_id, at)
        acceptance = _Acceptance(request, at, write_number, tenant, "queued" if offline else status)
        if index is not None and (window is not None or self._features.operation_records):
            self._acceptances.setdefault(index, []).append(acceptance)
        self._record(at, TruthKind.WRITE_ACCEPTED, write_number, tenant, request)
        if offline is not None:
            self._queue(acceptance, at, offline[1])
        else:
            self._execute(acceptance, at)
        return _answer(acceptance.answer)

    def _state_at(self, device_id: str, at: int) -> DeviceState:
        history = self._history[device_id]
        return next((state for instant, state in reversed(history) if instant <= at), history[0][1])

    def _read_state(self, device: DeviceState, at: int) -> bytes:
        timestamp = {}
        if (lag := self._features.snapshot_lag_ms) is not None:
            observed = at - lag
            offline = self._offline_period(device.device_id, observed)
            if offline is not None:
                observed = offline[0]
            device = self._state_at(device.device_id, observed)
            timestamp["observed_at"] = observed + self._clock_offset_ms
        elif TargetDefect.STALE_READS in self._defects:
            device = self._state_at(device.device_id, at - 5000)
        version = {"version": device.version} if self._features.versioned_reads else {}
        return _answer(
            "ok",
            config={"mode": device.config.mode, "interval_s": device.config.interval_s},
            boot_count=device.boot_count,
            **version,
            **timestamp,
        )

    def handle_query(self, credential: str, body: bytes) -> bytes:
        """Handle a scoped read using device state or target-owned records."""
        self._schedule.run_due(self._clock.now)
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
            return self._read_state(device, self._clock.now)
        if operation not in (_Operation.OPERATION_STATUS, _Operation.EFFECT_EVENTS):
            return _answer("rejected", code="UNSUPPORTED")
        if not self._features.operation_records:
            return _answer("rejected", code="UNSUPPORTED")
        if key is None or request.keys() != {"operation", "device", "operation_key"}:
            return _answer("rejected", code="BAD_REQUEST")
        index = (tenant, key)
        if operation == _Operation.OPERATION_STATUS:
            records = self._acceptances.get(index, ())
            status = next(
                (entry.status for entry in reversed(records) if entry.status != "never_executed"),
                None,
            )
            if status is not None:
                return _answer(status, operation_key=key)
            if records or index in self._expired_keys:
                return _answer("never_executed", operation_key=key)
            return _answer("not_found")
        return _answer(
            "ok",
            events=[
                {"operation_key": effect.operation_key, "effect_type": effect.effect_type}
                for effect in self._effects.get(index, ())
            ],
        )
