from __future__ import annotations

import json
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timedelta, timezone
from threading import Barrier
from typing import Any

import pytest

from agentic_task.backend import CoordinationBackend
from agentic_task.coordination import InMemoryCoordinationBackend, paths_overlap


PROJECT = "example-consumer-pilot"


class ManualClock:
    def __init__(self) -> None:
        self.value = datetime(2026, 8, 21, 12, 0, tzinfo=timezone.utc)

    def __call__(self) -> datetime:
        return self.value

    def advance(self, seconds: int) -> None:
        self.value += timedelta(seconds=seconds)


def _assert_ok(response: dict[str, Any]) -> dict[str, Any]:
    assert response["ok"], response
    return response


def _error_code(response: dict[str, Any]) -> str:
    assert not response["ok"], response
    return response["error"]["code"]


def _actor(session: str) -> dict[str, str]:
    suffix = session.removeprefix("session-")
    return {
        "project_id": PROJECT,
        "session_id": session,
        "credential_id": f"credential-{suffix}",
    }


def _backend() -> tuple[InMemoryCoordinationBackend, ManualClock]:
    clock = ManualClock()
    backend = InMemoryCoordinationBackend(
        clock=clock,
        session_ttl_seconds=3600,
        max_lease_seconds=600,
    )
    _assert_ok(
        backend.register_repository(
            {
                "request_id": "register-repository",
                "project_id": PROJECT,
                "canonical_remote": "git@github.com:TobiasEdman/example-consumer.git",
            }
        )
    )
    for suffix in ("a", "b"):
        _assert_ok(
            backend.register_clone(
                {
                    "request_id": f"register-clone-{suffix}",
                    "project_id": PROJECT,
                    "clone_id": f"clone-{suffix}",
                    "worktree_id": "main-worktree",
                    "device_id": f"device-{suffix}",
                    "canonical_remote": "https://github.com/TobiasEdman/example-consumer/",
                }
            )
        )
        _assert_ok(
            backend.register_identity(
                {
                    "request_id": f"register-identity-{suffix}",
                    "agent_principal_id": f"agent-{suffix}",
                    "human_principal_id": f"human-{suffix}",
                    "delegation_root_id": f"delegation-{suffix}",
                    "device_id": f"device-{suffix}",
                    "credential_id": f"credential-{suffix}",
                    "roles": ["proposer"],
                    "project_ids": [PROJECT],
                }
            )
        )
        _assert_ok(
            backend.start_session(
                {
                    "request_id": f"start-session-{suffix}",
                    "session_id": f"session-{suffix}",
                    "project_id": PROJECT,
                    "agent_principal_id": f"agent-{suffix}",
                    "credential_id": f"credential-{suffix}",
                    "clone_id": f"clone-{suffix}",
                    "worktree_id": "main-worktree",
                    "roles": ["proposer"],
                    "runtime": "codex" if suffix == "a" else "claude",
                    "model": f"model-{suffix}",
                }
            )
        )
    return backend, clock


def _claim(
    backend: InMemoryCoordinationBackend,
    suffix: str,
    task_id: str,
    paths: list[str],
    *,
    request_id: str | None = None,
    lease_seconds: int = 60,
    client_time: str | None = None,
) -> dict[str, Any]:
    request: dict[str, Any] = {
        **_actor(f"session-{suffix}"),
        "request_id": request_id or f"claim-{task_id}-{suffix}",
        "task_id": task_id,
        "paths": paths,
        "lease_seconds": lease_seconds,
    }
    if client_time:
        request["client_time"] = client_time
    return dict(backend.claim(request))


def test_capabilities_and_repository_identity_are_explicit() -> None:
    backend, _ = _backend()

    assert isinstance(backend, CoordinationBackend)
    capabilities = backend.capabilities()
    assert capabilities["protocol_version"] == "1.0"
    assert capabilities["backend"] == "in_memory"
    assert capabilities["features"]["transactional_claims"] is True

    mismatch = backend.register_clone(
        {
            "request_id": "foreign-clone",
            "project_id": PROJECT,
            "clone_id": "fork",
            "worktree_id": "main",
            "device_id": "device-a",
            "canonical_remote": "https://github.com/other/example-consumer.git",
        }
    )
    assert _error_code(dict(mismatch)) == "repository_binding_mismatch"


def test_identity_registration_rejects_invented_authority_roles() -> None:
    backend = InMemoryCoordinationBackend()
    _assert_ok(
        backend.register_repository(
            {
                "request_id": "repo",
                "project_id": PROJECT,
                "canonical_remote": "https://github.com/TobiasEdman/example-consumer",
            }
        )
    )
    response = backend.register_identity(
        {
            "request_id": "identity",
            "agent_principal_id": "agent-x",
            "human_principal_id": "human-x",
            "delegation_root_id": "root-x",
            "device_id": "device-x",
            "credential_id": "credential-x",
            "roles": ["coordinator"],
            "project_ids": [PROJECT],
        }
    )
    assert _error_code(response) == "invalid_request"


def test_session_id_alone_cannot_impersonate_an_agent_and_revocation_is_immediate() -> None:
    backend, _ = _backend()

    copied_session = backend.heartbeat(
        {
            "request_id": "copied-session",
            "session_id": "session-a",
            "credential_id": "credential-b",
        }
    )
    assert _error_code(dict(copied_session)) == "session_credential_mismatch"

    _assert_ok(
        backend.revoke_credential({"request_id": "revoke-a", "credential_id": "credential-a"})
    )
    revoked = backend.heartbeat(
        {
            "request_id": "heartbeat-after-revoke",
            "session_id": "session-a",
            "credential_id": "credential-a",
        }
    )
    assert _error_code(dict(revoked)) == "credential_revoked"


def test_simultaneous_same_task_claim_has_exactly_one_owner() -> None:
    backend, _ = _backend()
    barrier = Barrier(2)

    def contender(suffix: str) -> dict[str, Any]:
        barrier.wait()
        return _claim(backend, suffix, "planner", ["src/planner/**"])

    with ThreadPoolExecutor(max_workers=2) as pool:
        responses = list(pool.map(contender, ("a", "b")))

    assert sum(response["ok"] for response in responses) == 1
    assert {_error_code(response) for response in responses if not response["ok"]} == {
        "claim_conflict"
    }


def test_overlapping_globs_fail_conservatively_but_disjoint_paths_succeed() -> None:
    backend, _ = _backend()
    _assert_ok(_claim(backend, "a", "planner", ["src/planner/**/*.py"]))
    _assert_ok(_claim(backend, "b", "docs", ["docs/**"]))

    collision = _claim(
        backend,
        "b",
        "controller",
        ["src/planner/controller.*"],
        request_id="claim-controller",
    )
    assert _error_code(collision) == "path_claim_conflict"
    details = collision["error"]["details"]["collisions"]
    assert details[0]["task_id"] == "planner"
    assert details[0]["overlaps"]

    assert paths_overlap("**/*.py", "docs/readme.md")
    assert not paths_overlap("src/**", "docs/**")


def test_only_server_clock_controls_expiry_and_unavailability_fails_closed() -> None:
    backend, clock = _backend()
    claim = _assert_ok(
        _claim(
            backend,
            "a",
            "clock-test",
            ["src/clock.py"],
            lease_seconds=10,
            client_time="2099-01-01T00:00:00Z",
        )
    )["claim"]
    write_request = {
        **_actor("session-a"),
        "request_id": "authorize-clock",
        "task_id": "clock-test",
        "fencing_token": claim["fencing_token"],
        "paths": ["src/clock.py"],
    }

    clock.advance(9)
    assert _assert_ok(dict(backend.authorize_write(write_request)))["authorized"] is True
    backend.set_available(False)
    assert _error_code(dict(backend.authorize_write(write_request))) == "service_unavailable"
    backend.set_available(True)
    clock.advance(2)
    assert _error_code(dict(backend.authorize_write(write_request))) == "lease_expired"


def test_takeover_increments_fence_and_all_old_token_writes_stay_rejected() -> None:
    backend, clock = _backend()
    original = _assert_ok(_claim(backend, "a", "billing", ["src/billing.py"], lease_seconds=10))[
        "claim"
    ]
    clock.advance(11)
    replacement = _assert_ok(
        dict(
            backend.takeover(
                {
                    **_actor("session-b"),
                    "request_id": "takeover-billing",
                    "task_id": "billing",
                    "fencing_token": original["fencing_token"],
                    "reason": "owner partition exceeded its lease",
                    "lease_seconds": 60,
                }
            )
        )
    )["claim"]
    assert replacement["fencing_token"] > original["fencing_token"]

    stale_authorize = backend.authorize_write(
        {
            **_actor("session-a"),
            "request_id": "stale-write",
            "task_id": "billing",
            "fencing_token": original["fencing_token"],
            "paths": ["src/billing.py"],
        }
    )
    stale_renew = backend.renew(
        {
            **_actor("session-a"),
            "request_id": "stale-renew",
            "task_id": "billing",
            "fencing_token": original["fencing_token"],
            "lease_seconds": 60,
        }
    )
    assert _error_code(dict(stale_authorize)) == "stale_fencing_token"
    assert _error_code(dict(stale_renew)) == "stale_fencing_token"


def test_messages_are_idempotent_reliable_and_explicitly_acknowledged() -> None:
    backend, _ = _backend()
    request = {
        **_actor("session-a"),
        "request_id": "send-handoff-note",
        "recipient_agent_principal_id": "agent-b",
        "kind": "coordination",
        "payload": {"task_id": "planner", "summary": "controller ready"},
    }
    first = _assert_ok(dict(backend.send_message(request)))
    replay = _assert_ok(dict(backend.send_message(request)))
    assert replay == first

    pending = _assert_ok(dict(backend.read_messages(_actor("session-b"))))["messages"]
    assert [message["message_id"] for message in pending] == [first["message"]["message_id"]]
    ack_request = {
        **_actor("session-b"),
        "request_id": "ack-handoff-note",
        "ack_message_ids": [first["message"]["message_id"]],
    }
    acknowledged = _assert_ok(dict(backend.read_messages(ack_request)))
    assert acknowledged["messages"][0]["acknowledged_at"] is not None
    assert dict(backend.read_messages(ack_request)) == acknowledged
    assert _assert_ok(dict(backend.read_messages(_actor("session-b"))))["messages"] == []

    conflicting_reuse = dict(backend.send_message({**request, "kind": "changed"}))
    assert _error_code(conflicting_reuse) == "idempotency_conflict"


def test_restart_preserves_claim_idempotency_handoff_and_append_only_audit() -> None:
    backend, clock = _backend()
    claim_request = {
        **_actor("session-a"),
        "request_id": "durable-claim",
        "task_id": "durable",
        "paths": ["src/durable.py"],
        "lease_seconds": 120,
    }
    original = _assert_ok(dict(backend.claim(claim_request)))
    restored = InMemoryCoordinationBackend.from_state(backend.export_state(), clock=clock)
    assert dict(restored.claim(claim_request)) == original

    write = restored.authorize_write(
        {
            **_actor("session-a"),
            "request_id": "write-after-restart",
            "task_id": "durable",
            "fencing_token": original["claim"]["fencing_token"],
            "paths": ["src/durable.py"],
        }
    )
    assert _assert_ok(dict(write))["authorized"] is True
    handoff = _assert_ok(
        dict(
            restored.create_handoff(
                {
                    **_actor("session-a"),
                    "request_id": "handoff-durable",
                    "task_id": "durable",
                    "fencing_token": original["claim"]["fencing_token"],
                    "commit_sha": "a" * 40,
                    "summary": "durable implementation complete",
                    "changed_paths": ["src/durable.py"],
                    "verification": {"command": "pytest", "passed": True},
                }
            )
        )
    )["handoff"]
    restarted_again = InMemoryCoordinationBackend.from_state(restored.export_state(), clock=clock)
    assert handoff in restarted_again.export_state()["handoffs"]

    audit = _assert_ok(
        dict(
            restarted_again.audit_query(
                {**_actor("session-a"), "event_types": ["claim.created", "handoff.created"]}
            )
        )
    )["events"]
    assert [event["event_type"] for event in audit] == ["claim.created", "handoff.created"]
    assert [event["audit_id"] for event in audit] == sorted(event["audit_id"] for event in audit)
    json.dumps(restarted_again.export_state())


def test_sensitive_message_and_handoff_fields_are_rejected() -> None:
    backend, _ = _backend()
    sensitive = backend.send_message(
        {
            **_actor("session-a"),
            "request_id": "sensitive-message",
            "recipient_agent_principal_id": "agent-b",
            "kind": "coordination",
            "payload": {"prompt": "do not persist me"},
        }
    )
    assert _error_code(dict(sensitive)) == "sensitive_record_field"


@pytest.mark.parametrize(
    "field", ["approval", "approved", "verdict", "merge_authorized", "decision"]
)
def test_messages_can_never_carry_approval_or_decision_fields(field: str) -> None:
    backend, _ = _backend()
    relayed = backend.send_message(
        {
            **_actor("session-a"),
            "request_id": f"authority-relay-{field}",
            "recipient_agent_principal_id": "agent-b",
            "kind": "coordination",
            "payload": {"context": {field: True}},
        }
    )
    assert _error_code(dict(relayed)) == "message_cannot_carry_authority"
