"""Exercise the scheduled wire and target rules of SIMULATED_FAULTS sections 2 to 5."""

import json
from dataclasses import replace
from typing import cast

import pytest

from lab.simulator.schedule import Schedule
from lab.simulator.target import (
    BARE_FEATURES,
    FULL_FEATURES,
    QUEUE_FEATURES,
    DeviceFeatures,
    DeviceState,
)
from lab.simulator.transport import WriteFault
from lab.simulator.truth import TruthKind
from lab.simulator.wire import Delivered, TimedOut
from lab.simulator.world import SimulatedWorld
from lab_support import CREDENTIAL, DEVICE, TENANT


def _world(
    features: DeviceFeatures = QUEUE_FEATURES,
    *,
    start: int = 0,
    offset: int = 0,
    faults: tuple[WriteFault, ...] = (),
) -> SimulatedWorld:
    return SimulatedWorld(
        features,
        {CREDENTIAL: TENANT},
        (DeviceState(TENANT, DEVICE),),
        faults,
        start_ms=start,
        clock_offset_ms=offset,
        request_ms=0,
        response_ms=0,
    )


def _body(operation: str, **fields: object) -> bytes:
    return json.dumps({"operation": operation, "device": DEVICE, **fields}).encode()


def _answer(exchange: Delivered | TimedOut) -> dict[str, object]:
    assert isinstance(exchange, Delivered)
    return cast(dict[str, object], json.loads(exchange.body))


def _write(world: SimulatedWorld, **fields: object) -> dict[str, object]:
    return _answer(world.transport.send_write(CREDENTIAL, _body("reboot", **fields)))


def _status(world: SimulatedWorld, key: str) -> dict[str, object]:
    return _answer(
        world.transport.send_query(CREDENTIAL, _body("operation_status", operation_key=key))
    )


def _read(world: SimulatedWorld) -> dict[str, object]:
    return _answer(world.transport.send_query(CREDENTIAL, _body("read_state")))


def test_schedule_orders_ties_and_work_added_during_a_pass() -> None:
    schedule = Schedule()
    observed: list[tuple[int, str]] = []

    def first(due: int) -> None:
        observed.append((due, "first"))
        schedule.add(due, lambda at: observed.append((at, "added")))
        schedule.add(15, lambda at: observed.append((at, "later")))

    schedule.add(10, first)
    schedule.add(10, lambda at: observed.append((at, "second")))
    cancelled = schedule.add(12, lambda at: observed.append((at, "cancelled")))
    cancelled.cancel()
    schedule.run_due(20)
    assert observed == [(10, "first"), (10, "second"), (10, "added"), (15, "later")]
    assert schedule.next_due is None


def test_late_arrival_must_cover_timeout() -> None:
    with pytest.raises(ValueError, match="Invalid transport durations"):
        SimulatedWorld(BARE_FEATURES, {}, (), late_arrival_ms=1999)
    SimulatedWorld(BARE_FEATURES, {}, (), late_arrival_ms=2000)


def test_world_rejects_negative_start_time() -> None:
    with pytest.raises(ValueError, match="Start time must be nonnegative"):
        _world(start=-1)


def test_late_and_duplicated_reboots_keep_original_write_numbers_and_due_times() -> None:
    world = _world(BARE_FEATURES, faults=(WriteFault.DELAY_REQUEST,))
    world.queue_fault(WriteFault.DUPLICATE_REQUEST)
    body = _body("reboot")
    assert world.transport.send_write(CREDENTIAL, body) == TimedOut(0, 2000)
    assert world.target.real_state(DEVICE).boot_count == 0
    assert _answer(world.transport.send_write(CREDENTIAL, body)) == {"status": "accepted"}
    world.clock.advance(7000)
    entries = world.truth.snapshot()
    assert [(e.at, e.kind, e.write_number) for e in entries] == [
        (0, TruthKind.WRITE_SENT, 1),
        (0, TruthKind.REQUEST_DELAYED, 1),
        (2000, TruthKind.WRITE_SENT, 2),
        (2000, TruthKind.REQUEST_DUPLICATED, 2),
        (2000, TruthKind.WRITE_ACCEPTED, 2),
        (3000, TruthKind.WRITE_ACCEPTED, 1),
        (5000, TruthKind.WRITE_ACCEPTED, 2),
        (5000, TruthKind.EFFECT_APPLIED, 2),
        (6000, TruthKind.EFFECT_APPLIED, 1),
        (8000, TruthKind.EFFECT_APPLIED, 2),
    ]
    assert world.target.real_state(DEVICE).boot_count == 3
    assert world.clock.now == 9000


def test_late_request_is_indistinguishable_from_lost_request_until_delivery() -> None:
    delayed = _world(BARE_FEATURES, faults=(WriteFault.DELAY_REQUEST,))
    lost = _world(BARE_FEATURES, faults=(WriteFault.LOSE_REQUEST,))
    reboot = _body("reboot")
    assert (
        delayed.transport.send_write(CREDENTIAL, reboot)
        == lost.transport.send_write(CREDENTIAL, reboot)
        == TimedOut(0, 2000)
    )
    delayed.drain()
    lost.drain()
    assert (delayed.clock.now, delayed.target.real_state(DEVICE).boot_count) == (6000, 1)
    assert (lost.clock.now, lost.target.real_state(DEVICE).boot_count) == (2000, 0)


def test_late_arrival_uses_due_time_for_target_clock_after_runtime_jumps() -> None:
    world = _world(start=10000, offset=100, faults=(WriteFault.DELAY_REQUEST,))
    body = _body("reboot", operation_key="late", expires_at=13101)
    assert world.transport.send_write(CREDENTIAL, body) == TimedOut(10000, 12000)
    world.clock.advance(10000)
    assert _status(world, "late") == {"status": "applied", "operation_key": "late"}
    assert [(e.at, e.kind) for e in world.truth.snapshot()] == [
        (10000, TruthKind.WRITE_SENT),
        (10000, TruthKind.REQUEST_DELAYED),
        (13000, TruthKind.WRITE_ACCEPTED),
        (16000, TruthKind.EFFECT_APPLIED),
    ]


@pytest.mark.parametrize("offset", [-100, 100])
@pytest.mark.parametrize("delta", [-1, 0, 1])
def test_w_e_checks_strict_target_clock_boundary(offset: int, delta: int) -> None:
    world = _world(start=10000, offset=offset)
    world.clock.advance(12000 - offset + delta - world.clock.now)
    answer = _write(world, operation_key="deadline", expires_at=12000)
    if delta < 0:
        assert answer == {"status": "accepted"}
    else:
        assert answer == {"status": "rejected", "code": "EXPIRED"}
        assert _status(world, "deadline") == {
            "status": "never_executed",
            "operation_key": "deadline",
        }
    assert _status(world, "unseen") == {"status": "not_found"}


@pytest.mark.parametrize("offset", [-100, 100])
@pytest.mark.parametrize("end_delta", [-1, 0, 1])
def test_queued_deadline_drops_at_due_time_and_wins_ties(offset: int, end_delta: int) -> None:
    world = _world(start=10000, offset=offset)
    deadline = 12000 - offset
    end = deadline + end_delta
    world.schedule_offline(DEVICE, 10000, end)
    assert _write(world, operation_key="queued", expires_at=12000) == {"status": "queued"}
    assert _status(world, "queued") == {"status": "pending", "operation_key": "queued"}
    assert [entry.kind for entry in world.truth.snapshot()] == [
        TruthKind.WRITE_SENT,
        TruthKind.WRITE_ACCEPTED,
        TruthKind.COMMAND_QUEUED,
    ]
    world.drain()
    last = world.truth.snapshot()[-1]
    if end_delta < 0:
        assert (last.at, last.kind) == (end + 3000, TruthKind.EFFECT_APPLIED)
        assert _status(world, "queued")["status"] == "applied"
    else:
        assert (last.at, last.kind) == (deadline, TruthKind.COMMAND_EXPIRED)
        assert _status(world, "queued")["status"] == "never_executed"
        assert world.target.real_state(DEVICE).boot_count == 0


def test_offline_boundaries_and_reconnection_run_commands_in_acceptance_order() -> None:
    world = _world()
    world.schedule_offline(DEVICE, 10, 20)
    assert _write(world, operation_key="already-started", expires_at=15) == {"status": "accepted"}
    world.clock.advance(10)
    for key, mode in (("z", "eco"), ("a", "boost")):
        body = _body("update_config", operation_key=key, config={"mode": mode, "interval_s": 60})
        assert _answer(world.transport.send_write(CREDENTIAL, body)) == {"status": "queued"}
    world.clock.advance(9)
    assert world.target.real_state(DEVICE).version == 1
    world.clock.advance(1)
    assert _write(world, operation_key="online") == {"status": "accepted"}
    assert world.target.real_state(DEVICE).config.mode == "boost"
    assert [e.operation_key for e in world.truth.snapshot() if e.at == 20] == [
        "z",
        "a",
        None,
        "online",
    ]
    world.drain()
    assert world.target.real_state(DEVICE).boot_count == 2


def test_overlapping_invalid_and_unsupported_offline_periods_are_refused() -> None:
    world = _world(start=100)
    world.schedule_offline(DEVICE, 200, 300)
    world.schedule_offline(DEVICE, 300, 400)
    with pytest.raises(ValueError, match="overlap"):
        world.schedule_offline(DEVICE, 299, 301)
    for start, end in ((99, 100), (200, 200), (200, 199)):
        with pytest.raises(ValueError, match="Invalid offline period"):
            world.schedule_offline(DEVICE, start, end)
    with pytest.raises(ValueError, match="does not support"):
        world.schedule_offline("missing", 100, 200)
    with pytest.raises(ValueError, match="does not support"):
        _world(FULL_FEATURES).schedule_offline(DEVICE, 0, 10)


def test_abutting_periods_release_only_their_own_queues() -> None:
    world = _world(faults=(WriteFault.DELAY_REQUEST,))
    delayed = _body("update_config", config={"mode": "boost", "interval_s": 20})
    assert world.transport.send_write(CREDENTIAL, delayed) == TimedOut(0, 2000)
    world.schedule_offline(DEVICE, 2000, 3000)
    world.schedule_offline(DEVICE, 3000, 4000)
    first = _body("update_config", config={"mode": "eco", "interval_s": 10})
    assert _answer(world.transport.send_write(CREDENTIAL, first)) == {"status": "queued"}
    world.clock.advance(1000)
    assert world.target.real_state(DEVICE).config.mode == "eco"
    assert world.truth.snapshot()[-1].write_number == 2
    world.drain()
    assert world.target.real_state(DEVICE).config.mode == "boost"
    assert (world.truth.snapshot()[-1].at, world.truth.snapshot()[-1].write_number) == (4000, 1)


def test_never_executed_does_not_hide_a_pending_or_applied_request() -> None:
    world = _world(start=10000)
    world.schedule_offline(DEVICE, 10000, 12000)
    assert _write(world, operation_key="shared") == {"status": "queued"}
    assert _write(world, operation_key="shared", expires_at=10500) == {"status": "queued"}
    world.clock.advance(500)
    assert _status(world, "shared") == {"status": "pending", "operation_key": "shared"}
    world.drain()
    assert _write(world, operation_key="shared", expires_at=10500)["code"] == "EXPIRED"
    assert _status(world, "shared") == {"status": "applied", "operation_key": "shared"}
    assert world.target.real_state(DEVICE).boot_count == 1


def test_expiry_refusal_is_not_a_dedup_acceptance() -> None:
    world = _world(replace(FULL_FEATURES, command_expiry=True))
    assert _write(world, operation_key="key", expires_at=0)["code"] == "EXPIRED"
    assert _status(world, "key")["status"] == "never_executed"
    assert _write(world, operation_key="key", expires_at=10)["status"] == "accepted"
    assert _write(world, operation_key="key", expires_at=0)["code"] == "EXPIRED"
    assert _status(world, "key")["status"] == "pending"


def test_started_reboot_finishes_while_offline_after_its_deadline() -> None:
    world = _world()
    world.schedule_offline(DEVICE, 100, 4000)
    assert _write(world, expires_at=200)["status"] == "accepted"
    world.clock.advance(3000)
    assert world.target.real_state(DEVICE).boot_count == 1
    assert world.truth.snapshot()[-1].at == 3000


def test_snapshot_uses_initial_state_and_last_online_report_at_cutoff() -> None:
    world = _world(start=1000, offset=-50)
    assert (_read(world)["observed_at"], _read(world)["version"]) == (750, 1)
    assert _write(world)["status"] == "accepted"
    world.schedule_offline(DEVICE, 1100, 4500)
    world.clock.advance(299)
    assert _read(world)["observed_at"] == 1049
    world.clock.advance(1)
    assert _read(world)["observed_at"] == 1050
    world.clock.advance(3399)
    assert (_read(world)["observed_at"], _read(world)["boot_count"]) == (1050, 0)
    assert world.target.real_state(DEVICE).boot_count == 1
    world.clock.advance(1)
    assert (_read(world)["observed_at"], _read(world)["boot_count"]) == (4450, 1)


@pytest.mark.parametrize("fields", [{"expires_at": 0}, {"fence": 1}])
def test_w1_rejects_fields_unsupported_by_target_features(fields: dict[str, object]) -> None:
    assert _write(_world(BARE_FEATURES), **fields)["code"] == "BAD_REQUEST"


@pytest.mark.parametrize(
    "fields",
    [
        {"expires_at": True},
        {"expires_at": None},
        {"expires_at": 0.0},
        {"fence": False},
        {"fence": None},
        {"fence": 0},
        {"fence": 1.0},
    ],
)
def test_w1_rejects_invalid_expiry_and_fence_types(fields: dict[str, object]) -> None:
    world = _world(replace(QUEUE_FEATURES, fencing=True))
    assert _answer(world.transport.send_write("invalid", _body("reboot", **fields))) == {
        "status": "rejected",
        "code": "BAD_REQUEST",
    }


def test_w_f_precedes_expiry_and_keeps_highest_fence_seen_at_w_f() -> None:
    world = _world(replace(FULL_FEATURES, fencing=True, command_expiry=True))
    assert _write(world, operation_key="key", fence=3, expires_at=0)["code"] == "EXPIRED"
    assert _write(world, operation_key="key", fence=2, expires_at=0)["code"] == "STALE_FENCE"
    assert _write(world, operation_key="key")["code"] == "STALE_FENCE"
    assert _write(world, operation_key="key", fence=3)["status"] == "accepted"
    assert _write(world, operation_key="key", fence=4)["code"] == "KEY_CONFLICT"
    assert _write(world, operation_key="key", fence=3)["code"] == "STALE_FENCE"


@pytest.mark.parametrize("fencing", [False, True])
def test_late_stale_worker_is_refused_only_with_an_enforced_fence(fencing: bool) -> None:
    world = _world(replace(BARE_FEATURES, fencing=fencing), faults=(WriteFault.DELAY_REQUEST,))
    old_fields = {"fence": 1} if fencing else {}
    new_fields = {"fence": 2} if fencing else {}
    old = _body("update_config", config={"mode": "eco", "interval_s": 10}, **old_fields)
    new = _body("update_config", config={"mode": "boost", "interval_s": 20}, **new_fields)
    assert world.transport.send_write(CREDENTIAL, old) == TimedOut(0, 2000)
    assert _answer(world.transport.send_write(CREDENTIAL, new)) == {"status": "applied"}
    world.drain()
    assert world.target.real_state(DEVICE).config.mode == ("boost" if fencing else "eco")
    last = world.truth.snapshot()[-1]
    assert (last.at, last.write_number, last.detail) == (
        3000,
        1,
        "STALE_FENCE" if fencing else "device.config_updated",
    )


def test_false_success_obeys_checks_and_leaves_no_acceptance() -> None:
    world = _world(FULL_FEATURES, faults=(WriteFault.NONE,) + (WriteFault.FALSE_SUCCESS,) * 4)
    assert _write(world, operation_key="existing")["status"] == "accepted"
    assert _write(world, operation_key="existing")["status"] == "accepted"
    unsupported = _body("update_config", config={"mode": "eco", "interval_s": 3601})
    assert (
        _answer(world.transport.send_write(CREDENTIAL, unsupported))["code"] == "CONFIG_UNSUPPORTED"
    )
    assert _answer(world.transport.send_write("bad", _body("reboot")))["code"] == "UNAUTHORIZED"
    assert _write(world, operation_key="false")["status"] == "accepted"
    assert _status(world, "false") == {"status": "not_found"}
    assert world.truth.snapshot()[-1].kind is TruthKind.SUCCESS_WITHOUT_EFFECT
    assert _write(world, operation_key="false")["status"] == "accepted"
    world.drain()
    assert world.target.real_state(DEVICE).boot_count == 2
