"""PostgreSQL command and evidence transactions from ADR 0007 §4."""

import time
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, replace
from enum import StrEnum
from typing import overload

from sqlalchemy import BigInteger, cast, extract, func, select
from sqlalchemy.dialects.postgresql import insert
from sqlalchemy.orm import Session, sessionmaker

from actraforge.domain import (
    ActionDefinition,
    ActionState,
    AdmissionResult,
    CanonicalValue,
    Claim,
    Command,
    Correlation,
    CorrelationKind,
    EvidenceRecord,
    LifecycleEvent,
    NoChangeCode,
    Principal,
    RecordDispatchIntent,
    RecordRejection,
    RecordSendAborted,
    RecordSendStarted,
    RefusalCode,
    ResourceKey,
    Seal,
    StateGoal,
    TargetProfile,
    TransitionContext,
    apply,
    resource_keys,
)
from actraforge.infrastructure import codec
from actraforge.infrastructure.db.models import (
    ActionRow,
    DeviceGrantRow,
    EvidenceRow,
    LifecycleEventRow,
    TenantWatermarkRow,
)

MAX_CLOCK_SKEW_MS = 50
INGEST_RETRY_DELAY_S = 0.05
INGEST_MAX_RETRIES = 5

type Definitions = Mapping[str, tuple[ActionDefinition, TargetProfile]]
type CommandChooser[T] = Callable[[CommandScope], tuple[Command | None, T]]


class ActionNotFoundError(LookupError):
    """No action exists at the given tenant-scoped key."""

    retryable: bool = False


class IngestionError(Exception):
    """An evidence batch could not be ingested."""

    retryable: bool = False


class ClockSkewRefused(IngestionError):  # noqa: N818 - error name fixed by ADR 0007
    """Refuse a skewed worker clock."""

    retryable: bool = False


class ClockSkewAmbiguous(IngestionError):  # noqa: N818 - error name fixed by ADR 0007
    """Report a retryable failure after the ingestion clock checks exhaust retries."""

    retryable: bool = True


class EvidenceIdConflict(IngestionError):  # noqa: N818 - error name fixed by ADR 0007
    """An evidence id already identifies a different record in this tenant."""

    retryable: bool = False


class EvidenceTenantMismatch(IngestionError):  # noqa: N818 - error name fixed by ADR 0007
    """A record or its resource key does not belong to the ingesting tenant."""

    retryable: bool = False


class CommandOutcome(StrEnum):
    """Report whether the repository applied or skipped a command."""

    APPLIED = "applied"
    REFUSED = "refused"
    STALE = "stale"
    NOT_CLAIMED = "not_claimed"
    NOT_APPLIED = "not_applied"


@dataclass(frozen=True, slots=True)
class CommandResult[T]:
    """Return the command outcome, action sequence and snapshot metadata."""

    outcome: CommandOutcome
    sequence: int
    event: LifecycleEvent | None = None
    refusal_code: RefusalCode | NoChangeCode | None = None
    runtime_time: int | None = None
    watermark: int | None = None
    value: T | None = None


@dataclass(frozen=True, slots=True)
class StoredAction:
    """Return the admitted inputs and the current domain state."""

    definition_name: str
    principal: Principal
    payload: CanonicalValue
    state: ActionState
    created_at: int


@dataclass(frozen=True, slots=True)
class CommandScope:
    """Expose the locked action and snapshot to the command chooser."""

    session: Session
    stored: StoredAction
    state: ActionState
    context: TransitionContext


def database_time_ms(session: Session) -> int:
    """Read PostgreSQL wall time in whole epoch milliseconds."""
    milliseconds = cast(func.floor(extract("epoch", func.clock_timestamp()) * 1000), BigInteger)
    return session.execute(select(milliseconds)).scalar_one()


def _append_event(session: Session, event: LifecycleEvent) -> None:
    session.add(
        LifecycleEventRow(
            event_id=event.event_id,
            tenant_id=event.tenant_id,
            action_id=event.action_id,
            sequence=event.sequence,
            event=codec.encode(event),
        )
    )


def insert_action(
    session: Session,
    definition_name: str,
    principal: Principal,
    payload: CanonicalValue,
    admission: AdmissionResult,
) -> None:
    """Insert the admitted action and its first event in the caller's transaction."""
    state, event = admission.state, admission.event
    if principal.tenant != state.tenant_id or (
        event.tenant_id,
        event.action_id,
        event.sequence,
    ) != (state.tenant_id, state.action_id, state.sequence):
        raise ValueError("Admission, event and principal must agree on action scope")
    session.add(
        ActionRow(
            tenant_id=state.tenant_id,
            action_id=state.action_id,
            definition_name=definition_name,
            principal=codec.encode(principal),
            payload=codec.encode_payload(payload),
            state=codec.encode(state),
            sequence=state.sequence,
            lifecycle=state.lifecycle.value,
            created_at=event.occurred_at,
        )
    )
    session.flush()
    _append_event(session, event)


def load_action(session: Session, tenant_id: str, action_id: str) -> StoredAction | None:
    """Read an action scoped by the caller's tenant."""
    row = session.get(ActionRow, (tenant_id, action_id))
    if row is None:
        return None
    return _stored_action(row, codec.decode(row.state, ActionState))


def _stored_action(row: ActionRow, state: ActionState) -> StoredAction:
    return StoredAction(
        row.definition_name,
        codec.decode(row.principal, Principal),
        codec.decode_payload(row.payload),
        state,
        row.created_at,
    )


def load_events(session: Session, state: ActionState) -> tuple[LifecycleEvent, ...]:
    """Read events through the sequence of the action snapshot being presented."""
    events = session.scalars(
        select(LifecycleEventRow.event)
        .where(
            LifecycleEventRow.tenant_id == state.tenant_id,
            LifecycleEventRow.action_id == state.action_id,
            LifecycleEventRow.sequence <= state.sequence,
        )
        .order_by(LifecycleEventRow.sequence)
    )
    return tuple(codec.decode(event, LifecycleEvent) for event in events)


def _correlation(correlation: Correlation) -> str:
    value = correlation.value
    if isinstance(value, ResourceKey):
        return codec.dumps(
            (correlation.kind.value, value.tenant_id, value.resource_kind, value.resource_id)
        )
    return codec.dumps((correlation.kind.value, value))


def _snapshot_correlations(
    state: ActionState,
    definition: ActionDefinition,
    profile: TargetProfile,
    payload: CanonicalValue,
) -> set[str]:
    correlations = set()
    for attempt in state.attempts:
        correlations.add(
            _correlation(Correlation(CorrelationKind.REQUEST_BOUND, attempt.record.attempt_id))
        )
        correlations.add(
            _correlation(Correlation(CorrelationKind.OPERATION_KEY, attempt.record.operation_key))
        )
    if isinstance(definition.goal, StateGoal):
        # Derive the goal resource via the public resource_keys API.
        goal_definition = replace(definition, resources=(definition.goal.resource,))
        (goal_key,) = resource_keys(state.tenant_id, goal_definition, profile, payload)
        correlations.add(_correlation(Correlation(CorrelationKind.RESOURCE_KEY, goal_key)))
    return correlations


def _read_snapshot(
    session: Session,
    state: ActionState,
    definition: ActionDefinition,
    profile: TargetProfile,
    payload: CanonicalValue,
) -> tuple[int, tuple[EvidenceRecord, ...]]:
    watermark = (
        session.scalar(
            select(TenantWatermarkRow.watermark).where(
                TenantWatermarkRow.tenant_id == state.tenant_id
            )
        )
        or 0
    )
    correlations = _snapshot_correlations(state, definition, profile, payload)
    records = session.scalars(
        select(EvidenceRow.record)
        .where(
            EvidenceRow.tenant_id == state.tenant_id,
            EvidenceRow.watermark <= watermark,
            EvidenceRow.correlation.in_(correlations),
        )
        .order_by(EvidenceRow.watermark)
    ).all()
    return watermark, tuple(codec.decode(record, EvidenceRecord) for record in records)


def _uses_run_token(command: Command, run_token: str | None) -> bool:
    match command:
        case (
            Claim(token=token)
            | RecordDispatchIntent(token=token)
            | RecordSendStarted(token=token)
            | RecordSendAborted(token=token)
            | RecordRejection(token=token)
            | Seal(token=token)
        ):
            return token == run_token
        case _:
            return True


@overload
def run_command_in_session(
    session: Session,
    tenant_id: str,
    action_id: str,
    command: Command,
    *,
    run_token: str | None,
    expected_sequence: int | None,
    definition: ActionDefinition | None = None,
    profile: TargetProfile | None = None,
    payload: CanonicalValue = None,
    definitions: Definitions | None = None,
) -> CommandResult[None]: ...


@overload
def run_command_in_session[T](
    session: Session,
    tenant_id: str,
    action_id: str,
    command: Command | CommandChooser[T],
    *,
    run_token: str | None,
    expected_sequence: int | None,
    definition: ActionDefinition | None = None,
    profile: TargetProfile | None = None,
    payload: CanonicalValue = None,
    definitions: Definitions | None = None,
) -> CommandResult[T]: ...


def run_command_in_session[T](
    session: Session,
    tenant_id: str,
    action_id: str,
    command: Command | CommandChooser[T],
    *,
    run_token: str | None,
    expected_sequence: int | None,
    definition: ActionDefinition | None = None,
    profile: TargetProfile | None = None,
    payload: CanonicalValue = None,
    definitions: Definitions | None = None,
) -> CommandResult[T]:
    """Apply a command under the row lock in the caller's transaction."""
    row = session.scalar(
        select(ActionRow)
        .where(ActionRow.tenant_id == tenant_id, ActionRow.action_id == action_id)
        .with_for_update()
        .execution_options(populate_existing=True)
    )
    if row is None:
        raise ActionNotFoundError(tenant_id, action_id)
    state = codec.decode(row.state, ActionState)
    if run_token is not None and state.claim_token is not None and state.claim_token != run_token:
        return CommandResult(CommandOutcome.NOT_CLAIMED, row.sequence)
    if expected_sequence != row.sequence:
        return CommandResult(CommandOutcome.STALE, row.sequence)

    stored = _stored_action(row, state)
    if definitions is not None:
        definition, profile = definitions[stored.definition_name]
        payload = stored.payload
    if definition is None or profile is None:
        raise TypeError("A definition and profile or a definitions mapping is required")
    watermark, evidence = _read_snapshot(session, state, definition, profile, payload)
    runtime_time = database_time_ms(session)
    if any(record.received_at > runtime_time for record in evidence):
        # The database clock moved back after ingestion. STATE_MACHINE §4 forbids
        # passing a record dated after this command's database clock reading.
        return CommandResult(
            CommandOutcome.REFUSED,
            row.sequence,
            refusal_code=RefusalCode.CLOCK_REGRESSION,
            runtime_time=runtime_time,
            watermark=watermark,
        )
    context = TransitionContext(definition, profile, payload, evidence, watermark, runtime_time)
    selected, value = (
        command(CommandScope(session, stored, state, context))
        if callable(command)
        else (command, None)
    )
    if selected is None:
        return CommandResult(
            CommandOutcome.NOT_APPLIED,
            row.sequence,
            runtime_time=runtime_time,
            watermark=watermark,
            value=value,
        )
    if not _uses_run_token(selected, run_token):
        return CommandResult(
            CommandOutcome.REFUSED,
            row.sequence,
            refusal_code=RefusalCode.CLAIM_TOKEN_MISMATCH,
            runtime_time=runtime_time,
            watermark=watermark,
            value=value,
        )

    result = apply(state, selected, context)
    if isinstance(result.code, (RefusalCode, NoChangeCode)):
        return CommandResult(
            CommandOutcome.REFUSED,
            row.sequence,
            refusal_code=result.code,
            runtime_time=runtime_time,
            watermark=watermark,
            value=value,
        )

    row.state = codec.encode(result.state)
    row.sequence = result.state.sequence
    row.lifecycle = result.state.lifecycle.value
    session.flush()
    assert result.event is not None
    _append_event(session, result.event)
    return CommandResult(
        CommandOutcome.APPLIED,
        row.sequence,
        result.event,
        runtime_time=runtime_time,
        watermark=watermark,
        value=value,
    )


@overload
def run_command(
    session_factory: sessionmaker[Session],
    tenant_id: str,
    action_id: str,
    command: Command,
    *,
    run_token: str | None,
    expected_sequence: int | None,
    definition: ActionDefinition | None = None,
    profile: TargetProfile | None = None,
    payload: CanonicalValue = None,
    definitions: Definitions | None = None,
) -> CommandResult[None]: ...


@overload
def run_command[T](
    session_factory: sessionmaker[Session],
    tenant_id: str,
    action_id: str,
    command: Command | CommandChooser[T],
    *,
    run_token: str | None,
    expected_sequence: int | None,
    definition: ActionDefinition | None = None,
    profile: TargetProfile | None = None,
    payload: CanonicalValue = None,
    definitions: Definitions | None = None,
) -> CommandResult[T]: ...


def run_command[T](
    session_factory: sessionmaker[Session],
    tenant_id: str,
    action_id: str,
    command: Command | CommandChooser[T],
    *,
    run_token: str | None,
    expected_sequence: int | None,
    definition: ActionDefinition | None = None,
    profile: TargetProfile | None = None,
    payload: CanonicalValue = None,
    definitions: Definitions | None = None,
) -> CommandResult[T]:
    """Run one command, building time-dependent commands under the row lock."""
    with session_factory.begin() as session:
        return run_command_in_session(
            session,
            tenant_id,
            action_id,
            command,
            run_token=run_token,
            expected_sequence=expected_sequence,
            definition=definition,
            profile=profile,
            payload=payload,
            definitions=definitions,
        )


def ingest(
    session_factory: sessionmaker[Session],
    tenant_id: str,
    records: Iterable[EvidenceRecord],
    *,
    wall_ms: Callable[[], int],
    sleep: Callable[[float], None] = time.sleep,
) -> int:
    """Ingest a batch in order and return the highest committed tenant watermark."""
    batch = tuple(records)
    for record in batch:
        resource = record.correlation.value
        if (
            record.tenant_id is None
            or record.tenant_id != tenant_id
            or (isinstance(resource, ResourceKey) and resource.tenant_id != tenant_id)
        ):
            raise EvidenceTenantMismatch(f"Evidence {record.evidence_id!r} is outside the tenant")
    newest = max((record.received_at for record in batch), default=None)

    for attempt in range(INGEST_MAX_RETRIES + 1):
        if attempt:
            sleep(INGEST_RETRY_DELAY_S)
        with session_factory.begin() as session:
            session.execute(
                insert(TenantWatermarkRow)
                .values(tenant_id=tenant_id, watermark=0)
                .on_conflict_do_nothing(index_elements=[TenantWatermarkRow.tenant_id])
            )
            row = session.execute(
                select(TenantWatermarkRow)
                .where(TenantWatermarkRow.tenant_id == tenant_id)
                .with_for_update()
            ).scalar_one()
            w1 = wall_ms()
            ts = database_time_ms(session)
            w2 = wall_ms()
            if w1 - ts > MAX_CLOCK_SKEW_MS:
                raise ClockSkewRefused("Worker clock is over 50 ms ahead of PostgreSQL")
            if w2 - ts > MAX_CLOCK_SKEW_MS or (newest is not None and newest > ts):
                session.rollback()
                continue

            watermark = row.watermark
            for record in batch:
                inserted = session.scalar(
                    insert(EvidenceRow)
                    .values(
                        tenant_id=tenant_id,
                        watermark=watermark + 1,
                        evidence_id=record.evidence_id,
                        record=codec.encode(record),
                        correlation=_correlation(record.correlation),
                        ingested_at=ts,
                    )
                    .on_conflict_do_nothing(
                        index_elements=[EvidenceRow.tenant_id, EvidenceRow.evidence_id]
                    )
                    .returning(EvidenceRow.watermark)
                )
                if inserted is not None:
                    watermark = inserted
                    continue
                stored = session.execute(
                    select(EvidenceRow.record).where(
                        EvidenceRow.tenant_id == tenant_id,
                        EvidenceRow.evidence_id == record.evidence_id,
                    )
                ).scalar_one()
                stored_record = codec.decode(stored, EvidenceRecord)
                # Domain values distinguish JSON booleans and integers.
                if codec.dumps(stored_record) != codec.dumps(record):
                    raise EvidenceIdConflict(f"Evidence {record.evidence_id!r} already exists")
            if watermark != row.watermark:
                row.watermark = watermark
            return watermark
    raise ClockSkewAmbiguous("Evidence ingestion clock check is still ambiguous after retries")


def grant_device(session: Session, tenant_id: str, principal_id: str, device_id: str) -> None:
    """Seed a grant without clearing a recorded revocation."""
    session.execute(
        insert(DeviceGrantRow)
        .values(tenant_id=tenant_id, principal_id=principal_id, device_id=device_id)
        .on_conflict_do_nothing(
            index_elements=[
                DeviceGrantRow.tenant_id,
                DeviceGrantRow.principal_id,
                DeviceGrantRow.device_id,
            ]
        )
    )


def revoke_device(session: Session, tenant_id: str, principal_id: str, device_id: str) -> None:
    """Record a revocation, preserving the time of the first revocation."""
    revocation = insert(DeviceGrantRow).values(
        tenant_id=tenant_id,
        principal_id=principal_id,
        device_id=device_id,
        revoked_at=database_time_ms(session),
    )
    session.execute(
        revocation.on_conflict_do_update(
            index_elements=[
                DeviceGrantRow.tenant_id,
                DeviceGrantRow.principal_id,
                DeviceGrantRow.device_id,
            ],
            set_={"revoked_at": revocation.excluded.revoked_at},
            where=DeviceGrantRow.revoked_at.is_(None),
        )
    )


def has_grant(
    session: Session, tenant_id: str, principal_id: str, device_id: str, *, lock: bool = False
) -> bool:
    """Check the current grant, optionally holding a share lock until transaction end."""
    statement = select(DeviceGrantRow.revoked_at).where(
        DeviceGrantRow.tenant_id == tenant_id,
        DeviceGrantRow.principal_id == principal_id,
        DeviceGrantRow.device_id == device_id,
    )
    if lock:
        statement = statement.with_for_update(read=True)
    grant = session.execute(statement).one_or_none()
    return grant is not None and grant.revoked_at is None
