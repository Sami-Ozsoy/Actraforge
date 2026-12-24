"""Execute the ADR 0007 command transactions and target exchanges."""

from __future__ import annotations

import secrets
import time
from collections.abc import Callable
from dataclasses import dataclass, replace
from functools import wraps
from uuid import uuid4

from psycopg import errors as pg_errors
from sqlalchemy import exc
from sqlalchemy.orm import Session, sessionmaker
from temporalio import activity
from temporalio.exceptions import ApplicationError

from actraforge.application.ports import SendDeadline, TargetAdapter
from actraforge.domain import (
    AbortSendStep,
    ActionDefinition,
    ActionKind,
    AttemptRecord,
    Claim,
    Command,
    DispatchPlan,
    DispatchStep,
    EvaluateStep,
    EvidenceRecord,
    NextStepError,
    NoChangeCode,
    RecordDispatchIntent,
    RecordEvaluation,
    RecordRejection,
    RecordSendAborted,
    RecordSendStarted,
    RefusalCode,
    RejectionReason,
    ResourceKey,
    Seal,
    SealStep,
    Step,
    TargetCapability,
    TargetProfile,
    next_step,
    operation_expires_at,
    resource_keys,
    target_request_hash,
)
from actraforge.infrastructure.codec import CodecError
from actraforge.infrastructure.db import (
    ActionNotFoundError,
    ClockSkewAmbiguous,
    ClockSkewRefused,
    CommandChooser,
    CommandOutcome,
    CommandResult,
    CommandScope,
    Definitions,
    EvidenceIdConflict,
    EvidenceTenantMismatch,
    IngestionError,
    StoredAction,
    has_grant,
    ingest,
    load_action,
    run_command,
)
from actraforge.infrastructure.temporal.messages import (
    ActivityResult,
    RunInput,
    SendInput,
    StepInput,
    StepResult,
    StepStatus,
    dumps,
    loads,
)


class RequestHashMismatch(Exception):  # noqa: N818 - error name fixed by ADR 0007
    """The rendered send request differs from the committed intent."""

    retryable: bool = False


class SendDefect(Exception):  # noqa: N818 - error name fixed by ADR 0007
    """A defect prevented the send-start transaction from completing."""

    retryable: bool = False


class ClockRegressionError(Exception):
    """The command cannot use a snapshot dated after its runtime timestamp."""

    retryable: bool = True


class ClaimContentionError(Exception):
    """The action sequence kept changing while the run tried to claim it."""

    retryable: bool = True


_POST_WRITE_DEFECTS = {EvidenceIdConflict, EvidenceTenantMismatch, CodecError}
_INFRASTRUCTURE_ERRORS: dict[type[Exception], bool] = {
    error: error.retryable
    for error in (
        ActionNotFoundError,
        ClaimContentionError,
        ClockRegressionError,
        ClockSkewAmbiguous,
        ClockSkewRefused,
        CodecError,
        EvidenceIdConflict,
        EvidenceTenantMismatch,
        IngestionError,
        RequestHashMismatch,
        SendDefect,
    )
}
_CONNECTION_ERRORS = {
    exc.OperationalError,
    exc.InterfaceError,
    exc.DisconnectionError,
    exc.InvalidatePoolError,
    exc.TimeoutError,
    pg_errors.InterfaceError,
    pg_errors.OperationalError,
    # SQLAlchemy wraps both PostgreSQL timeout types as exc.OperationalError.
    pg_errors.LockNotAvailable,
    pg_errors.QueryCanceled,
}


def is_retryable(error: Exception) -> bool:
    """Classify an activity error by exact type and domain refusal code."""
    kind = type(error)
    if kind is NextStepError:
        return error.args == (f"RecordSendStarted returned {RefusalCode.CLOCK_REGRESSION}",)
    return _INFRASTRUCTURE_ERRORS.get(kind, kind in _CONNECTION_ERRORS)


def _map_errors(method: Callable[[Activities, str], str]) -> Callable[[Activities, str], str]:
    @wraps(method)
    def invoke(self: Activities, encoded: str) -> str:
        try:
            return method(self, encoded)
        except Exception as error:
            kind = type(error)
            if kind is ClockSkewRefused:
                self.on_skew_refused()
            # Database errors can include bound payloads and operation keys.
            # Keep the classification in history without serializing the exception chain.
            raise ApplicationError(
                kind.__name__, type=kind.__name__, non_retryable=not is_retryable(error)
            ) from None

    return invoke


def send_cutoff(
    attempt: AttemptRecord,
    first: AttemptRecord,
    definition: ActionDefinition,
    profile: TargetProfile,
) -> int:
    """Compute the dispatch cutoff and, for a resend, the earlier window deadline."""
    dispatch = attempt.intent_at + definition.max_dispatch_latency_ms - profile.max_transit_ms
    if attempt.attempt_id == first.attempt_id:
        return dispatch
    window = profile.dedup_window_ms
    if window is None:
        raise ValueError("A resend requires a declared idempotency window")
    return min(
        dispatch,
        first.intent_at + window - definition.max_dispatch_latency_ms - profile.max_clock_skew_ms,
    )


def _result[T](result: CommandResult[T]) -> ActivityResult:
    if result.refusal_code is RefusalCode.CLOCK_REGRESSION:
        raise ClockRegressionError()
    status = {
        CommandOutcome.NOT_CLAIMED: StepStatus.NOT_CLAIMED,
        CommandOutcome.STALE: StepStatus.STALE,
    }.get(result.outcome, StepStatus.CURRENT)
    applied = result.outcome is CommandOutcome.APPLIED
    return ActivityResult(status, result.sequence, applied, command_committed=applied)


def _resource(
    stored: StoredAction, definition: ActionDefinition, profile: TargetProfile
) -> ResourceKey:
    (resource,) = resource_keys(stored.state.tenant_id, definition, profile, stored.payload)
    return resource


def _grant(scope: CommandScope) -> bool:
    resource = _resource(scope.stored, scope.context.definition, scope.context.profile)
    principal = scope.stored.principal
    return has_grant(scope.session, principal.tenant, principal.id, resource.resource_id, lock=True)


@dataclass(frozen=True, slots=True)
class Activities:
    """Bind activities to PostgreSQL, an adapter factory and the worker's clocks."""

    session_factory: sessionmaker[Session]
    definitions: Definitions
    adapter_factory: Callable[[SendDeadline | None], TargetAdapter]
    monotonic: Callable[[], float]
    wall_ms: Callable[[], int]
    on_skew_refused: Callable[[], None]

    def _read(self, run: RunInput) -> StoredAction:
        with self.session_factory() as session:
            stored = load_action(session, run.action.tenant_id, run.action.action_id)
        if stored is None:
            raise ActionNotFoundError(run.action.tenant_id, run.action.action_id)
        return stored

    def _command[T](self, run: RunInput, command: Command | CommandChooser[T]) -> CommandResult[T]:
        return run_command(
            self.session_factory,
            run.action.tenant_id,
            run.action.action_id,
            command,
            run_token=run.token,
            expected_sequence=run.sequence,
            definitions=self.definitions,
        )

    def _ingest(self, run: RunInput, records: tuple[EvidenceRecord, ...]) -> None:
        if records:
            ingest(self.session_factory, run.action.tenant_id, records, wall_ms=self.wall_ms)

    @activity.defn(name="claim", no_thread_cancel_exception=True)
    @_map_errors
    def claim(self, encoded: str) -> str:
        """Claim the action, recognizing an earlier commit by the same run."""
        run = loads(encoded, RunInput)
        for _ in range(11):
            result: CommandResult[None] = self._command(run, Claim(run.token))
            match result.outcome, result.refusal_code:
                case CommandOutcome.STALE, _:
                    # Claim starts without a sequence. Subsequent contention can only change it
                    # before the run owns the action.
                    run = RunInput(run.action, run.token, result.sequence)
                case CommandOutcome.APPLIED, _:
                    return dumps(_result(result))
                case _, NoChangeCode.CLAIM_ALREADY_HELD:
                    return dumps(ActivityResult(StepStatus.CURRENT, result.sequence, True))
                case CommandOutcome.NOT_CLAIMED, _:
                    return dumps(_result(result))
                case _, RefusalCode.CLAIM_HELD_BY_OTHER_RUN | RefusalCode.LIFECYCLE_NOT_ALLOWED:
                    return dumps(ActivityResult(StepStatus.NOT_CLAIMED, result.sequence))
                case _:
                    _result(result)
                    raise ValueError(f"Claim refused with {result.refusal_code}")
        raise ClaimContentionError()

    def _dispatch(self, scope: CommandScope, token: str, plan: DispatchPlan) -> Command:
        if not _grant(scope):
            return RecordRejection(token, RejectionReason.AUTHORIZATION_DENIED)
        stored, context = scope.stored, scope.context
        definition, profile, intent_at = context.definition, context.profile, context.runtime_time
        key, expires_at = plan.operation_key, plan.expires_at
        if key is None:
            key = secrets.token_urlsafe(32)
            if definition.command_expiry_ms is not None:
                expires_at = operation_expires_at(intent_at, definition.command_expiry_ms)
        resource = _resource(stored, definition, profile)
        rendering = self.adapter_factory(None).render(
            definition, resource, stored.payload, key, expires_at
        )
        attempt = AttemptRecord(
            str(uuid4()),
            scope.state.action_id,
            len(scope.state.attempts) + 1,
            key,
            intent_at,
            expires_at,
            target_request_hash(profile.adapter_id, profile.adapter_version, key, rendering),
        )
        return RecordDispatchIntent(token, attempt)

    @activity.defn(name="step", no_thread_cancel_exception=True)
    @_map_errors
    def step(self, encoded: str) -> str:
        """Choose the next step and apply its command under the same lock."""
        request = loads(encoded, StepInput)
        token = request.run.token

        def choose(scope: CommandScope) -> tuple[Command | None, tuple[Step, str | None]]:
            step = next_step(scope.state, scope.context, request.progress, request.policy)
            attempt_id = None
            command: Command | None
            match step:
                case EvaluateStep():
                    command = RecordEvaluation()
                case SealStep():
                    command = Seal(token)
                case AbortSendStep(send_id):
                    command = RecordSendAborted(token, send_id)
                case DispatchStep(plan):
                    command = self._dispatch(scope, token, plan)
                    if isinstance(command, RecordDispatchIntent):
                        attempt_id = command.attempt.attempt_id
                case _:
                    command = None
            return command, (step, attempt_id)

        result = self._command(request.run, choose)
        answer = _result(result)
        if result.value is None:
            return dumps(StepResult(answer))
        step, attempt_id = result.value
        if isinstance(step, DispatchStep):
            step = DispatchStep(DispatchPlan(step.plan.kind))
            if attempt_id is None:
                answer = replace(answer, applied=False)
        return dumps(StepResult(answer, step, attempt_id if answer.applied else None))

    def _read_fence(self, run: RunInput, stored: StoredAction) -> ActivityResult:
        state = stored.state
        if state.claim_token != run.token:
            return ActivityResult(StepStatus.NOT_CLAIMED, state.sequence)
        if state.sequence != run.sequence:
            return ActivityResult(StepStatus.STALE, state.sequence)
        return ActivityResult(StepStatus.CURRENT, state.sequence)

    @activity.defn(name="reconcile", no_thread_cancel_exception=True)
    @_map_errors
    def reconcile(self, encoded: str) -> str:
        """Query target operation evidence in first-attempt order and ingest it."""
        run = loads(encoded, RunInput)
        stored = self._read(run)
        result = self._read_fence(run, stored)
        if result.status is not StepStatus.CURRENT:
            return dumps(result)
        definition, profile = self.definitions[stored.definition_name]
        resource = _resource(stored, definition, profile)
        adapter = self.adapter_factory(None)
        records: list[EvidenceRecord] = []
        for key in dict.fromkeys(attempt.record.operation_key for attempt in stored.state.attempts):
            if TargetCapability.OPERATION_STATUS_QUERY in profile.capabilities:
                records.extend(adapter.operation_status(resource, key, run.action.action_id))
            if TargetCapability.EFFECT_EVENTS in profile.capabilities:
                records.extend(adapter.effect_events(resource, key, run.action.action_id))
        self._ingest(run, tuple(records))
        return dumps(result)

    @activity.defn(name="observe", no_thread_cancel_exception=True)
    @_map_errors
    def observe(self, encoded: str) -> str:
        """Read and ingest the goal state and record an evaluation."""
        run = loads(encoded, RunInput)
        stored = self._read(run)
        result = self._read_fence(run, stored)
        if result.status is not StepStatus.CURRENT:
            return dumps(result)
        definition, profile = self.definitions[stored.definition_name]
        if definition.action_kind is ActionKind.STATE:
            resource = _resource(stored, definition, profile)
            records = self.adapter_factory(None).read_state(resource, run.action.action_id)
            self._ingest(run, records)
        evaluation: CommandResult[None] = self._command(run, RecordEvaluation())
        return dumps(_result(evaluation))

    def _persist_send(
        self, run: RunInput, record: EvidenceRecord, deadline: float
    ) -> ActivityResult:
        for retry in range(6):
            remaining = deadline - self.monotonic()
            if remaining <= 0:
                break
            if retry:
                time.sleep(min(0.2, remaining))
                if self.monotonic() >= deadline:
                    break
            try:
                self._ingest(run, (record,))
                if self.monotonic() >= deadline:
                    break
                result: CommandResult[None] = self._command(run, RecordEvaluation())
                return _result(result)
            except Exception as error:
                if type(error) is ClockSkewRefused or type(error) in _POST_WRITE_DEFECTS:
                    raise
                if not is_retryable(error):
                    break
        return ActivityResult(StepStatus.CURRENT, None, True)

    @activity.defn(name="send", no_thread_cancel_exception=True)
    @_map_errors
    def send(self, encoded: str) -> str:
        """Re-render a recorded intent and send once after a committed send start."""
        try:
            persistence_deadline = self.monotonic() + 40
            request = loads(encoded, SendInput)
            run = request.run
            stored = self._read(run)
            fence = self._read_fence(run, stored)
            if fence.status is not StepStatus.CURRENT:
                return dumps(fence)
            definition, profile = self.definitions[stored.definition_name]
            resource = _resource(stored, definition, profile)
            attempt = next(
                entry.record
                for entry in stored.state.attempts
                if entry.record.attempt_id == request.attempt_id
            )
            rendering = self.adapter_factory(None).render(
                definition, resource, stored.payload, attempt.operation_key, attempt.expires_at
            )
            digest = target_request_hash(
                profile.adapter_id, profile.adapter_version, attempt.operation_key, rendering
            )
            abort = RecordSendAborted(run.token, attempt.attempt_id)
            if digest != attempt.target_request_hash:
                try:
                    self._command(run, abort)
                except Exception as error:
                    # Even when the abort cannot be confirmed, the hash mismatch ends the run.
                    raise RequestHashMismatch(
                        "The request hash differs and abort failed"
                    ) from error
                raise RequestHashMismatch("The re-rendered request does not match the intent")

            def choose(scope: CommandScope) -> tuple[Command, bool]:
                if not _grant(scope):
                    return abort, False
                return RecordSendStarted(run.token, attempt.attempt_id), True

            first = next(
                entry.record
                for entry in stored.state.attempts
                if entry.record.operation_key == attempt.operation_key
            )
            cutoff = send_cutoff(attempt, first, definition, profile)
            m0, w0 = self.monotonic(), self.wall_ms()
            start = self._command(run, choose)
        except Exception as error:
            if type(error) is RequestHashMismatch:
                raise
            if is_retryable(error):
                # An interrupted send start can leave the sequence unknown. Never write then.
                return dumps(ActivityResult(StepStatus.CURRENT, None))
            raise SendDefect() from error
        if start.refusal_code is RefusalCode.CLOCK_REGRESSION:
            return dumps(ActivityResult(StepStatus.CURRENT, start.sequence))
        result = _result(start)
        if not result.applied or not start.value:
            return dumps(replace(result, applied=False))
        assert start.runtime_time is not None
        left = cutoff - start.runtime_time
        deadline = SendDeadline(m0 + left / 1000, w0 + left, self.monotonic, self.wall_ms)
        record = self.adapter_factory(deadline).write(definition, resource, stored.payload, attempt)
        evaluation_run = RunInput(run.action, run.token, start.sequence)
        evaluation = self._persist_send(evaluation_run, record, persistence_deadline)
        return dumps(replace(evaluation, applied=True, command_committed=True))
