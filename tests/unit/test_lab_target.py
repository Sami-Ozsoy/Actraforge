"""Check target device rules and independent truth at the wire boundary."""

import json
from typing import cast

import pytest

from lab.simulator.target import BARE_FEATURES, FULL_FEATURES, DeviceConfig, DeviceState
from lab.simulator.transport import WriteFault
from lab.simulator.truth import TruthKind
from lab.simulator.wire import Delivered, TimedOut
from lab.simulator.world import SimulatedWorld


def _world(*, full: bool = True, faults: tuple[WriteFault, ...] = ()) -> SimulatedWorld:
    return SimulatedWorld(
        FULL_FEATURES if full else BARE_FEATURES,
        {"a": "tenant-a", "b": "tenant-b"},
        (
            DeviceState("tenant-a", "Device"),
            DeviceState("tenant-a", "Spare"),
            DeviceState("tenant-b", "Foreign"),
        ),
        faults,
    )


def _request(operation: str, device: str = "Device", **fields: object) -> bytes:
    return json.dumps({"operation": operation, "device": device, **fields}).encode()


def _config(
    interval_s: object = 60,
    *,
    key: str | None = "key",
    device: str = "Device",
    mode: str = "normal",
) -> bytes:
    fields = {"operation_key": key} if key is not None else {}
    return _request(
        "update_config", device, config={"mode": mode, "interval_s": interval_s}, **fields
    )


def _response(exchange: Delivered | TimedOut) -> dict[str, object]:
    assert isinstance(exchange, Delivered)
    return cast(dict[str, object], json.loads(exchange.body))


def test_target_refuses_duplicate_case_sensitive_ids_across_tenants() -> None:
    with pytest.raises(ValueError, match="Duplicate device id: Device"):
        SimulatedWorld(
            FULL_FEATURES,
            {"a": "tenant-a", "b": "tenant-b"},
            iter((DeviceState("tenant-a", "Device"), DeviceState("tenant-b", "Device"))),
        )

    world = SimulatedWorld(
        FULL_FEATURES,
        {"a": "tenant-a", "b": "tenant-b"},
        (DeviceState("tenant-a", "Device"), DeviceState("tenant-b", "device")),
    )
    assert world.target.real_state("Device").tenant_id == "tenant-a"
    assert world.target.real_state("device").tenant_id == "tenant-b"


def test_timeout_must_cover_request_and_response() -> None:
    args = (FULL_FEATURES, {"a": "tenant-a"}, (DeviceState("tenant-a", "Device"),))
    with pytest.raises(ValueError, match="Invalid transport durations"):
        SimulatedWorld(*args, request_ms=10, response_ms=30, timeout_ms=39)
    world = SimulatedWorld(*args, request_ms=10, response_ms=30, timeout_ms=40)
    assert world.transport.send_query("a", _request("read_state")).arrived_at == 40


@pytest.mark.parametrize(("advance", "final_time"), [(0, 3060), (4000, 4080)])
def test_drain_finishes_all_pending_effects_in_due_order(advance: int, final_time: int) -> None:
    world = _world(full=False)
    world.drain()
    assert world.clock.now == 0
    for _ in range(2):
        world.transport.send_write("a", _request("reboot"))
    assert world.target.real_state("Device").boot_count == 0
    world.clock.advance(advance)
    world.drain()
    assert world.clock.now == final_time
    assert world.target.real_state("Device").boot_count == 2
    trace = world.truth.snapshot()
    assert [(entry.at, entry.write_number) for entry in trace[-2:]] == [(3020, 1), (3060, 2)]
    world.drain()
    assert world.clock.now == final_time
    assert world.truth.snapshot() == trace


@pytest.mark.parametrize(
    "body",
    [
        b"\xff",
        b"[1]",
        b'{"operation":"update_config","device":"Device"}',
        b'{"operation":"reboot","device":"Device","config":{}}',
        b'{"operation":"reboot","device":"Device","operation_key":null}',
        b'{"operation":"reboot","device":"Device","device":"Spare"}',
        b'{"operation":"update_config","device":"Device","config":{"mode":"eco","interval_s":NaN}}',
        _config(True),
        _config(60.0),
    ],
)
def test_w1_bad_request_precedes_credential_checks(body: bytes) -> None:
    world = _world()
    assert _response(world.transport.send_write("invalid", body)) == {
        "status": "rejected",
        "code": "BAD_REQUEST",
    }
    assert world.truth.snapshot()[-1].kind is TruthKind.WRITE_REFUSED


def test_w2_to_w6_check_order_and_rejected_keys_are_not_retained() -> None:
    world = _world()
    write = world.transport.send_write
    assert _response(write("invalid", _config(3601, device="absent")))["code"] == "UNAUTHORIZED"
    assert _response(write("a", _config())) == {"status": "applied"}
    foreign = _response(write("a", _config(3601, device="Foreign")))
    absent = _response(write("a", _config(3601, device="absent")))
    assert foreign == absent == {"status": "rejected", "code": "UNKNOWN_DEVICE"}
    assert _response(write("a", _config(device="device"))) == absent
    assert _response(write("a", _config(3601)))["code"] == "KEY_CONFLICT"
    assert _response(write("a", _config(device="Spare")))["code"] == "KEY_CONFLICT"
    assert _response(write("a", _config(3601, key="new")))["code"] == "CONFIG_UNSUPPORTED"
    assert _response(write("a", _config(key="new"))) == {"status": "applied"}
    assert _response(write("b", _config(device="Foreign"))) == {"status": "applied"}
    assert world.target.real_state("Device").version == 3
    assert world.target.real_state("Foreign").version == 2
    assert world.target.real_state("Spare").version == 1


@pytest.mark.parametrize(("elapsed", "effects"), [(599_999, 1), (600_000, 2), (600_001, 2)])
def test_dedup_window_starts_at_first_acceptance(elapsed: int, effects: int) -> None:
    world = _world()
    first = world.transport.send_write("a", _config())
    world.clock.advance(elapsed - 40)
    second = world.transport.send_write("a", _config())
    assert _response(first) == _response(second) == {"status": "applied"}
    assert world.target.real_state("Device").version == effects + 1
    trace = world.truth.snapshot()
    assert sum(entry.kind is TruthKind.EFFECT_APPLIED for entry in trace) == effects
    assert sum(entry.kind is TruthKind.DUPLICATE_SUPPRESSED for entry in trace) == 2 - effects
    assert _response(
        world.transport.send_query("a", _request("effect_events", operation_key="key"))
    ) == {
        "status": "ok",
        "events": [{"operation_key": "key", "effect_type": "device.config_updated"}] * effects,
    }


@pytest.mark.parametrize(("full", "key"), [(True, None), (False, None), (False, "key")])
def test_writes_without_dedup_apply_even_when_values_are_equal(full: bool, key: str | None) -> None:
    world = _world(full=full)
    for _ in range(2):
        assert _response(world.transport.send_write("a", _config(key=key))) == {"status": "applied"}
    assert world.target.real_state("Device") == DeviceState("tenant-a", "Device", version=3)


@pytest.mark.parametrize("full", [True, False])
def test_query_security_and_optional_features(full: bool) -> None:
    world = _world(full=full)
    query = world.transport.send_query
    for operation, args in (
        ("read_state", {}),
        ("operation_status", {"operation_key": "key"}),
        ("effect_events", {"operation_key": "key"}),
    ):
        assert _response(query("invalid", _request(operation, **args)))["code"] == "UNAUTHORIZED"
        assert _response(query("a", _request(operation, "Foreign", **args))) == {
            "status": "rejected",
            "code": "UNKNOWN_DEVICE",
        }
        assert (
            _response(query("a", _request(operation, "absent", **args)))["code"] == "UNKNOWN_DEVICE"
        )
    read = _response(query("a", _request("read_state")))
    expected: dict[str, object] = {
        "status": "ok",
        "config": {"mode": "normal", "interval_s": 60},
        "boot_count": 0,
    }
    if full:
        expected["version"] = 1
    assert read == expected
    assert _response(query("a", _request("unsupported_operation"))) == {
        "status": "rejected",
        "code": "UNSUPPORTED",
    }
    status = _response(query("a", _request("operation_status", operation_key="key")))
    events = _response(query("a", _request("effect_events", operation_key="key")))
    unsupported = {"status": "rejected", "code": "UNSUPPORTED"}
    assert status == ({"status": "not_found"} if full else unsupported)
    assert events == ({"status": "ok", "events": []} if full else unsupported)


def test_reboot_records_pending_then_applied_and_never_bumps_version() -> None:
    world = _world()
    request = _request("reboot", operation_key="key")
    status = _request("operation_status", operation_key="key")
    assert _response(world.transport.send_write("a", request)) == {"status": "accepted"}
    assert _response(world.transport.send_query("a", status)) == {
        "status": "pending",
        "operation_key": "key",
    }
    assert _response(world.transport.send_write("a", request)) == {"status": "accepted"}
    world.clock.advance(3019 - world.clock.now)
    assert world.target.real_state("Device").boot_count == 0
    before = world.truth.snapshot()
    world.clock.advance(1)
    after = world.truth.snapshot()
    effect = after[-1]
    assert after[:-1] == before
    assert (effect.at, effect.kind, effect.write_number, effect.operation_key, effect.detail) == (
        3020,
        TruthKind.EFFECT_APPLIED,
        1,
        "key",
        "device.rebooted",
    )
    assert _response(world.transport.send_query("a", status)) == {
        "status": "applied",
        "operation_key": "key",
    }
    assert _response(world.transport.send_write("a", request)) == {"status": "accepted"}
    world.clock.advance(3000)
    assert world.target.real_state("Device") == DeviceState(
        "tenant-a", "Device", version=1, boot_count=1
    )
    assert len(before) + 1 < len(world.truth.snapshot())
    assert before[-1].at < effect.at


def test_reboots_at_same_due_time_finish_in_acceptance_order_before_transport_entry() -> None:
    world = SimulatedWorld(
        FULL_FEATURES,
        {"credential": "tenant"},
        (DeviceState("tenant", "Device"),),
        request_ms=0,
        response_ms=0,
        reboot_duration_ms=10,
    )
    for key in ("second-alphabetically", "first-alphabetically"):
        world.transport.send_write("credential", _request("reboot", operation_key=key))
    world.clock.advance(20)
    world.transport.send_write("credential", _config(mode="eco"))
    trace = world.truth.snapshot()
    assert [(entry.at, entry.kind, entry.operation_key) for entry in trace[4:7]] == [
        (10, TruthKind.EFFECT_APPLIED, "second-alphabetically"),
        (10, TruthKind.EFFECT_APPLIED, "first-alphabetically"),
        (20, TruthKind.WRITE_SENT, None),
    ]
    assert [entry.write_number for entry in trace[4:7]] == [1, 2, 3]
    assert world.target.real_state("Device").config == DeviceConfig("eco", 60)
    assert [entry.sequence for entry in trace] == list(range(1, len(trace) + 1))


def test_operation_status_describes_latest_acceptance_across_dedup_windows() -> None:
    world = _world()
    world.transport.send_write("a", _config())
    world.clock.advance(600_000)
    world.transport.send_write("a", _request("reboot", operation_key="key"))
    query = world.transport.send_query
    assert _response(query("a", _request("operation_status", operation_key="key"))) == {
        "status": "pending",
        "operation_key": "key",
    }
    assert _response(query("b", _request("operation_status", "Foreign", operation_key="key"))) == {
        "status": "not_found"
    }
    world.clock.advance(3000)
    assert _response(query("a", _request("effect_events", operation_key="key")))["events"] == [
        {"operation_key": "key", "effect_type": "device.config_updated"},
        {"operation_key": "key", "effect_type": "device.rebooted"},
    ]


@pytest.mark.parametrize(
    ("fault", "expected_kinds"),
    [
        (
            WriteFault.NONE,
            (TruthKind.WRITE_SENT, TruthKind.WRITE_ACCEPTED, TruthKind.EFFECT_APPLIED),
        ),
        (WriteFault.LOSE_REQUEST, (TruthKind.WRITE_SENT, TruthKind.REQUEST_LOST)),
        (
            WriteFault.LOSE_RESPONSE,
            (
                TruthKind.WRITE_SENT,
                TruthKind.WRITE_ACCEPTED,
                TruthKind.EFFECT_APPLIED,
                TruthKind.RESPONSE_LOST,
            ),
        ),
    ],
)
def test_transport_timing_and_one_fault_per_write(
    fault: WriteFault, expected_kinds: tuple[TruthKind, ...]
) -> None:
    world = _world(faults=(fault,))
    assert world.transport.send_query("a", _request("read_state")).arrived_at == 40
    first = world.transport.send_write("a", _config())
    if fault is WriteFault.NONE:
        assert isinstance(first, Delivered)
        assert (first.started_at, first.arrived_at) == (40, 80)
    else:
        assert first == TimedOut(40, 2040)
    trace = world.truth.snapshot()
    assert tuple(entry.kind for entry in trace) == expected_kinds
    assert {entry.write_number for entry in trace} == {1}
    assert [entry.at for entry in trace if entry.kind is TruthKind.EFFECT_APPLIED] == (
        [] if fault is WriteFault.LOSE_REQUEST else [60]
    )
    assert _response(world.transport.send_write("a", _config(key="next"))) == {"status": "applied"}
    assert [entry.write_number for entry in world.truth.snapshot()[len(trace) :]] == [2, 2, 2]


@pytest.mark.parametrize(
    ("mode", "interval", "status"),
    [
        ("eco", 1, "applied"),
        ("normal", 3600, "applied"),
        ("boost", 30, "applied"),
        ("Eco", 30, "rejected"),
        ("eco", 0, "rejected"),
        ("eco", 3601, "rejected"),
    ],
)
def test_w5_enforces_supported_configuration_values(mode: str, interval: int, status: str) -> None:
    world = _world()
    answer = _response(world.transport.send_write("a", _config(interval, mode=mode)))
    assert answer == (
        {"status": "applied"}
        if status == "applied"
        else {"status": "rejected", "code": "CONFIG_UNSUPPORTED"}
    )
