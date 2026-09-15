"""Recover committed requests after fresh service observations and restart."""

import copy
import json

import pytest

from agentic_task.coordination import InMemoryCoordinationBackend
from tests.test_coordination import PROJECT, _actor, _backend


@pytest.mark.parametrize(
    "refreshed",
    [{"verified_at": 101}, {"expires_at": 401}, {"verified_at": 101, "expires_at": 401}],
)
def test_start_session_lost_response_replays_after_restart(refreshed: dict[str, int]) -> None:
    backend, clock = _backend()
    request = {
        "request_id": "lost-start-response",
        "session_id": "replacement-session-a",
        "project_id": PROJECT,
        "agent_principal_id": "agent-a",
        "credential_id": "credential-a",
        "clone_id": "clone-a",
        "worktree_id": "main-worktree",
        "roles": ["proposer"],
        "runtime": "codex",
        "model": "model-a",
        "_service_policy_evidence": {
            "policy_hash": "a" * 64, "verified_at": 100, "expires_at": 400,
        },
    }
    original = backend.start_session(request)
    assert original["ok"]
    persisted = json.loads(json.dumps(backend.export_state()))
    restored = InMemoryCoordinationBackend.from_state(persisted, clock=clock)
    retry = copy.deepcopy(request)
    retry["_service_policy_evidence"].update(refreshed)

    assert restored.start_session(retry) == original
    # Do not create another session/audit event or replace the original proof.
    assert restored.export_state() == persisted


def _request(operation: str) -> dict:
    request = {
        **_actor("session-a"),
        "request_id": "lost-core-response",
        "_service_policy_evidence": {
            "policy_hash": "a" * 64,
            "verified_at": 100,
            "expires_at": 400,
            "nested": {"verified_at": 100},
        },
        "_authenticated_actor": {"session_id": "session-a"},
        "client_flag": True,
    }
    if operation == "claim":
        request.update(task_id="recoverable", paths=["src/a.py", "src/b.py"], lease_seconds=60)
    elif operation == "send_message":
        request.update(
            recipient_agent_principal_id="agent-b", kind="coordination",
            payload={"summary": "Ready for review"},
        )
    return request


@pytest.mark.parametrize("operation", ["claim", "send_message", "heartbeat", "stop_session"])
def test_core_lost_response_replays_without_new_effects(operation: str) -> None:
    backend, clock = _backend()
    request = _request(operation)
    original = getattr(backend, operation)(request)
    assert original["ok"]
    persisted = json.loads(json.dumps(backend.export_state()))
    restored = InMemoryCoordinationBackend.from_state(persisted, clock=clock)
    retry = copy.deepcopy(request)
    retry["_service_policy_evidence"].update(verified_at=101, expires_at=401)

    assert getattr(restored, operation)(retry) == original
    # Includes raw proof, messages, lease expiry/fence, sessions and audit.
    assert restored.export_state() == persisted


@pytest.mark.parametrize(
    "change",
    ["actor", "policy", "nested_time", "client_type", "path_order", "operation"],
)
def test_refreshed_observation_does_not_hide_a_different_request(change: str) -> None:
    backend, _ = _backend()
    request = _request("claim")
    assert backend.claim(request)["ok"]
    before = backend.export_state()
    retry = copy.deepcopy(request)
    retry["_service_policy_evidence"].update(verified_at=101, expires_at=401)
    if change == "actor":
        retry["_authenticated_actor"]["session_id"] = "session-b"
    elif change == "policy":
        retry["_service_policy_evidence"]["policy_hash"] = "b" * 64
    elif change == "nested_time":
        retry["_service_policy_evidence"]["nested"]["verified_at"] = 101
    elif change == "client_type":
        retry["client_flag"] = 1
    elif change == "path_order":
        retry["paths"].reverse()
    method = backend.renew if change == "operation" else backend.claim
    assert method(retry)["error"]["code"] == "idempotency_conflict"
    assert backend.export_state() == before


def test_replayed_claim_cannot_restore_expired_write_authority() -> None:
    backend, clock = _backend()
    request = _request("claim")
    original = backend.claim(request)
    assert original["ok"]
    before = backend.export_state()
    clock.advance(61)
    retry = copy.deepcopy(request)
    retry["_service_policy_evidence"].update(verified_at=161, expires_at=461)
    assert backend.claim(retry) == original
    assert backend.export_state() == before
    authorization = backend.authorize_write({
        **_actor("session-a"), "task_id": "recoverable", "paths": ["src/a.py"],
        "fencing_token": original["claim"]["fencing_token"],
    })
    assert not authorization["ok"]
    assert authorization["error"]["code"] == "lease_expired"
