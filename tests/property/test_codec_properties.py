"""Exercise codec JSON round trips with the existing domain generators."""

from dataclasses import replace
from typing import cast

from hypothesis import given
from hypothesis import strategies as st
from hypothesis.strategies import DataObject
from test_canonical_properties import VALUES, _equal
from test_evaluation_properties import snapshots
from test_state_machine_properties import (
    ACTION,
    ACTOR,
    DEFINITION,
    FOREIGN,
    OPERATOR,
    PAYLOAD,
    PROFILE,
    TENANT,
    _append_evidence,
    _command,
)

from actraforge.domain import (
    AbortSendStep,
    ActionDefinition,
    ActionResolution,
    CanonicalValue,
    DecisionKind,
    DispatchPlan,
    DispatchStep,
    EvaluateStep,
    FinishedStep,
    Principal,
    PrincipalKind,
    ReconcileStep,
    RunPolicy,
    RunProgress,
    SealStep,
    StartSendStep,
    StopReason,
    StopStep,
    TransitionContext,
    WaitStep,
    admit,
    apply,
    to_canonical,
)
from actraforge.domain.evaluation import EvaluationInput
from actraforge.infrastructure.codec import (
    decode,
    decode_payload,
    dumps,
    encode,
    encode_payload,
    loads,
)
from actraforge.infrastructure.temporal import messages
from actraforge.infrastructure.temporal.messages import (
    ActionInput,
    ActivityResult,
    RunInput,
    SendInput,
    StepInput,
    StepResult,
    StepStatus,
)
from lab.scenarios.definitions import DEFINITIONS, PROFILES


def _assert_round_trip(value: object) -> None:
    decoded = decode(encode(value))
    assert type(decoded) is type(value)
    assert decoded == value
    assert loads(dumps(value)) == value


@given(st.data(), st.integers(min_value=8, max_value=18))
def test_action_states_and_lifecycle_events_round_trip(data: DataObject, length: int) -> None:
    admission = admit(TENANT, ACTION, DEFINITION, PROFILE, PAYLOAD, 100)
    state = admission.state
    context = TransitionContext(DEFINITION, PROFILE, PAYLOAD, (), 0, 100)
    _assert_round_trip(state)
    _assert_round_trip(admission.event)
    for _ in range(length):
        elapsed = data.draw(st.integers(0, 3))
        context = _append_evidence(
            data, state, replace(context, runtime_time=context.runtime_time + elapsed)
        )
        result = apply(state, _command(data, state, context), context)
        if result.event is not None:
            state = result.state
            _assert_round_trip(state)
            _assert_round_trip(result.event)


@given(snapshots(require_attempt=True))
def test_evidence_and_attempts_round_trip(snapshot: EvaluationInput) -> None:
    for record in (*snapshot.attempts, *snapshot.evidence):
        _assert_round_trip(record)


@given(
    st.sampled_from((ACTOR, OPERATOR, FOREIGN)),
    st.lists(st.sampled_from((PrincipalKind.AGENT, PrincipalKind.USER)), max_size=5),
)
def test_principal_round_trip(principal: Principal, delegation: list[PrincipalKind]) -> None:
    acting_for = None
    for index, kind in enumerate(delegation):
        actor_id = f"delegate-{index}"
        acting_for = Principal(kind, actor_id, principal.tenant, actor_id, acting_for)
    _assert_round_trip(replace(principal, acting_for=acting_for))


@given(VALUES)
def test_canonical_values_round_trip_without_collapsing_json_types(raw: object) -> None:
    value = to_canonical(raw)
    _assert_round_trip(value)
    assert _equal(cast(CanonicalValue, decode(encode(value))), value)
    assert dumps(decode(encode(value))) == dumps(value)
    assert _equal(decode_payload(encode_payload(value)), value)
    assert encode(decode(encode(value))) == encode(value)


@given(
    st.booleans(),
    st.booleans(),
    st.booleans(),
    st.booleans(),
    st.integers(min_value=0),
    st.one_of(st.none(), st.text(min_size=1)),
    st.one_of(st.none(), st.integers(min_value=0)),
    st.integers(min_value=0),
    st.sampled_from(list(DecisionKind)),
    st.sampled_from(list(ActionResolution)),
    st.sampled_from(list(StopReason)),
    st.sampled_from(list(DEFINITIONS.values())),
    st.sampled_from(list(StepStatus)),
)
def test_run_loop_and_activity_history_round_trips(
    observed: bool,
    reconcile_due: bool,
    after_send: bool,
    send_paused: bool,
    waits_used: int,
    pending: str | None,
    sequence: int | None,
    delay: int,
    kind: DecisionKind,
    resolution: ActionResolution,
    reason: StopReason,
    definition: ActionDefinition,
    status: StepStatus,
) -> None:
    profile = PROFILES[definition.target_profile.profile_id]
    progress = RunProgress(observed, reconcile_due, after_send, pending, send_paused, waits_used)
    policy = RunPolicy(delay, sequence, after_send)
    plan = DispatchPlan(kind, pending, sequence)
    attempt_id = pending or "attempt"
    steps = (
        DispatchStep(plan),
        EvaluateStep(),
        SealStep(),
        AbortSendStep(attempt_id),
        StartSendStep(attempt_id),
        ReconcileStep(delay),
        WaitStep(delay),
        FinishedStep(resolution),
        StopStep(reason),
    )
    for value in (progress, policy, plan, definition, profile, *steps):
        _assert_round_trip(value)

    action = ActionInput("tenant", "action")
    run = RunInput(action, "claim", sequence)
    result = ActivityResult(status, sequence, observed, command_committed=send_paused)
    values = (
        action,
        run,
        StepInput(run, progress, policy),
        SendInput(run, attempt_id),
        result,
        StepResult(result),
        *(StepResult(result, step, pending) for step in steps),
    )
    for message in values:
        restored = messages.loads(messages.dumps(message), type(message))
        assert type(restored) is type(message)
        assert restored == message
        assert messages.dumps(restored) == messages.dumps(message)
