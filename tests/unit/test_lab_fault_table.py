"""Run the published week-five tables and check taxonomy coverage."""

import re
from dataclasses import dataclass, replace
from itertools import count
from pathlib import Path

import pytest

from actraforge.domain import (
    ActionDefinition,
    ActionKind,
    ActionResolution,
    Attribution,
    EvidenceKind,
    ReadSemantics,
    RetrySafety,
    TargetCapability,
    TenantBinding,
    definition_warnings,
    validate_definition,
    validate_profile,
)
from lab.adapters.device import DeviceAdapter
from lab.scenarios.definitions import DEFINITIONS, QUEUE_PROFILE, QUEUE_REBOOT, QUEUE_UPDATE
from lab.scenarios.driver import ActionDriver, DriverResult
from lab.simulator.target import QUEUE_FEATURES, DeviceConfig, DeviceState, TargetDefect
from lab.simulator.transport import WriteFault
from lab.simulator.truth import TruthKind
from lab.simulator.world import SimulatedWorld
from lab_support import (
    CREDENTIAL,
    DEVICE,
    TENANT,
    Scenario,
    assert_truth,
    run_scenario,
    scenario_payload,
)

CONTRACTS = Path(__file__).resolve().parents[2] / "docs" / "contracts"
ABSENT = "\N{EN DASH}"


@dataclass(frozen=True, slots=True)
class _Row:
    identifier: str
    definition: str
    scenario: Scenario
    faults: tuple[WriteFault, ...]
    retry: bool
    offline: tuple[int, int] | None
    late: int
    defects: frozenset[TargetDefect]
    resolution: ActionResolution
    attribution: Attribution
    sends: int
    effects: int
    oracle: str
    offset: int = 0


def _token(cell: str) -> str:
    if not (cell.startswith("`") and cell.endswith("`") and len(cell) > 2):
        raise ValueError(f"Expected a backticked cell, got {cell!r}")
    return cell[1:-1]


def _parse_table(source: str, prefix: str) -> tuple[_Row, ...]:
    rows = []
    for line in source.splitlines():
        if not line.startswith(f"| {prefix}-"):
            continue
        cells = [cell.strip() for cell in line.split("|")[1:-1]]
        identifier, definition, scenario, faults, retry, offline, late, *tail = cells
        defect, resolution, attribution, sends, effects, oracle = (
            tail if prefix == "B" else [ABSENT, *tail, "holds"]
        )
        _validate_oracle(oracle)
        rows.append(
            _Row(
                identifier,
                _token(definition),
                Scenario(_token(scenario)),
                ()
                if faults == ABSENT
                else tuple(WriteFault[_token(f.strip())] for f in faults.split(",")),
                {"no": False, "yes": True}[retry],
                None if offline == ABSENT else (0, int(offline)),
                3000 if late == ABSENT else int(late),
                frozenset() if defect == ABSENT else frozenset({TargetDefect[_token(defect)]}),
                ActionResolution[_token(resolution)],
                Attribution[_token(attribution)],
                int(sends),
                int(effects),
                oracle,
            )
        )
    return tuple(rows)


def _validate_oracle(oracle: str) -> None:
    if oracle != "holds" and not re.fullmatch(r"O-(?:[1-9]|10)", oracle):
        raise ValueError(f"Invalid oracle clause {oracle!r}")


def _parse_clock_table(source: str) -> tuple[_Row, ...]:
    rows = []
    for line in source.splitlines():
        if not line.startswith("| C-"):
            continue
        identifier, offset, resolution, attribution, sends, effects, oracle = (
            cell.strip() for cell in line.split("|")[1:-1]
        )
        _validate_oracle(oracle)
        rows.append(
            _Row(
                identifier,
                QUEUE_UPDATE.definition_id,
                Scenario.CHANGE,
                (),
                False,
                None,
                3000,
                frozenset(),
                ActionResolution[_token(resolution)],
                Attribution[_token(attribution)],
                int(sends),
                int(effects),
                oracle,
                int(offset),
            )
        )
    return tuple(rows)


_SOURCE = (CONTRACTS / "SIMULATED_FAULTS.md").read_text(encoding="utf-8")
_TABLES = _SOURCE.split("\n## 8. Expected results\n", 1)[1].split("\n## 9.", 1)[0]
WITHIN_DECLARATIONS = _parse_table(_TABLES, "F")
BROKEN_DECLARATIONS = _parse_table(_TABLES, "B")
CLOCK_OFFSETS = _parse_clock_table(_TABLES.split("\n### 8.3 Clock offset\n", 1)[1])


def test_week_five_tables_cover_every_published_row() -> None:
    assert [row.identifier for row in WITHIN_DECLARATIONS] == [f"F-{i:02}" for i in range(1, 18)]
    assert [row.identifier for row in BROKEN_DECLARATIONS] == [f"B-{i:02}" for i in range(1, 8)]
    assert [row.identifier for row in CLOCK_OFFSETS] == ["C-01", "C-02", "C-03"]


def test_queue_profile_and_definitions_match_section_7() -> None:
    profile = QUEUE_PROFILE
    assert validate_profile(profile) == ()
    assert profile.profile_id == "lab.device_queue"
    assert profile.version == 1
    assert profile.capabilities == {
        TargetCapability.OPERATION_STATUS_QUERY,
        TargetCapability.STATE_READ,
        TargetCapability.EFFECT_EVENTS,
        TargetCapability.COMMAND_EXPIRY,
    }
    assert profile.dedup_window_ms is QUEUE_FEATURES.dedup_window_ms is None
    assert profile.operation_key_echo
    assert profile.status_applied_means_effect
    assert (profile.max_clock_skew_ms, profile.max_transit_ms) == (100, 1000)
    hub, shadow = profile.sources
    assert (hub.source_id, shadow.source_id) == ("hub", "shadow")
    assert (hub.read_semantics, shadow.read_semantics) == (
        ReadSemantics.LIVE,
        ReadSemantics.SNAPSHOT,
    )
    assert hub.authoritative_for == {
        EvidenceKind.TARGET_RESPONSE,
        EvidenceKind.OPERATION_STATUS,
        EvidenceKind.EFFECT_EVENT,
    }
    assert shadow.authoritative_for == {EvidenceKind.STATE_READ}
    assert not hub.state_versioned
    assert shadow.state_versioned
    assert QUEUE_FEATURES.operation_records
    assert QUEUE_FEATURES.versioned_reads
    assert QUEUE_FEATURES.command_expiry
    assert QUEUE_FEATURES.offline_queue
    assert QUEUE_FEATURES.snapshot_lag_ms == 200
    assert not QUEUE_FEATURES.fencing
    for source in profile.sources:
        assert source.endpoint == "lab.device"
        assert not source.pushes
        assert source.tenant_binding is TenantBinding.CREDENTIAL
    for definition in (QUEUE_UPDATE, QUEUE_REBOOT):
        assert validate_definition(definition, profile) == ()
        assert definition_warnings(definition, profile) == ()
        assert definition.retry_safety is RetrySafety.RECONCILE_FIRST
        assert definition.attempt_budget == 2
        assert definition.command_expiry_ms == 4000
        assert not definition.definitive_rejection_codes
        update = definition.action_kind is ActionKind.STATE
        assert definition.write_bumps_state_version == update
        assert definition.applied_response_classes == ({"APPLIED"} if update else set())


@pytest.mark.parametrize(
    "row", WITHIN_DECLARATIONS + BROKEN_DECLARATIONS, ids=lambda row: row.identifier
)
def test_driver_matches_week_five_fault_table(row: _Row) -> None:
    definition = DEFINITIONS[row.definition]
    world, result, requested = run_scenario(
        definition,
        row.scenario,
        row.faults,
        row.retry,
        late_arrival_ms=row.late,
        offline=row.offline,
        defects=row.defects,
        max_polls=10,
    )
    _assert_row(row, definition, world, result, requested)


@pytest.mark.parametrize("row", CLOCK_OFFSETS, ids=lambda row: row.identifier)
def test_driver_matches_clock_offset_table(row: _Row) -> None:
    definition = replace(DEFINITIONS[row.definition], settle_ms=0)
    world, result, requested = run_scenario(
        definition,
        row.scenario,
        row.faults,
        row.retry,
        clock_offset_ms=row.offset,
        request_ms=5,
        response_ms=5,
        snapshot_lag_ms=100,
        max_polls=10,
    )
    _assert_row(row, definition, world, result, requested)


def _assert_row(
    row: _Row,
    definition: ActionDefinition,
    world: SimulatedWorld,
    result: DriverResult,
    requested: DeviceConfig | None,
) -> None:
    world.drain()
    trace = world.truth.snapshot()
    actual = (
        result.resolution,
        result.attribution,
        sum(entry.kind is TruthKind.WRITE_SENT for entry in trace),
        sum(entry.kind is TruthKind.EFFECT_APPLIED for entry in trace),
    )
    expected = (row.resolution, row.attribution, row.sends, row.effects)
    if actual != expected:
        windows = [(record.kind, record.observed, record.received_at) for record in result.evidence]
        pytest.fail(f"{actual} != {expected}\n{world.trace().decode()}\nEvidence: {windows}")
    if row.oracle == "holds":
        assert_truth(world, definition, result, requested)
    else:
        with pytest.raises(AssertionError, match=rf"^{row.oracle}: "):
            assert_truth(world, definition, result, requested)


def test_confirmed_state_polls_do_not_move_the_reference_point() -> None:
    world, result, requested = run_scenario(QUEUE_UPDATE, Scenario.CHANGE, (), False)
    assert result.resolution is ActionResolution.VERIFIED
    assert sum(record.kind is EvidenceKind.OPERATION_STATUS for record in result.evidence) == 1
    assert sum(record.kind is EvidenceKind.EFFECT_EVENT for record in result.evidence) == 1
    assert sum(record.kind is EvidenceKind.STATE_READ for record in result.evidence) >= 3
    assert_truth(world, QUEUE_UPDATE, result, requested)


def test_same_key_resend_carries_the_original_expiry_and_rendering() -> None:
    profile = replace(
        QUEUE_PROFILE,
        capabilities=QUEUE_PROFILE.capabilities | {TargetCapability.OPERATION_KEY_DEDUP},
        dedup_window_ms=600_000,
    )
    definition = replace(QUEUE_UPDATE, retry_safety=RetrySafety.IDEMPOTENT_WITH_KEY)
    world = SimulatedWorld(
        replace(QUEUE_FEATURES, dedup_window_ms=600_000),
        {CREDENTIAL: TENANT},
        (DeviceState(TENANT, DEVICE),),
        (WriteFault.LOSE_RESPONSE,),
        start_ms=10000,
    )
    adapter = DeviceAdapter(TENANT, CREDENTIAL, profile, world.transport, world.clock)
    requested = DeviceConfig("eco", 30)
    result = ActionDriver(adapter, count(1)).run(
        definition,
        scenario_payload(requested),
        retry_before_reconcile=True,
    )
    first, second = (attempt.record for attempt in result.state.attempts)
    assert first.intent_at < second.intent_at
    assert first.expires_at == second.expires_at == first.intent_at + 4000
    assert (first.operation_key, first.target_request_hash) == (
        second.operation_key,
        second.target_request_hash,
    )
    assert result.resolution is ActionResolution.VERIFIED
    assert_truth(world, definition, result, requested)


def test_taxonomy_covers_all_faults_and_references_existing_rows() -> None:
    source = (CONTRACTS / "FAILURE_TAXONOMY.md").read_text(encoding="utf-8")
    section = source.split("\n## 1.", 1)[1].split("\n## 2.", 1)[0]
    covered: set[str] = set()
    references: set[str] = set()
    for line in section.splitlines():
        if line.startswith("| TF-"):
            cells = line.split("|")
            covered.update(re.findall(r"`([A-Z_]+)`", cells[3]))
            references.update(re.findall(r"\b[SFBC]-\d{2}\b", cells[-2]))
    assert covered >= {fault.value for fault in WriteFault if fault is not WriteFault.NONE}
    assert covered >= {defect.value for defect in TargetDefect}
    week_four = (CONTRACTS / "SIMULATED_TARGET.md").read_text(encoding="utf-8")
    week_four_rows = set(re.findall(r"^\| (S-\d{2}) \|", week_four, flags=re.MULTILINE))
    assert references
    assert references <= week_four_rows | {
        row.identifier for row in WITHIN_DECLARATIONS + BROKEN_DECLARATIONS + CLOCK_OFFSETS
    }
