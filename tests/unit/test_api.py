"""Verify authentication and admission HTTP semantics without a live database."""

import json
import secrets
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import replace
from pathlib import Path
from typing import cast
from unittest.mock import MagicMock, Mock

import pytest
from fastapi.testclient import TestClient
from sqlalchemy.orm import Session, sessionmaker
from temporalio.common import WorkflowIDConflictPolicy, WorkflowIDReusePolicy

from actraforge.domain import (
    AdmissionResult,
    CanonicalValue,
    LifecycleEvent,
    Principal,
    RequestStart,
    TransitionContext,
    apply,
)
from actraforge.infrastructure.db import CommandOutcome, CommandResult, StoredAction
from actraforge.infrastructure.temporal.messages import ActionInput, loads
from actraforge.interfaces import api, auth
from lab.scenarios.definitions import QUEUE_PROFILE, QUEUE_UPDATE

_TOKEN = "dev-secret-token"
_OTHER = "other-secret-token"
_DEFINITION = QUEUE_UPDATE.definition_id
_HEADERS = {"Authorization": f"Bearer {_TOKEN}"}
_FOREIGN = {"Authorization": f"Bearer {_OTHER}"}
_BODY = {
    "definition": _DEFINITION,
    "payload": {
        "device": "device",
        "config": {"mode": "eco", "interval_s": 30},
    },
}


@pytest.fixture
def auth_config(tmp_path: Path) -> auth.AuthConfig:
    data = {
        "tokens": {
            _TOKEN: {"kind": "AGENT", "id": "a", "tenant": "tenant-1", "subject": "agent-a"},
            _OTHER: {"kind": "AGENT", "id": "b", "tenant": "tenant-2", "subject": "agent-b"},
        },
        "grants": [{"tenant_id": "tenant-1", "principal_id": "a", "device_id": "device"}],
    }
    path = tmp_path / "auth.json"
    path.write_text(json.dumps(data))
    return auth.load_auth(path)


def test_auth_parses_file_and_compares_all_configured_tokens(
    auth_config: auth.AuthConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    calls = Mock(wraps=secrets.compare_digest)
    monkeypatch.setattr(secrets, "compare_digest", calls)
    principal = auth_config.authenticate(f"bearer {_TOKEN}")
    assert principal is not None
    assert (principal.kind.value, principal.id, principal.tenant, principal.subject) == (
        "AGENT",
        "a",
        "tenant-1",
        "agent-a",
    )
    assert calls.call_count == 2
    assert auth_config.authenticate("Bearer invalid") is None
    assert calls.call_count == 4
    assert _TOKEN not in repr(auth_config)
    assert auth_config.grants == (auth.Grant("tenant-1", "a", "device"),)


def test_auth_validation_never_echoes_the_token(tmp_path: Path) -> None:
    path = tmp_path / "auth.json"
    path.write_text(
        json.dumps(
            {
                "tokens": {_TOKEN: {"kind": _TOKEN}},
                "grants": [],
            }
        )
    )
    with pytest.raises(ValueError, match="Invalid authentication configuration") as error:
        auth.load_auth(path)
    assert _TOKEN not in str(error.value)


def test_admission_commits_before_workflow_start_and_get_is_tenant_scoped(
    auth_config: auth.AuthConfig, monkeypatch: pytest.MonkeyPatch
) -> None:
    db = MagicMock()
    session = MagicMock()
    order: list[str] = []
    actions: dict[tuple[str, str], StoredAction] = {}
    events: dict[tuple[str, str], list[LifecycleEvent]] = {}

    @contextmanager
    def begin() -> Iterator[Session]:
        yield session
        order.append("commit")

    def insert(
        session: Session,
        name: str,
        principal: Principal,
        payload: CanonicalValue,
        admission: AdmissionResult,
    ) -> None:
        state = admission.state
        key = state.tenant_id, state.action_id
        actions[key] = StoredAction(name, principal, payload, state, admission.event.occurred_at)
        events[key] = [admission.event]
        order.append("insert")

    def start(
        session: Session, tenant: str, action_id: str, command: RequestStart, **kwargs: object
    ) -> CommandResult[None]:
        assert kwargs["run_token"] is None
        key = tenant, action_id
        stored = actions[key]
        assert kwargs["expected_sequence"] == stored.state.sequence
        assert stored.state.lifecycle == "PENDING"
        transition = apply(
            stored.state,
            command,
            TransitionContext(
                QUEUE_UPDATE,
                QUEUE_PROFILE,
                stored.payload,
                (),
                0,
                1000,
            ),
        )
        assert transition.event is not None
        actions[key] = StoredAction(
            stored.definition_name,
            stored.principal,
            stored.payload,
            transition.state,
            1000,
        )
        events[key].append(transition.event)
        order.append("request_start")
        return CommandResult(CommandOutcome.APPLIED, transition.state.sequence, transition.event)

    class UnavailableTemporal:
        async def start_workflow(
            self,
            workflow: str,
            arg: str,
            *,
            id: str,
            task_queue: str,
            id_reuse_policy: WorkflowIDReusePolicy,
            id_conflict_policy: WorkflowIDConflictPolicy,
        ) -> object:
            assert order[-3:] == ["insert", "request_start", "commit"]
            action = loads(arg, ActionInput)
            assert id == action.workflow_id
            assert action.tenant_id == "tenant-1"
            assert (workflow, task_queue) == ("ActionWorkflow", "actraforge")
            assert id_reuse_policy is WorkflowIDReusePolicy.REJECT_DUPLICATE
            assert id_conflict_policy is WorkflowIDConflictPolicy.FAIL
            order.append("workflow")
            raise OSError("Temporal unavailable")

    async def temporal() -> UnavailableTemporal:
        return UnavailableTemporal()

    db.begin.side_effect = begin
    seed = Mock()
    monkeypatch.setattr(auth, "grant_device", seed)
    monkeypatch.setattr(api, "database_time_ms", lambda _: 1000)
    monkeypatch.setattr(
        api,
        "has_grant",
        lambda _, tenant, principal, device: (
            (tenant, principal, device) == ("tenant-1", "a", "device")
        ),
    )
    monkeypatch.setattr(api, "insert_action", insert)
    monkeypatch.setattr(api, "run_command_in_session", start)
    monkeypatch.setattr(api, "load_action", lambda _, tenant, id_: actions.get((tenant, id_)))
    monkeypatch.setattr(
        api, "load_events", lambda _, state: tuple(events[(state.tenant_id, state.action_id)])
    )
    app = api.create_app(
        session_factory=cast(sessionmaker[Session], db),
        temporal_client_factory=temporal,
        definitions={_DEFINITION: (QUEUE_UPDATE, QUEUE_PROFILE)},
        auth=auth_config,
        target_tenant="tenant-1",
    )
    with TestClient(app) as client:
        seed.assert_called_once_with(session, "tenant-1", "a", "device")
        assert client.get("/v1/actions/missing").status_code == 401
        assert client.post("/v1/actions", content=b"not-json").status_code == 401
        assert (
            client.get("/v1/actions/missing", headers={"Authorization": "Bearer bad"}).status_code
            == 401
        )
        invalid = client.post("/v1/actions", headers=_HEADERS, json={"unknown": _TOKEN})
        assert invalid.status_code == 422
        assert _TOKEN not in invalid.text
        assert client.post("/v1/actions", headers=_FOREIGN, json=_BODY).status_code == 403
        assert (
            client.post(
                "/v1/actions",
                headers=_HEADERS,
                json={
                    "definition": _DEFINITION,
                    "payload": {
                        "device": "ungranted",
                        "config": {
                            "mode": "eco",
                            "interval_s": 30,
                        },
                    },
                },
            ).status_code
            == 403
        )
        assert not actions
        response = client.post("/v1/actions", headers=_HEADERS, json=_BODY)
        assert response.status_code == 202, response.text
        assert order[-1] == "workflow"
        route = f"/v1/actions/{response.json()['action_id']}"
        mine = client.get(route, headers=_HEADERS)
        assert mine.status_code == 200
        assert mine.json()["lifecycle"] == "START_REQUESTED"
        assert len(mine.json()["events"]) == 2
        foreign = client.get(route, headers=_FOREIGN)
        unknown = client.get("/v1/actions/missing", headers=_FOREIGN)
        assert foreign.status_code == unknown.status_code == 404
        assert foreign.json() == unknown.json()

        # Simulate reading this action after its definition was removed at deployment.
        key = ("tenant-1", response.json()["action_id"])
        actions[key] = replace(actions[key], definition_name="retired-definition")
        unavailable = client.get(route, headers=_HEADERS)
        assert unavailable.status_code == 500
        assert unavailable.json() == {"detail": "Internal server error"}


def test_environment_requires_target_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("ACTRAFORGE_TARGET_TENANT", raising=False)
    with (
        pytest.raises(KeyError, match="ACTRAFORGE_TARGET_TENANT"),
        TestClient(api.app),
    ):
        pytest.fail("API started without a target tenant")


def test_environment_rejects_empty_target_tenant(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("ACTRAFORGE_TARGET_TENANT", "")
    with (
        pytest.raises(ValueError, match="ACTRAFORGE_TARGET_TENANT must not be empty"),
        TestClient(api.app),
    ):
        pytest.fail("API started with an empty target tenant")
