"""PostgreSQL transaction guarantees from ADR 0007 §4."""

from collections.abc import Callable, Iterator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from dataclasses import dataclass, replace
from queue import Queue
from threading import Barrier, Event, get_ident
from time import monotonic, sleep
from uuid import uuid4

import pytest
from psycopg.errors import LockNotAvailable
from sqlalchemy import Connection, Engine, event, insert, select, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.orm import Session, sessionmaker

from actraforge.domain import (
    MISSING,
    ActionState,
    AdvisoryReason,
    AttemptRecord,
    ChannelKind,
    Claim,
    Command,
    Correlation,
    CorrelationKind,
    EventType,
    EvidenceAssertion,
    EvidenceKind,
    EvidenceRecord,
    EvidenceSource,
    LifecycleEvent,
    NoChangeCode,
    ObservationWindow,
    Principal,
    PrincipalKind,
    RecordDispatchIntent,
    RecordEvaluation,
    RecordSendAborted,
    RecordSendStarted,
    RefusalCode,
    RequestCancellation,
    RequestStart,
    ResourceKey,
    SendState,
    TransitionContext,
    TrustLevel,
    admit,
    canonical_object,
    operation_expires_at,
)
from actraforge.infrastructure import codec
from actraforge.infrastructure.db import (
    ActionNotFoundError,
    ClockSkewAmbiguous,
    ClockSkewRefused,
    CommandChooser,
    CommandOutcome,
    CommandResult,
    CommandScope,
    EvidenceIdConflict,
    EvidenceTenantMismatch,
    database_time_ms,
    grant_device,
    has_grant,
    ingest,
    insert_action,
    load_action,
    make_session_factory,
    repository,
    revoke_device,
    run_command,
    run_command_in_session,
)
from actraforge.infrastructure.db.models import (
    DeviceGrantRow,
    EvidenceRow,
    LifecycleEventRow,
    TenantWatermarkRow,
)
from lab.scenarios.definitions import QUEUE_PROFILE, QUEUE_UPDATE

_ACTION = "action"
_TOKEN = "claim"
_ATTEMPT = "attempt"
_OPERATION = "operation"
_DEVICE = "device"
_HASH = "v1:sha256:" + "0" * 64
_PAYLOAD = canonical_object(
    (("device", _DEVICE), ("config", canonical_object((("nested", "\x00"),))))
)
_DEFINITION = replace(QUEUE_UPDATE, max_dispatch_latency_ms=60_000)


@dataclass(frozen=True)
class _Database:
    sessions: sessionmaker[Session]
    tenant: str

    def clock(self) -> int:
        with self.sessions() as session:
            return database_time_ms(session)

    def command(
        self,
        command: Command | CommandChooser[str | None],
        sequence: int | None,
        *,
        token: str | None = _TOKEN,
    ) -> CommandResult[str | None]:
        return run_command(
            self.sessions,
            self.tenant,
            _ACTION,
            command,
            run_token=token,
            expected_sequence=sequence,
            definition=_DEFINITION,
            profile=QUEUE_PROFILE,
            payload=_PAYLOAD,
        )

    def ingested(self, tenant: str | None = None) -> list[tuple[int, EvidenceRecord]]:
        with self.sessions() as session:
            rows = session.execute(
                select(EvidenceRow.watermark, EvidenceRow.record)
                .where(EvidenceRow.tenant_id == (tenant or self.tenant))
                .order_by(EvidenceRow.watermark)
            )
            return [(watermark, codec.decode(record, EvidenceRecord)) for watermark, record in rows]

    def history(self) -> tuple[ActionState, tuple[LifecycleEvent, ...]]:
        with self.sessions() as session:
            action = load_action(session, self.tenant, _ACTION)
            assert action is not None
            events = session.scalars(
                select(LifecycleEventRow.event)
                .where(
                    LifecycleEventRow.tenant_id == self.tenant,
                    LifecycleEventRow.action_id == _ACTION,
                )
                .order_by(LifecycleEventRow.sequence)
            )
            return action.state, tuple(codec.decode(record, LifecycleEvent) for record in events)


@pytest.fixture
def db(db_engine: Engine) -> _Database:
    return _Database(make_session_factory(db_engine), uuid4().hex)


def _admit_and_claim(db: _Database) -> int:
    with db.sessions.begin() as session:
        principal = Principal(PrincipalKind.AGENT, "agent", db.tenant, "subject", None)
        admission = admit(
            db.tenant, _ACTION, _DEFINITION, QUEUE_PROFILE, _PAYLOAD, database_time_ms(session)
        )
        insert_action(session, _DEFINITION.definition_id, principal, _PAYLOAD, admission)
        result = run_command_in_session(
            session,
            db.tenant,
            _ACTION,
            RequestStart(),
            run_token=None,
            expected_sequence=admission.state.sequence,
            definition=_DEFINITION,
            profile=QUEUE_PROFILE,
            payload=_PAYLOAD,
        )
        assert result.outcome is CommandOutcome.APPLIED
    claim = db.command(Claim(_TOKEN), result.sequence)
    assert claim.outcome is CommandOutcome.APPLIED
    assert claim.event is not None
    assert claim.runtime_time == claim.event.occurred_at
    return claim.sequence


def _record_intent(db: _Database, sequence: int) -> int:
    def build(scope: CommandScope) -> tuple[Command, None]:
        context = scope.context
        expiry = _DEFINITION.command_expiry_ms
        assert expiry is not None
        attempt = AttemptRecord(
            _ATTEMPT,
            _ACTION,
            1,
            _OPERATION,
            context.runtime_time,
            operation_expires_at(context.runtime_time, expiry),
            _HASH,
        )
        return RecordDispatchIntent(_TOKEN, attempt), None

    result = db.command(build, sequence)
    assert result.outcome is CommandOutcome.APPLIED, result
    return result.sequence


def _evidence(
    tenant: str, evidence_id: str, received_at: int, correlation: Correlation
) -> EvidenceRecord:
    kind, channel, assertion = {
        CorrelationKind.RESOURCE_KEY: (EvidenceKind.STATE_READ, ChannelKind.TARGET_QUERY, None),
        CorrelationKind.REQUEST_BOUND: (
            EvidenceKind.TARGET_RESPONSE,
            ChannelKind.TARGET_EXCHANGE,
            EvidenceAssertion.QUEUED,
        ),
        CorrelationKind.OPERATION_KEY: (
            EvidenceKind.OPERATION_STATUS,
            ChannelKind.TARGET_QUERY,
            EvidenceAssertion.PENDING,
        ),
    }[correlation.kind]
    return EvidenceRecord(
        evidence_id,
        None,
        tenant,
        None,
        EvidenceSource("hub", channel, False),
        TrustLevel.ADVISORY,
        frozenset({AdvisoryReason.UNAUTHENTICATED}),
        kind,
        correlation,
        assertion,
        None if kind is EvidenceKind.STATE_READ else MISSING,
        None,
        None,
        ObservationWindow(received_at, received_at),
        received_at,
        _HASH,
        "content",
    )


@contextmanager
def _pause_after_watermark_read(engine: Engine) -> Iterator[tuple[Event, Event]]:
    reader_paused = Event()
    resume_reader = Event()
    coordinator = get_ident()

    def after_execute(
        _connection: Connection,
        _cursor: object,
        statement: str,
        _parameters: object,
        _context: object,
        _executemany: bool,
    ) -> None:
        if get_ident() != coordinator and "FROM tenant_watermark" in statement:
            reader_paused.set()
            assert resume_reader.wait(timeout=10)

    event.listen(engine, "after_cursor_execute", after_execute)
    try:
        yield reader_paused, resume_reader
    finally:
        resume_reader.set()
        event.remove(engine, "after_cursor_execute", after_execute)


def test_snapshot_is_complete_through_its_watermark_during_ingestion(
    db: _Database, db_engine: Engine
) -> None:
    sequence = _record_intent(db, _admit_and_claim(db))
    instant = db.clock()
    goal = Correlation(CorrelationKind.RESOURCE_KEY, ResourceKey(db.tenant, "device", _DEVICE))
    bound = Correlation(CorrelationKind.REQUEST_BOUND, _ATTEMPT)
    operation = Correlation(CorrelationKind.OPERATION_KEY, _OPERATION)
    wrong_kind = Correlation(CorrelationKind.OPERATION_KEY, _ATTEMPT)
    goal_record = _evidence(db.tenant, "z-goal", instant, goal)
    unrelated = _evidence(db.tenant, "y-unrelated", instant, wrong_kind)
    bound_record = _evidence(db.tenant, "b-bound", instant, bound)
    operation_record = _evidence(db.tenant, "a-operation", instant, operation)
    foreign_tenant = "foreign-" + db.tenant
    foreign = _evidence(foreign_tenant, "foreign", instant, bound)
    assert (
        ingest(
            db.sessions, db.tenant, (goal_record, unrelated, bound_record), wall_ms=lambda: instant
        )
        == 3
    )
    assert ingest(db.sessions, foreign_tenant, (foreign,), wall_ms=lambda: instant) == 1
    snapshots: list[TransitionContext] = []

    def capture(scope: CommandScope) -> tuple[Command, None]:
        snapshots.append(scope.context)
        return RecordEvaluation(), None

    with ThreadPoolExecutor(max_workers=1) as pool, _pause_after_watermark_read(db_engine) as pause:
        paused, resume = pause
        evaluation = pool.submit(db.command, capture, sequence)
        try:
            assert paused.wait(timeout=10)
            assert ingest(db.sessions, db.tenant, (operation_record,), wall_ms=lambda: instant) == 4
        finally:
            resume.set()
        result = evaluation.result(timeout=10)

    (first,) = snapshots
    assert first.evidence_watermark == 3
    assert first.evidence == (goal_record, bound_record)
    assert first.runtime_time >= max(record.received_at for record in first.evidence)
    db.command(capture, result.sequence)
    second = snapshots[-1]
    assert second.evidence_watermark == 4
    assert second.evidence == (goal_record, bound_record, operation_record)


def test_intent_to_sending_and_aborted_have_one_winner(db: _Database) -> None:
    sequence = _record_intent(db, _admit_and_claim(db))
    barrier = Barrier(2)

    def race(command: Command) -> CommandResult[str | None]:
        barrier.wait(timeout=10)
        return db.command(command, sequence)

    with ThreadPoolExecutor(max_workers=2) as pool:
        sending = pool.submit(race, RecordSendStarted(_TOKEN, _ATTEMPT))
        aborting = pool.submit(race, RecordSendAborted(_TOKEN, _ATTEMPT))
        send_result, abort_result = sending.result(timeout=10), aborting.result(timeout=10)

    assert {send_result.outcome, abort_result.outcome} == {
        CommandOutcome.APPLIED,
        CommandOutcome.STALE,
    }
    assert send_result.sequence == abort_result.sequence == sequence + 1
    with db.sessions() as session:
        action = load_action(session, db.tenant, _ACTION)
        assert action is not None
        assert action.payload == _PAYLOAD
        assert action.state.sequence == sequence + 1
        expected = SendState.SENDING if send_result.event is not None else SendState.ABORTED
        assert action.state.attempts[-1].send is expected
        events = session.scalars(
            select(LifecycleEventRow.event).where(
                LifecycleEventRow.tenant_id == db.tenant,
                LifecycleEventRow.action_id == _ACTION,
                LifecycleEventRow.sequence == sequence + 1,
            )
        ).all()
        assert events == [codec.encode(send_result.event or abort_result.event)]


def test_stale_unknown_sequence_and_claim_fence_apply_nothing(db: _Database) -> None:
    sequence = _admit_and_claim(db)
    assert db.command(Claim("wrong"), sequence - 1, token="wrong") == CommandResult(
        CommandOutcome.NOT_CLAIMED, sequence
    )
    assert db.command(RecordEvaluation(), sequence - 1) == CommandResult(
        CommandOutcome.STALE, sequence
    )
    assert db.command(RecordEvaluation(), None) == CommandResult(CommandOutcome.STALE, sequence)
    for command, reason in (
        (Claim("wrong"), RefusalCode.CLAIM_TOKEN_MISMATCH),
        (Claim(_TOKEN), NoChangeCode.CLAIM_ALREADY_HELD),
    ):
        result = db.command(command, sequence)
        assert result.outcome is CommandOutcome.REFUSED
        assert result.sequence == sequence
        assert result.refusal_code is reason
        assert result.runtime_time is not None
        assert result.watermark == 0
    with db.sessions() as session:
        assert load_action(session, "foreign-" + db.tenant, _ACTION) is None
    _, events = db.history()
    assert tuple(event.event_type for event in events) == (
        EventType.ACTION_ADMITTED,
        EventType.START_REQUESTED,
        EventType.RUN_CLAIMED,
    )


def test_step_without_command_returns_snapshot_metadata_and_leaves_history_intact(
    db: _Database,
) -> None:
    sequence = _admit_and_claim(db)
    before = db.history()
    instant = db.clock()
    resource = Correlation(CorrelationKind.RESOURCE_KEY, ResourceKey(db.tenant, "device", _DEVICE))
    record = _evidence(db.tenant, "goal", instant, resource)
    assert ingest(db.sessions, db.tenant, (record,), wall_ms=lambda: instant) == 1
    snapshots: list[TransitionContext] = []

    def step(scope: CommandScope) -> tuple[None, str]:
        assert scope.stored.state == scope.state
        assert scope.stored.payload == _PAYLOAD
        assert scope.stored.principal.tenant == db.tenant
        assert scope.stored.definition_name == _DEFINITION.definition_id
        assert scope.stored.created_at == before[1][0].occurred_at
        assert scope.session.in_transaction()
        snapshots.append(scope.context)
        return None, "chosen"

    result = db.command(step, sequence)
    (context,) = snapshots
    assert result == CommandResult(
        CommandOutcome.NOT_APPLIED,
        sequence,
        runtime_time=context.runtime_time,
        watermark=1,
        value="chosen",
    )
    assert context.runtime_time >= instant
    assert db.history() == before


def test_repository_fences_run_tokens_but_allows_non_run_cancellation(db: _Database) -> None:
    sequence = _record_intent(db, _admit_and_claim(db))
    before = db.history()
    assert db.command(
        RecordSendStarted("run-b", _ATTEMPT), sequence, token="run-b"
    ) == CommandResult(CommandOutcome.NOT_CLAIMED, sequence)
    result = db.command(RecordSendStarted(_TOKEN, _ATTEMPT), sequence, token=None)
    assert result.outcome is CommandOutcome.REFUSED
    assert result.refusal_code is RefusalCode.CLAIM_TOKEN_MISMATCH
    assert result.sequence == sequence
    second_intent = RecordDispatchIntent(
        "run-b", replace(before[0].attempts[-1].record, attempt_id="other", attempt_number=2)
    )
    assert db.command(second_intent, sequence, token="run-b") == CommandResult(
        CommandOutcome.NOT_CLAIMED, sequence
    )
    assert db.command(second_intent, sequence, token=_TOKEN).refusal_code is (
        RefusalCode.CLAIM_TOKEN_MISMATCH
    )
    assert db.command(second_intent, sequence, token=None).refusal_code is (
        RefusalCode.CLAIM_TOKEN_MISMATCH
    )
    assert db.history() == before

    principal = Principal(PrincipalKind.AGENT, "agent", db.tenant, "subject", None)
    cancellation = db.command(RequestCancellation(principal), sequence, token=None)
    assert cancellation.outcome is CommandOutcome.APPLIED
    assert cancellation.event is not None
    assert cancellation.event.event_type is EventType.CANCELLATION_REQUESTED
    assert cancellation.runtime_time == cancellation.event.occurred_at


def test_command_cannot_find_another_tenants_action(db: _Database) -> None:
    sequence = _admit_and_claim(db)
    foreign = replace(db, tenant="foreign-" + db.tenant)
    with pytest.raises(ActionNotFoundError):
        foreign.command(RecordEvaluation(), sequence)


@pytest.mark.parametrize("offset", [0, 1])
def test_command_clock_regression_boundary(
    db: _Database, offset: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    sequence = _admit_and_claim(db)
    before = db.history()
    instant = db.clock()
    resource = Correlation(CorrelationKind.RESOURCE_KEY, ResourceKey(db.tenant, "device", _DEVICE))
    future = _evidence(db.tenant, "boundary", instant + offset, resource)
    with db.sessions.begin() as session:
        session.execute(insert(TenantWatermarkRow).values(tenant_id=db.tenant, watermark=1))
        session.execute(
            insert(EvidenceRow).values(
                tenant_id=db.tenant,
                watermark=1,
                evidence_id=future.evidence_id,
                record=codec.encode(future),
                correlation=codec.dumps(
                    (CorrelationKind.RESOURCE_KEY.value, db.tenant, "device", _DEVICE)
                ),
                ingested_at=instant,
            )
        )
    monkeypatch.setattr(repository, "database_time_ms", lambda _: instant)
    result = db.command(lambda scope: (None, scope.context.evidence[0].evidence_id), sequence)
    assert result.sequence == sequence
    assert result.event is None
    assert result.runtime_time == instant
    assert result.watermark == 1
    if offset:
        assert result.outcome is CommandOutcome.REFUSED
        assert result.refusal_code is RefusalCode.CLOCK_REGRESSION
        assert result.value is None
    else:
        assert result.outcome is CommandOutcome.NOT_APPLIED
        assert result.value == future.evidence_id
    assert db.history() == before


def test_watermarks_are_monotone_per_tenant_under_concurrent_ingestion(db: _Database) -> None:
    instant = db.clock()
    link = Correlation(CorrelationKind.OPERATION_KEY, _OPERATION)
    left = tuple(_evidence(db.tenant, f"left-{index}", instant, link) for index in range(2))
    right = tuple(_evidence(db.tenant, f"right-{index}", instant, link) for index in range(2))
    foreign_tenant = "foreign-" + db.tenant
    foreign = replace(left[0], tenant_id=foreign_tenant)
    barrier = Barrier(2)

    def submit(batch: tuple[EvidenceRecord, ...]) -> int:
        barrier.wait(timeout=10)
        return ingest(db.sessions, db.tenant, batch, wall_ms=lambda: instant)

    with ThreadPoolExecutor(max_workers=2) as pool:
        one = pool.submit(submit, left)
        two = pool.submit(submit, right)
        assert {one.result(timeout=10), two.result(timeout=10)} == {2, 4}

    assert ingest(db.sessions, foreign_tenant, (foreign,), wall_ms=lambda: instant) == 1
    watermarks, records = zip(*db.ingested(), strict=True)
    assert watermarks == (1, 2, 3, 4)
    assert records in (left + right, right + left)
    assert db.ingested(foreign_tenant) == [(1, foreign)]


@pytest.mark.parametrize("changed_field", ["content_ref", "state"])
def test_evidence_id_conflict_rolls_back_and_identical_records_are_noops(
    db: _Database, changed_field: str
) -> None:
    instant = db.clock()
    link = Correlation(CorrelationKind.RESOURCE_KEY, ResourceKey(db.tenant, "device", _DEVICE))
    record = replace(_evidence(db.tenant, "one", instant, link), state=True)
    changed = (
        replace(record, content_ref="duplicate")
        if changed_field == "content_ref"
        else replace(record, state=1)
    )
    assert ingest(db.sessions, db.tenant, (record,), wall_ms=lambda: instant) == 1
    next_record = replace(record, evidence_id="two")
    sleeps: list[float] = []
    with pytest.raises(EvidenceIdConflict):
        ingest(
            db.sessions,
            db.tenant,
            (next_record, changed),
            wall_ms=lambda: instant,
            sleep=sleeps.append,
        )
    assert sleeps == []
    assert db.ingested() == [(1, record)]
    assert ingest(db.sessions, db.tenant, (record,), wall_ms=lambda: instant) == 1
    assert ingest(db.sessions, db.tenant, (record, next_record), wall_ms=lambda: instant) == 2
    assert db.ingested() == [(1, record), (2, next_record)]


def _worker_clock(instant: int, *offsets: int) -> Callable[[], int]:
    samples = iter(offsets)
    return lambda: instant + next(samples)


def _assert_ingestion_rolled_back(db: _Database) -> None:
    assert db.ingested() == []
    with db.sessions() as session:
        assert session.get(TenantWatermarkRow, db.tenant) is None


@pytest.mark.parametrize("mismatch", ["unbound", "record-tenant", "resource-tenant"])
def test_ingestion_rejects_tenant_mismatch_before_its_clock_check(
    db: _Database, mismatch: str
) -> None:
    instant = db.clock()
    resource = Correlation(CorrelationKind.RESOURCE_KEY, ResourceKey(db.tenant, "device", _DEVICE))
    valid = _evidence(db.tenant, "valid", instant, resource)
    invalid = replace(valid, evidence_id="invalid")
    foreign = "foreign-" + db.tenant
    foreign_resource = Correlation(
        CorrelationKind.RESOURCE_KEY, ResourceKey(foreign, "device", _DEVICE)
    )
    if mismatch == "unbound":
        invalid = replace(
            invalid,
            tenant_id=None,
            correlation=Correlation(CorrelationKind.NONE, None),
            advisory_reasons=invalid.advisory_reasons | {AdvisoryReason.TENANT_UNBOUND},
        )
    elif mismatch == "record-tenant":
        invalid = replace(invalid, tenant_id=foreign, correlation=foreign_resource)
    else:
        # C-12 prevents constructing this normally. Exercise the storage boundary separately.
        object.__setattr__(invalid, "correlation", foreign_resource)

    def unexpected_clock_read() -> int:
        pytest.fail("Tenant validation must precede the ingestion transaction")

    with pytest.raises(EvidenceTenantMismatch):
        ingest(db.sessions, db.tenant, (valid, invalid), wall_ms=unexpected_clock_read)
    _assert_ingestion_rolled_back(db)


@pytest.mark.parametrize(
    ("offsets", "refused", "expected_sleeps"),
    [
        ((50, 50), False, []),
        ((51, 51), True, []),
        ((50, 51, 50, 50), False, [0.05]),
    ],
    ids=["50-accepted", "w1-51-refused", "w2-51-retried"],
)
def test_ingestion_clock_skew_boundary(
    db: _Database,
    monkeypatch: pytest.MonkeyPatch,
    offsets: tuple[int, ...],
    refused: bool,
    expected_sleeps: list[float],
) -> None:
    instant = db.clock()
    monkeypatch.setattr(repository, "database_time_ms", lambda _session: instant)
    link = Correlation(CorrelationKind.OPERATION_KEY, _OPERATION)
    record = _evidence(db.tenant, "one", instant, link)
    wall_ms = _worker_clock(instant, *offsets)
    sleeps: list[float] = []
    if refused:
        with pytest.raises(ClockSkewRefused):
            ingest(db.sessions, db.tenant, (record,), wall_ms=wall_ms, sleep=sleeps.append)
        _assert_ingestion_rolled_back(db)
    else:
        assert ingest(db.sessions, db.tenant, (record,), wall_ms=wall_ms, sleep=sleeps.append) == 1
        assert db.ingested() == [(1, record)]
    assert sleeps == expected_sleeps


@pytest.mark.parametrize("offset", [0, -10_000], ids=["aligned", "worker-behind"])
def test_ingestion_accepts_an_aligned_or_behind_worker(db: _Database, offset: int) -> None:
    instant = db.clock()
    link = Correlation(CorrelationKind.OPERATION_KEY, _OPERATION)
    record = _evidence(db.tenant, "one", instant + offset, link)
    sleeps: list[float] = []
    assert (
        ingest(
            db.sessions,
            db.tenant,
            (record,),
            wall_ms=_worker_clock(instant, offset, offset),
            sleep=sleeps.append,
        )
        == 1
    )
    assert sleeps == []
    assert db.ingested() == [(1, record)]
    with db.sessions() as session:
        row = session.get(TenantWatermarkRow, db.tenant)
        assert row is not None
        assert row.watermark == 1


def test_ingestion_refuses_a_worker_certainly_ahead_without_retry(db: _Database) -> None:
    instant = db.clock()
    link = Correlation(CorrelationKind.OPERATION_KEY, _OPERATION)
    record = _evidence(db.tenant, "one", instant, link)
    sleeps: list[float] = []
    with pytest.raises(ClockSkewRefused):
        ingest(
            db.sessions,
            db.tenant,
            (record,),
            wall_ms=_worker_clock(instant, 1000, 1000),
            sleep=sleeps.append,
        )
    assert sleeps == []
    _assert_ingestion_rolled_back(db)


@pytest.mark.parametrize("empty", [False, True], ids=["with-evidence", "empty"])
def test_ingestion_exhausts_retries_when_second_sample_stays_ahead(
    db: _Database, empty: bool
) -> None:
    instant = db.clock()
    link = Correlation(CorrelationKind.OPERATION_KEY, _OPERATION)
    records = () if empty else (_evidence(db.tenant, "one", instant, link),)
    sleeps: list[float] = []
    with pytest.raises(ClockSkewAmbiguous):
        ingest(
            db.sessions,
            db.tenant,
            records,
            wall_ms=_worker_clock(instant, *((0, 1000) * 6)),
            sleep=sleeps.append,
        )
    assert sleeps == [0.05] * 5
    _assert_ingestion_rolled_back(db)


def test_ingestion_commits_after_the_second_sample_recovers(db: _Database) -> None:
    instant = db.clock()
    link = Correlation(CorrelationKind.OPERATION_KEY, _OPERATION)
    record = _evidence(db.tenant, "one", instant, link)
    sleeps: list[float] = []
    assert (
        ingest(
            db.sessions,
            db.tenant,
            (record,),
            wall_ms=_worker_clock(instant, 0, 1000, 0, 1000, 0, 0),
            sleep=sleeps.append,
        )
        == 1
    )
    assert sleeps == [0.05, 0.05]
    assert db.ingested() == [(1, record)]


def test_ingestion_exhausts_retries_when_any_record_is_future_dated(db: _Database) -> None:
    instant = db.clock()
    link = Correlation(CorrelationKind.OPERATION_KEY, _OPERATION)
    future = _evidence(db.tenant, "future", instant + 10_000, link)
    current = _evidence(db.tenant, "current", instant, link)
    sleeps: list[float] = []
    with pytest.raises(ClockSkewAmbiguous):
        ingest(
            db.sessions,
            db.tenant,
            (future, current),
            wall_ms=_worker_clock(instant, *([0] * 12)),
            sleep=sleeps.append,
        )
    assert sleeps == [0.05] * 5
    _assert_ingestion_rolled_back(db)


def test_grants_are_tenant_scoped_and_seeding_preserves_revocation(db: _Database) -> None:
    with db.sessions.begin() as session:
        assert not has_grant(session, db.tenant, "agent", _DEVICE)
        grant_device(session, db.tenant, "agent", _DEVICE)
        assert has_grant(session, db.tenant, "agent", _DEVICE)
        assert not has_grant(session, "foreign-" + db.tenant, "agent", _DEVICE)

    with db.sessions.begin() as session:
        revoke_device(session, db.tenant, "agent", _DEVICE)

    with db.sessions.begin() as session:
        grant_device(session, db.tenant, "agent", _DEVICE)
        assert not has_grant(session, db.tenant, "agent", _DEVICE)


def test_revocation_before_seeding_is_preserved(db: _Database) -> None:
    key = (db.tenant, "agent", _DEVICE)
    with db.sessions.begin() as session:
        revoke_device(session, *key)
        revoked = session.get(DeviceGrantRow, key)
        assert revoked is not None
        assert revoked.revoked_at is not None
        first_revoked_at = revoked.revoked_at

    with db.sessions.begin() as session:
        grant_device(session, *key)
        assert not has_grant(session, *key)
        revoke_device(session, *key)
        assert not has_grant(session, *key, lock=True)
        revoked = session.get(DeviceGrantRow, key)
        assert revoked is not None
        assert revoked.revoked_at == first_revoked_at


def test_share_locked_grant_allows_another_share_check_but_blocks_revocation(
    db: _Database,
) -> None:
    key = (db.tenant, "agent", _DEVICE)
    with db.sessions.begin() as session:
        grant_device(session, *key)

    with db.sessions.begin() as reader:
        assert has_grant(reader, *key, lock=True)
        with db.sessions() as concurrent:
            concurrent.execute(text("SET LOCAL lock_timeout = '100ms'"))
            assert has_grant(concurrent, *key, lock=True)
            with pytest.raises(OperationalError) as exc:
                revoke_device(concurrent, *key)
            assert isinstance(exc.value.orig, LockNotAvailable)
        assert has_grant(reader, *key)

    with db.sessions.begin() as session:
        revoke_device(session, *key)
        assert not has_grant(session, *key)


@pytest.mark.parametrize("offset", [0, 1])
def test_ingestion_checks_receipt_boundary(
    db: _Database, offset: int, monkeypatch: pytest.MonkeyPatch
) -> None:
    instant = db.clock()
    ticks = iter((instant, instant + 1))
    monkeypatch.setattr(repository, "database_time_ms", lambda _: next(ticks))
    record = _evidence(
        db.tenant,
        "boundary",
        instant + offset,
        Correlation(CorrelationKind.OPERATION_KEY, _OPERATION),
    )
    sleeps: list[float] = []
    assert (
        ingest(db.sessions, db.tenant, (record,), wall_ms=lambda: instant, sleep=sleeps.append) == 1
    )
    assert sleeps == ([0.05] if offset else [])
    assert db.ingested() == [(1, record)]


def test_share_check_waits_for_uncommitted_revocation_then_denies(db: _Database) -> None:
    key = (db.tenant, "agent", _DEVICE)
    with db.sessions.begin() as session:
        grant_device(session, *key)
    readers: Queue[int] = Queue()

    def read() -> bool:
        with db.sessions.begin() as session:
            session.execute(text("SET LOCAL lock_timeout = '10s'"))
            readers.put(session.execute(text("SELECT pg_backend_pid()")).scalar_one())
            return has_grant(session, *key, lock=True)

    with ThreadPoolExecutor(max_workers=1) as pool:
        with db.sessions.begin() as writer:
            revoke_device(writer, *key)
            check = pool.submit(read)
            pid = readers.get(timeout=5)
            writer_pid = writer.execute(text("SELECT pg_backend_pid()")).scalar_one()
            deadline = monotonic() + 5
            while monotonic() < deadline:
                blockers = writer.execute(
                    text("SELECT pg_blocking_pids(:pid)"), {"pid": pid}
                ).scalar_one()
                if writer_pid in blockers:
                    break
                sleep(0.01)
            else:
                pytest.fail("The grant check never blocked on the open revocation")
            assert not check.done()
        assert check.result(timeout=5) is False
