"""Run an admitted lab action using the public domain state machine."""

from __future__ import annotations

from collections.abc import Iterator
from dataclasses import dataclass

from actraforge.domain import (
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
    DecisionKind,
    EventType,
    EvidenceRecord,
    LifecycleEvent,
    NoChangeCode,
    RecordDispatchIntent,
    RecordEvaluation,
    RecordSendAborted,
    RecordSendStarted,
    RecoveryContext,
    RefusalCode,
    RequestStart,
    ResourceKey,
    Seal,
    TargetCapability,
    TransitionContext,
    TransitionResult,
    WriteHistoryOutcome,
    admit,
    apply,
    axes_of,
    decide_after_attempt,
    derive_attribution,
    derive_resolution,
    operation_expires_at,
    resource_keys,
    target_request_hash,
    write_permitted,
)
from lab.adapters.device import DeviceAdapter

_SEND_ABORT_REFUSALS = (
    RefusalCode.CANCELLATION_REQUESTED,
    RefusalCode.REJECTION_RECORDED,
    RefusalCode.WRITE_NOT_PERMITTED,
    RefusalCode.SEND_CUTOFF_PASSED,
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

    adapter: DeviceAdapter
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
        if min(self.poll_interval_ms, self.max_polls) < 0:
            raise ValueError("Polling limits must be nonnegative")
        run = self.start(definition, payload)
        run.read_goal()
        run.record_evaluation()
        polls = 0
        send_blocked = False
        while True:
            if run.seal():
                break
            axes = run.axes()
            after_poll = False
            if not send_blocked and write_permitted(axes):
                outcome = run.dispatch()
                # A refused send start may leave the recovery fold permitting an intent.
                # Reconcile and consume a poll before reconsidering another send.
                send_blocked = outcome is None
                if (
                    retry_before_reconcile
                    and outcome is AttemptOutcome.UNKNOWN
                    and write_permitted(run.axes())
                ):
                    continue
            elif polls < self.max_polls:
                self.adapter.clock.advance(self.poll_interval_ms)
                polls += 1
                send_blocked = False
                after_poll = True
            else:
                break
            run.reconcile(after_poll=after_poll)
        return run.result()


class ActionRun:
    """Expose the steps of an action using only its adapter and the domain."""

    def __init__(
        self,
        adapter: DeviceAdapter,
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
        (self.resource,) = resource_keys(adapter.tenant_id, definition, adapter.profile, payload)

    def _context(self) -> TransitionContext:
        matched: set[str | ResourceKey] = {self.resource}
        for attempt in self.state.attempts:
            matched.update((attempt.record.attempt_id, attempt.record.operation_key))
        snapshot = tuple(
            record
            for record in self.evidence
            if record.tenant_id == self.state.tenant_id and record.correlation.value in matched
        )
        return TransitionContext(
            self.definition,
            self.adapter.profile,
            self.payload,
            snapshot,
            len(self.evidence),
            self.adapter.clock.now,
        )

    def transition(
        self, command: Command, *, allowed: tuple[RefusalCode | NoChangeCode, ...] = ()
    ) -> TransitionResult:
        """Apply a domain command and record any lifecycle event."""
        result = apply(self.state, command, self._context())
        if result.code is RefusalCode.EVALUATION_NOT_CURRENT and isinstance(
            command, (RecordDispatchIntent, RecordSendStarted, Seal)
        ):
            self.record_evaluation()
            result = apply(self.state, command, self._context())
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
        return axes_of(self.state, self._context())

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
        decision = decide_after_attempt(
            RecoveryContext(axes.history, axes.retry_safety, axes.idempotency_window)
        )
        intent_at = self.adapter.clock.now
        match decision.kind:
            case DecisionKind.DISPATCH | DecisionKind.NEW_ATTEMPT:
                key = f"operation-{next(self.ids)}"
                duration = self.definition.command_expiry_ms
                expires_at = (
                    operation_expires_at(intent_at, duration) if duration is not None else None
                )
            case DecisionKind.RETRY_SAME_OPERATION_KEY:
                previous = self.state.attempts[-1].record
                key, expires_at = previous.operation_key, previous.expires_at
            case _:
                raise RuntimeError(f"Write permission disagrees with {decision.kind}")
        rendering = self.adapter.render(
            self.definition, self.resource, self.payload, key, expires_at
        )
        profile = self.adapter.profile
        attempt = AttemptRecord(
            attempt_id=f"attempt-{next(self.ids)}",
            action_id=self.state.action_id,
            attempt_number=len(self.state.attempts) + 1,
            operation_key=key,
            intent_at=intent_at,
            expires_at=expires_at,
            target_request_hash=target_request_hash(
                profile.adapter_id, profile.adapter_version, key, rendering
            ),
        )
        intent = self.transition(
            RecordDispatchIntent(self.token, attempt),
            allowed=(RefusalCode.LIFECYCLE_NOT_ALLOWED,),
        )
        if intent.event is None:
            return None
        start = self.transition(
            RecordSendStarted(self.token, attempt.attempt_id), allowed=_SEND_ABORT_REFUSALS
        )
        if start.event is None:
            self.transition(RecordSendAborted(self.token, attempt.attempt_id))
            return None
        if (
            start.event.event_type is not EventType.SEND_STARTED
            or start.event.detail is None
            or start.event.detail.attempt_number != attempt.attempt_number
        ):
            raise RuntimeError(f"Missing SEND_STARTED for {attempt.attempt_id}")
        self.evidence.append(
            self.adapter.write(self.definition, self.resource, self.payload, attempt)
        )
        self.record_evaluation()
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

    def reconcile(self, *, after_poll: bool = False) -> None:
        """Reconcile after a send or poll using the corresponding query round."""
        if not (
            after_poll
            and self.definition.action_kind is ActionKind.STATE
            and self.axes().history is WriteHistoryOutcome.CONFIRMED_APPLIED
        ):
            self.ingest(self.query_operations())
        self.adapter.clock.advance(self.definition.settle_ms)
        self.read_goal()
        self.record_evaluation()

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
