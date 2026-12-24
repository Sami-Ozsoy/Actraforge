"""Run an admitted lab action using the public domain state machine."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass
from typing import assert_never

from actraforge.domain import (
    SEND_ABORT_REFUSALS,
    AbortSendStep,
    ActionAxes,
    ActionDefinition,
    ActionKind,
    ActionResolution,
    ActionState,
    AttemptOutcome,
    AttemptRecord,
    Attribution,
    CanonicalValue,
    Claim,
    Command,
    DispatchPlan,
    DispatchStep,
    EvaluateStep,
    EventType,
    EvidenceRecord,
    FinishedStep,
    LifecycleEvent,
    NoChangeCode,
    ReconcileStep,
    RecordDispatchIntent,
    RecordEvaluation,
    RecordSendAborted,
    RecordSendStarted,
    RefusalCode,
    RequestStart,
    ResourceKey,
    RunPolicy,
    RunProgress,
    Seal,
    SealStep,
    StartSendStep,
    StopStep,
    TargetCapability,
    TransitionContext,
    TransitionResult,
    WaitStep,
    admit,
    apply,
    axes_of,
    derive_attribution,
    derive_resolution,
    dispatch_plan,
    next_step,
    operation_expires_at,
    record_step,
    resource_keys,
    target_request_hash,
    write_permitted,
)
from lab.adapters.device import DeviceAdapter
from lab.simulator.clock import ManualClock

_MAX_STEPS = 10_000
_LAB_SEND_ABORT_REFUSALS = tuple(
    code for code in SEND_ABORT_REFUSALS if code is not RefusalCode.WRITE_NOT_PERMITTED
)


@dataclass(frozen=True, slots=True)
class DriverResult:
    """Expose the final action and complete caller-side records."""

    state: ActionState
    resolution: ActionResolution
    attribution: Attribution
    events: tuple[LifecycleEvent, ...]
    evidence: tuple[EvidenceRecord, ...]


@dataclass(frozen=True, slots=True)
class ActionDriver:
    """Drive one action at a time with an injected source of counter values."""

    adapter: DeviceAdapter[ManualClock]
    ids: Iterator[int]
    poll_interval_ms: int = 1000
    max_polls: int = 5

    def start(self, definition: ActionDefinition, payload: CanonicalValue) -> ActionRun:
        """Admit and claim an action for stepping or running."""
        run = ActionRun(self.adapter, self.ids, definition, payload)
        run.transition(RequestStart())
        run.transition(Claim(run.token))
        return run

    def run(
        self,
        definition: ActionDefinition,
        payload: CanonicalValue,
        *,
        retry_before_reconcile: bool = False,
    ) -> DriverResult:
        """Run until the domain seals or the reconciliation poll limit is reached."""
        policy = RunPolicy(self.poll_interval_ms, self.max_polls, retry_before_reconcile)
        run = self.start(definition, payload)
        progress = RunProgress()
        for _ in range(_MAX_STEPS):
            context = _context(run)
            step = next_step(run.state, context, progress, policy)
            applied = True
            attempt_id = None
            match step:
                case FinishedStep() | StopStep():
                    record_step(progress, step, applied)
                    return run.result()
                case EvaluateStep():
                    run.transition(RecordEvaluation(), context=context)
                case ReconcileStep(wait_ms):
                    _reconcile(run, wait_ms)
                case SealStep():
                    run.transition(Seal(run.token), context=context)
                case DispatchStep(plan):
                    attempt_id = _dispatch_intent(run, plan, context=context)
                    applied = attempt_id is not None
                case StartSendStep(send_id):
                    applied = _start_send(run, send_id, context=context)
                case AbortSendStep(send_id):
                    if progress.pending_send == send_id:
                        start = apply(run.state, RecordSendStarted(run.token, send_id), context)
                        if start.code is RefusalCode.WRITE_NOT_PERMITTED:
                            raise RuntimeError(f"RecordSendStarted probe returned {start.code}")
                    run.transition(RecordSendAborted(run.token, send_id), context=context)
                case WaitStep(wait_ms):
                    self.adapter.clock.advance(wait_ms)
                case _:
                    assert_never(step)
            progress = record_step(progress, step, applied, attempt_id)
        raise RuntimeError(f"Action run reached the {_MAX_STEPS:,}-step cap")


class ActionRun:
    """Expose the steps of an action using only its adapter and the domain."""

    def __init__(
        self,
        adapter: DeviceAdapter[ManualClock],
        ids: Iterator[int],
        definition: ActionDefinition,
        payload: CanonicalValue,
    ) -> None:
        self.adapter = adapter
        self.ids = ids
        self.definition = definition
        self.payload = payload
        self.token = f"claim-{next(ids)}"
        admission = admit(
            adapter.tenant_id,
            f"action-{next(ids)}",
            definition,
            adapter.profile,
            payload,
            adapter.clock.now,
        )
        self.state = admission.state
        self.events = [admission.event]
        self.evidence: list[EvidenceRecord] = []
        self.context_memo: tuple[frozenset[str | ResourceKey], str, TransitionContext] | None = None
        (self.resource,) = resource_keys(adapter.tenant_id, definition, adapter.profile, payload)

    def transition(
        self,
        command: Command,
        *,
        allowed: tuple[RefusalCode | NoChangeCode, ...] = (),
        context: TransitionContext | None = None,
    ) -> TransitionResult:
        """Apply a domain command and record any lifecycle event."""
        result = apply(self.state, command, context if context is not None else _context(self))
        # SIMULATED_TARGET §8 allows one evaluation refresh after a fresh G-E refusal.
        if result.code is RefusalCode.EVALUATION_NOT_CURRENT and isinstance(
            command, (RecordDispatchIntent, RecordSendStarted, Seal)
        ):
            self.record_evaluation()
            result = apply(self.state, command, _context(self))
        if result.event is not None:
            self.state = result.state
            self.events.append(result.event)
        elif result.code not in allowed:
            raise RuntimeError(f"{type(command)} returned {result.code}")
        return result

    def record_evaluation(self) -> None:
        """Record the domain evaluation of the ingested evidence."""
        self.transition(RecordEvaluation(), allowed=(NoChangeCode.EVALUATION_UNCHANGED,))

    def axes(self) -> ActionAxes:
        """Derive the current action axes through the domain."""
        return axes_of(self.state, _context(self))

    def seal(self) -> bool:
        """Ask the domain to seal and report whether it did."""
        return (
            self.transition(
                Seal(self.token),
                allowed=(RefusalCode.RESOLUTION_NOT_TERMINAL, RefusalCode.LIFECYCLE_NOT_ALLOWED),
            ).event
            is not None
        )

    def ingest(self, records: tuple[EvidenceRecord, ...]) -> None:
        """Store evidence in ingestion order, independently of receipt time."""
        self.evidence.extend(records)

    def query_goal(self) -> tuple[EvidenceRecord, ...]:
        """Read evidence for a state goal without ingesting it."""
        if self.definition.action_kind is ActionKind.STATE:
            return self.adapter.read_state(self.resource, self.state.action_id)
        return ()

    def read_goal(self) -> None:
        """Read and ingest evidence for a state goal."""
        self.ingest(self.query_goal())

    def dispatch(self) -> AttemptOutcome | None:
        """Record the permitted intent and send only after a permitted send start."""
        self.record_evaluation()
        axes = self.axes()
        if not write_permitted(axes):
            return None
        attempt_id = _dispatch_intent(
            self, dispatch_plan(self.state, axes), allowed=(RefusalCode.LIFECYCLE_NOT_ALLOWED,)
        )
        if attempt_id is None:
            return None
        if not _start_send(self, attempt_id):
            self.transition(RecordSendAborted(self.token, attempt_id))
            return None
        return self.state.attempts[-1].assessment.outcome

    def query_operations(self) -> tuple[EvidenceRecord, ...]:
        """Fetch evidence for all operation keys without ingesting it."""
        action_id = self.state.action_id
        capabilities = self.adapter.profile.capabilities
        keys = dict.fromkeys(attempt.record.operation_key for attempt in self.state.attempts)
        records: list[EvidenceRecord] = []
        for key in keys:
            if TargetCapability.OPERATION_STATUS_QUERY in capabilities:
                records.extend(self.adapter.operation_status(self.resource, key, action_id))
            if TargetCapability.EFFECT_EVENTS in capabilities:
                records.extend(self.adapter.effect_events(self.resource, key, action_id))
        return tuple(records)

    def reconcile(self) -> None:
        """Query operations and reconcile after a send or poll."""
        _reconcile(self, self.definition.settle_ms)

    def result(self) -> DriverResult:
        """Return the current result and caller-side history."""
        axes = self.axes()
        return DriverResult(
            self.state,
            self.state.sealed or derive_resolution(axes).resolution,
            derive_attribution(axes.verification, axes.history),
            tuple(self.events),
            tuple(self.evidence),
        )


def _context(run: ActionRun) -> TransitionContext:
    matched: set[str | ResourceKey] = {run.resource}
    for attempt in run.state.attempts:
        matched.update((attempt.record.attempt_id, attempt.record.operation_key))
    tenant_id = run.state.tenant_id
    watermark = len(run.evidence)
    cached = run.context_memo
    if cached is not None:
        previous_matches, previous_tenant, context = cached
        # The evidence list is append-only. New correlations can match older records.
        if (
            context.evidence_watermark == watermark
            and context.runtime_time == run.adapter.clock.now
            and previous_tenant == tenant_id
            and previous_matches == matched
            and context.definition is run.definition
            and context.profile is run.adapter.profile
            and context.payload is run.payload
        ):
            return context
    snapshot = tuple(
        record
        for record in run.evidence
        if record.tenant_id == tenant_id and record.correlation.value in matched
    )
    context = TransitionContext(
        run.definition,
        run.adapter.profile,
        run.payload,
        snapshot,
        watermark,
        run.adapter.clock.now,
    )
    run.context_memo = (frozenset(matched), tenant_id, context)
    return context


def _dispatch_intent(
    run: ActionRun,
    plan: DispatchPlan,
    *,
    allowed: tuple[RefusalCode, ...] = (),
    context: TransitionContext | None = None,
) -> str | None:
    intent_at = context.runtime_time if context is not None else run.adapter.clock.now
    key, expires_at = plan.operation_key, plan.expires_at
    if key is None:
        key = f"operation-{next(run.ids)}"
        duration = run.definition.command_expiry_ms
        expires_at = operation_expires_at(intent_at, duration) if duration is not None else None
    rendering = run.adapter.render(run.definition, run.resource, run.payload, key, expires_at)
    profile = run.adapter.profile
    attempt = AttemptRecord(
        attempt_id=f"attempt-{next(run.ids)}",
        action_id=run.state.action_id,
        attempt_number=len(run.state.attempts) + 1,
        operation_key=key,
        intent_at=intent_at,
        expires_at=expires_at,
        target_request_hash=target_request_hash(
            profile.adapter_id, profile.adapter_version, key, rendering
        ),
    )
    intent = run.transition(
        RecordDispatchIntent(run.token, attempt), allowed=allowed, context=context
    )
    return attempt.attempt_id if intent.event is not None else None


def _start_send(
    run: ActionRun, attempt_id: str, *, context: TransitionContext | None = None
) -> bool:
    command = RecordSendStarted(run.token, attempt_id)
    allowed = _LAB_SEND_ABORT_REFUSALS if context is None else (RefusalCode.SEND_CUTOFF_PASSED,)
    start = run.transition(command, allowed=allowed, context=context)
    if start.event is None:
        # Replan if the clock advanced during the command and the send cutoff passed.
        if context is not None and run.adapter.clock.now <= context.runtime_time:
            raise RuntimeError(f"{type(command)} returned {start.code}")
        return False
    attempt = run.state.attempts[-1].record
    if (
        start.event.event_type is not EventType.SEND_STARTED
        or start.event.detail is None
        or start.event.detail.attempt_number != attempt.attempt_number
        or attempt.attempt_id != attempt_id
    ):
        raise RuntimeError(f"Missing SEND_STARTED for {attempt_id}")
    run.evidence.append(run.adapter.write(run.definition, run.resource, run.payload, attempt))
    run.record_evaluation()
    return True


def _reconcile(run: ActionRun, wait_ms: int) -> None:
    run.ingest(run.query_operations())
    run.adapter.clock.advance(wait_ms)
    run.read_goal()
    run.record_evaluation()
