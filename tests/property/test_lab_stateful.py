"""Interleave real caller steps and simulated faults through the public lab API."""

from collections import Counter
from typing import ClassVar

import pytest
from hypothesis import Phase, seed, settings, target
from hypothesis import strategies as st
from hypothesis.stateful import (
    RuleBasedStateMachine,
    initialize,
    invariant,
    precondition,
    rule,
    run_state_machine_as_test,
)

from actraforge.domain import (
    ActionDefinition,
    ActionKind,
    ActionResolution,
    AttemptRecord,
    DecisionKind,
    EvidenceRecord,
    NoChangeCode,
    Principal,
    PrincipalKind,
    RecordDispatchIntent,
    RefusalCode,
    RequestCancellation,
    operation_expires_at,
    target_request_hash,
)
from actraforge.domain.recovery import (
    RecoveryContext,
    decide_after_attempt,
)
from lab.scenarios.definitions import (
    DEFINITIONS,
    FULL_PROFILE,
    FULL_UPDATE,
    QUEUE_PROFILE,
    QUEUE_UPDATE,
)
from lab.simulator.plan import DECLARED_FAULTS
from lab.simulator.target import TargetDefect
from lab.simulator.transport import WriteFault
from lab.simulator.truth import TruthKind
from lab_support import DEVICE, TENANT, Scenario, assert_truth, configure, scenario_payload

CASES = tuple(
    (definition, scenario)
    for definition in DEFINITIONS.values()
    for scenario in Scenario
    if (scenario is Scenario.REBOOT) == (definition.action_kind is ActionKind.EFFECT)
)
FAULT_MARKERS = {
    TruthKind.REQUEST_LOST: WriteFault.LOSE_REQUEST,
    TruthKind.RESPONSE_LOST: WriteFault.LOSE_RESPONSE,
    TruthKind.REQUEST_DELAYED: WriteFault.DELAY_REQUEST,
    TruthKind.REQUEST_DUPLICATED: WriteFault.DUPLICATE_REQUEST,
}


class FaultHarness(RuleBasedStateMachine):
    """Exercise one real action against a world without observing truth from caller steps."""

    # Exercise retries and offline queues often while keeping every case reachable.
    cases: ClassVar[tuple[tuple[ActionDefinition, Scenario], ...]] = CASES + tuple(
        (definition, scenario)
        for definition, scenario in CASES
        if scenario in (Scenario.CHANGE, Scenario.REBOOT)
        for _ in range(
            {QUEUE_PROFILE.profile_id: 12, FULL_PROFILE.profile_id: 6}.get(
                definition.target_profile.profile_id, 0
            )
        )
    )
    defects: ClassVar[frozenset[TargetDefect]] = frozenset()

    def setup_action(
        self,
        definition: ActionDefinition,
        scenario: Scenario,
        late: int = 3000,
        offset: int = 0,
    ) -> None:
        self.world, driver, self.requested = configure(
            definition,
            scenario,
            (),
            late_arrival_ms=late,
            clock_offset_ms=offset,
            defects=self.defects,
        )
        self.run = driver.start(definition, scenario_payload(self.requested))
        self.late, self.offset = late, offset
        self.faults: list[WriteFault] = []
        self.periods: list[tuple[int, int]] = []
        self.held: list[tuple[EvidenceRecord, ...]] = []
        self.ingested_held_evidence = False
        self.verified = False
        self.cancellation_enabled = True
        self.frozen_sends: int | None = None
        self.sealed: ActionResolution | None = None

    @initialize(data=st.data())
    def initialize_action(self, data: st.DataObject) -> None:
        case = data.draw(st.sampled_from(self.cases), label="definition and scenario")
        late = data.draw(st.integers(2000, 10000), label="late arrival")
        offset = data.draw(st.integers(-100, 100), label="clock offset")
        self.setup_action(*case, late, offset)
        self.cancellation_enabled = data.draw(
            st.sampled_from((False, False, False, True, True)), label="cancellation"
        )
        if data.draw(st.integers(0, 31), label="warm start") == 31:
            return
        # Give the scheduled delivery faults extra chances to reach a real send.
        fault = data.draw(
            st.sampled_from(
                (*DECLARED_FAULTS, WriteFault.DUPLICATE_REQUEST, WriteFault.DELAY_REQUEST)
            ),
            label="first write fault",
        )
        if fault is not WriteFault.NONE:
            self.queue_fault(fault)
        if (
            self.world.features.offline_queue
            and data.draw(st.integers(0, 3), label="initial offline") != 3
        ):
            length = data.draw(st.integers(1, 10000), label="offline length")
            self.start_offline(0, length)
        self.read_goal()
        self.record_evaluation()
        self.dispatch()

    @rule(fault=st.sampled_from(DECLARED_FAULTS))
    def queue_fault(self, fault: WriteFault) -> None:
        self.faults.append(fault)
        self.world.queue_fault(fault)

    @precondition(lambda self: self.world.features.offline_queue)
    @rule(delay=st.integers(0, 5000), length=st.integers(1, 10000))
    def start_offline(self, delay: int, length: int) -> None:
        previous_end = self.periods[-1][1] if self.periods else self.world.clock.now
        start = max(self.world.clock.now, previous_end) + delay
        self.periods.append((start, start + length))
        self.world.schedule_offline(DEVICE, start, start + length)

    @rule(milliseconds=st.integers(0, 10000))
    def advance(self, milliseconds: int) -> None:
        self.world.clock.advance(milliseconds)

    @rule()
    def read_goal(self) -> None:
        self.run.read_goal()

    @rule()
    def query_operations(self) -> None:
        self.run.ingest(self.run.query_operations())

    @rule(goal=st.booleans())
    def hold_query_evidence(self, goal: bool) -> None:
        records = self.run.query_goal() if goal else self.run.query_operations()
        if records:
            self.held.append(records)

    @precondition(lambda self: bool(self.held))
    @rule(last=st.booleans())
    def ingest_held_evidence(self, last: bool) -> None:
        self.run.ingest(self.held.pop(-1 if last else 0))
        self.ingested_held_evidence = True

    @rule()
    def record_evaluation(self) -> None:
        self.run.record_evaluation()

    @rule(
        wait=st.one_of(st.integers(0, 10000), st.sampled_from((0, 1000, 2500, 5000))),
        retry=st.sampled_from(("before", "after", "none")),
        observe_expiry=st.booleans(),
    )
    def reconciliation_round(self, wait: int, retry: str, observe_expiry: bool) -> None:
        if observe_expiry and self.run.state.attempts:
            expires = self.run.state.attempts[-1].record.expires_at
            if expires is not None:
                skew = self.run.adapter.profile.max_clock_skew_ms
                wait = max(0, expires + skew + self.run.definition.settle_ms - self.world.clock.now)
        self.world.clock.advance(wait)
        if retry == "before":
            self.run.dispatch()
            self.check_prefix()
        self.run.reconcile()
        if retry == "after":
            self.check_prefix()
            self.run.dispatch()

    @rule()
    def dispatch(self) -> None:
        self.run.dispatch()

    @rule()
    def seal(self) -> None:
        self.run.seal()

    @precondition(
        lambda self: self.cancellation_enabled and not self.run.state.cancellation_requested
    )
    @rule()
    def request_cancellation(self) -> None:
        self.run.transition(
            RequestCancellation(
                Principal(PrincipalKind.USER, "lab-user", TENANT, "lab-user", None)
            ),
            allowed=(
                RefusalCode.LIFECYCLE_NOT_ALLOWED,
                NoChangeCode.CANCELLATION_ALREADY_REQUESTED,
            ),
        )

    @precondition(
        lambda self: self.run.state.sealed is not None or self.run.state.cancellation_requested
    )
    @rule()
    def dispatch_intent_is_refused(self) -> None:
        run = self.run
        run.record_evaluation()
        axes = run.axes()
        recovery = decide_after_attempt(
            RecoveryContext(axes.history, axes.retry_safety, axes.idempotency_window)
        )
        now = self.world.clock.now
        if recovery.kind is DecisionKind.RETRY_SAME_OPERATION_KEY:
            previous = run.state.attempts[-1].record
            key, expires = previous.operation_key, previous.expires_at
        else:
            key = f"probe-operation-{next(run.ids)}"
            duration = run.definition.command_expiry_ms
            expires = operation_expires_at(now, duration) if duration is not None else None
        rendered = run.adapter.render(run.definition, run.resource, run.payload, key, expires)
        profile = run.adapter.profile
        attempt = AttemptRecord(
            attempt_id=f"probe-attempt-{next(run.ids)}",
            action_id=run.state.action_id,
            attempt_number=len(run.state.attempts) + 1,
            operation_key=key,
            intent_at=now,
            expires_at=expires,
            target_request_hash=target_request_hash(
                profile.adapter_id, profile.adapter_version, key, rendered
            ),
        )
        expected = (
            RefusalCode.LIFECYCLE_NOT_ALLOWED
            if run.state.sealed is not None
            else RefusalCode.CANCELLATION_REQUESTED
        )
        state = run.state
        result = run.transition(
            RecordDispatchIntent(run.token, attempt), allowed=tuple(RefusalCode)
        )
        assert result.code is expected
        assert result.event is None
        assert run.state is state

    def check_truth(self, *, partial: bool = False) -> ActionResolution:
        result = self.run.result()
        try:
            assert_truth(
                self.world,
                self.run.definition,
                result,
                self.requested,
                partial=partial,
            )
        except AssertionError as error:
            error.add_note(
                f"{self.run.definition.definition_id}, late={self.late}, offset={self.offset}, "
                f"faults={self.faults}, offline={self.periods}, defects={self.world.defects}"
            )
            error.add_note(self.world.trace().decode())
            raise
        return result.resolution

    def check_prefix(self) -> tuple[int, bool]:
        resolution = self.check_truth(partial=True)
        self.verified |= resolution is ActionResolution.VERIFIED
        trace = self.world.truth.snapshot()
        sends = sum(entry.kind is TruthKind.WRITE_SENT for entry in trace)
        if self.sealed is not None:
            assert self.run.state.sealed is resolution is self.sealed
        if self.frozen_sends is not None:
            assert sends == self.frozen_sends
        if self.run.state.sealed is not None or self.run.state.cancellation_requested:
            self.frozen_sends = sends
        self.sealed = self.run.state.sealed
        return sends, any(entry.kind is TruthKind.COMMAND_QUEUED for entry in trace)

    @invariant()
    def prefix_safety_and_immutable_seal(self) -> None:
        self.check_prefix()

    def teardown(self) -> None:
        self.check_truth()

    def guide_search(self) -> None:
        """Guide Hypothesis toward multiple sends and consumption of distinct faults."""
        trace = self.world.truth.snapshot()
        sends = sum(entry.kind is TruthKind.WRITE_SENT for entry in trace)
        target(min(sends, 2), label="wire sends")
        for name, reached in self.coverage().items():
            target(int(reached), label=name)

    def coverage(self) -> dict[str, bool]:
        """Measure outcomes and consumed faults once per completed run."""
        trace = self.world.truth.snapshot()
        sends = {entry.write_number for entry in trace if entry.kind is TruthKind.WRITE_SENT}
        used_faults = {
            FAULT_MARKERS[entry.kind]
            for entry in trace
            if entry.kind in FAULT_MARKERS and entry.write_number in sends
        }
        return {
            "write sent": bool(sends),
            "two sends": len(sends) >= 2,
            "queued command": any(entry.kind is TruthKind.COMMAND_QUEUED for entry in trace),
            **{fault.value: fault in used_faults for fault in FAULT_MARKERS.values()},
            "VERIFIED": self.verified,
            "held evidence ingested": self.ingested_held_evidence,
            "cancellation requested": self.run.state.cancellation_requested,
        }


def test_stateful_harness_ci_coverage() -> None:
    totals: Counter[str] = Counter()
    runs = 0
    cancellation_enabled_runs = 0

    @seed(0)
    class MeasuredHarness(FaultHarness):
        def teardown(self) -> None:
            super().teardown()
            nonlocal runs, cancellation_enabled_runs
            runs += 1
            cancellation_enabled_runs += self.cancellation_enabled
            totals.update(name for name, reached in self.coverage().items() if reached)

    @seed(1)
    class MeasuredRetryHarness(MeasuredHarness):
        def teardown(self) -> None:
            super().teardown()
            sends = sum(entry.kind is TruthKind.WRITE_SENT for entry in self.world.truth.snapshot())
            target(min(sends, 2), label="wire sends")

    ci = settings(settings.get_profile("ci"), derandomize=False, stateful_step_count=32)
    # Include independent generation and a sample guided toward the rarer second send.
    for harness, count, phases in (
        (MeasuredHarness, 160, (Phase.generate,)),
        (MeasuredRetryHarness, 110, (Phase.generate, Phase.target)),
    ):
        run_state_machine_as_test(
            harness, settings=settings(ci, max_examples=count, phases=phases), _min_steps=8
        )
    minimum = {
        "write sent": 80,
        "two sends": 10,
        "queued command": 10,
        **dict.fromkeys((fault.value for fault in FAULT_MARKERS.values()), 5),
        "VERIFIED": 20,
        "held evidence ingested": 10,
        "cancellation requested": 5,
    }
    shares = ", ".join(
        f"{name}: {totals[name]}/{runs} ({totals[name] / runs:.1%})" for name in minimum
    )
    print(f"CI coverage: {shares}")
    print(f"Cancellation enabled: {cancellation_enabled_runs}/{runs}")
    below = [name for name, required in minimum.items() if 100 * totals[name] < required * runs]
    assert not below, f"Below contractual coverage: {below}. {shares}"
    assert 2 * cancellation_enabled_runs < runs


def test_harness_reaches_queue_held_evidence_cancellation_and_two_sends() -> None:
    harness = FaultHarness()
    harness.setup_action(QUEUE_UPDATE, Scenario.CHANGE)
    harness.start_offline(0, 6000)
    harness.read_goal()
    harness.record_evaluation()
    harness.dispatch()
    assert harness.check_prefix() == (1, True)
    harness.hold_query_evidence(False)
    assert harness.held
    harness.advance(4500)
    harness.query_operations()
    harness.record_evaluation()
    harness.dispatch()
    assert harness.check_prefix() == (1, True)
    # The first status was before the C-4 arrival bound, even after expiry.
    harness.advance(500)
    harness.query_operations()
    harness.record_evaluation()
    harness.dispatch()
    assert harness.check_prefix() == (2, True)
    harness.request_cancellation()
    assert harness.run.state.cancellation_requested
    harness.dispatch_intent_is_refused()
    assert harness.check_prefix() == (2, True)
    harness.ingest_held_evidence(False)
    harness.record_evaluation()
    harness.dispatch()
    assert harness.check_prefix() == (2, True)
    harness.teardown()


def _search_declaration(
    definition: ActionDefinition, sample_seed: int, defect: TargetDefect | None = None
) -> bool:
    example = 0
    first_violation: int | None = None

    @seed(sample_seed)
    class DeclarationHarness(FaultHarness):
        cases = ((definition, Scenario.CHANGE),)
        defects = frozenset() if defect is None else frozenset({defect})

        def __init__(self) -> None:
            super().__init__()
            nonlocal example
            example += 1

        def check_truth(self, *, partial: bool = False) -> ActionResolution:
            try:
                return super().check_truth(partial=partial)
            except AssertionError:
                nonlocal first_violation
                if first_violation is None:
                    first_violation = example
                raise

        def teardown(self) -> None:
            super().teardown()
            self.guide_search()

    try:
        run_state_machine_as_test(
            DeclarationHarness,
            settings=settings(
                settings.get_profile("ci"),
                max_examples=600,
                stateful_step_count=32,
                derandomize=False,
                database=None,
                phases=(Phase.generate, Phase.target),
            ),
            _min_steps=8,
        )
    except AssertionError as violation:
        clauses = {
            TargetDefect.DEDUP_IGNORED: ("O-1: ",),
            TargetDefect.EXPIRY_IGNORED: ("O-1: ", "O-5: ", "O-8: "),
        }
        if defect is None or not str(violation).startswith(clauses[defect]):
            raise
        print(f"{defect}, seed {sample_seed}: example {first_violation}, {violation}")
        return True
    print(f"{defect or definition.definition_id}, seed {sample_seed}: no violation")
    return False


@pytest.mark.parametrize(
    ("defect", "definition"),
    [(TargetDefect.DEDUP_IGNORED, FULL_UPDATE), (TargetDefect.EXPIRY_IGNORED, QUEUE_UPDATE)],
    ids=["dedup-ignored", "expiry-ignored"],
)
def test_harness_finds_a_broken_declaration(
    defect: TargetDefect, definition: ActionDefinition
) -> None:
    missed = [
        sample_seed
        for sample_seed in range(6)
        if not _search_declaration(definition, sample_seed, defect)
    ]
    assert not missed, f"{defect}: no violation found in seeds {missed}"


@pytest.mark.parametrize("definition", [FULL_UPDATE, QUEUE_UPDATE], ids=["full", "queue"])
@pytest.mark.parametrize("sample_seed", [0, 1])
def test_harness_finds_no_violation_without_a_defect(
    definition: ActionDefinition, sample_seed: int
) -> None:
    assert not _search_declaration(definition, sample_seed)
