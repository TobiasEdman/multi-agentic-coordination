"""Authorization cost must not depend on unrelated coordination history."""

from __future__ import annotations

from typing import Any

import pytest

from agentic_task.approval import ApprovalError
from tests.test_governance_backend import Fixture


def heartbeat(source: Any) -> Any:
    actor = source.actor("correct")
    identity = source.identities["correct"]
    return {
        **actor,
        "request_id": "narrow-heartbeat",
        "idempotency_key": "narrow-heartbeat",
        "require_session_binding": True,
        "clone_id": "clone-correct",
        "worktree_id": "main",
        "runtime": identity.runtime,
        "model": identity.model,
        "roles": ["correctness"],
    }


def forbid_export(monkeypatch: Any, core: Any) -> None:
    def forbidden() -> Any:
        raise AssertionError("authorization copied all coordination state")

    monkeypatch.setattr(core, "export_state", forbidden)


def test_actor_and_strict_heartbeat_do_not_export_unrelated_history(monkeypatch: Any) -> None:
    source = Fixture()
    core = source.backend._coordination
    # Neither JSON serialization nor copying unrelated archived content is allowed.
    sentinel = object()
    core._audit_events.extend([sentinel] * 10000)
    core._idempotency["unrelated-history"] = sentinel
    forbid_export(monkeypatch, core)
    assert source.backend._trusted_actor(source.actor("correct")).principal_id == "agent-correct"
    result = source.backend.heartbeat(heartbeat(source))
    assert result["ok"], result
    assert result["session_binding"]["session_id"] == "session-correct"
    assert core._idempotency["unrelated-history"] is sentinel
    assert core._audit_events[-2] is sentinel


def test_strict_heartbeat_uses_one_detached_context(monkeypatch: Any) -> None:
    source = Fixture()
    core = source.backend._coordination
    calls = []
    lookup = core.authorization_context

    def observed(principal_id: str, session_id: str) -> Any:
        calls.append((principal_id, session_id))
        return lookup(principal_id, session_id)

    monkeypatch.setattr(core, "authorization_context", observed)
    forbid_export(monkeypatch, core)
    assert source.backend.heartbeat(heartbeat(source))["ok"]
    assert calls == [("agent-correct", "session-correct")]


def test_context_is_detached_and_does_not_expose_other_identities() -> None:
    source = Fixture()
    core = source.backend._coordination
    first = core.authorization_context("agent-correct", "session-correct")
    assert set(first) == {"identity", "session", "session_credential_revoked"}
    assert first["identity"]["agent_principal_id"] == "agent-correct"
    assert first["session"]["session_id"] == "session-correct"
    assert first["session_credential_revoked"] is False
    first["identity"]["roles"].append("integration")
    first["session"]["roles"].append("integration")
    first["session"]["status"] = "stopped"
    current = core.authorization_context("agent-correct", "session-correct")
    assert current["session"]["roles"] == ["correctness"]
    assert current["identity"]["roles"] == ["correctness"]
    assert current["session"]["status"] == "active"
    missing = core.authorization_context("missing", "missing")
    assert missing == {"identity": None, "session": None, "session_credential_revoked": False}


@pytest.mark.parametrize(
    "change,error",
    [
        ("revoked", "credential_revoked"),
        ("expired", "session_expired"),
        ("inactive", "session_inactive"),
        ("wrong_device", "session_identity_mismatch"),
        ("wrong_runtime", "session_identity_mismatch"),
        ("wrong_roles", "role_denied"),
    ],
)
def test_lookup_preserves_authority_refusals(monkeypatch: Any, change: str, error: str) -> None:
    source = Fixture()
    core = source.backend._coordination
    if change == "revoked":
        core._revoked_credentials.add("credential-correct")
    elif change == "expired":
        source.clock.advance(3601)
    else:
        field, value = {
            "inactive": ("status", "stopped"),
            "wrong_device": ("device_id", "other"),
            "wrong_runtime": ("runtime", "codex"),
            "wrong_roles": ("roles", ["monitor"]),
        }[change]
        core._sessions["session-correct"][field] = value
    forbid_export(monkeypatch, core)
    with pytest.raises(ApprovalError) as caught:
        source.backend._trusted_actor(source.actor("correct"))
    assert caught.value.code == error
    result = source.backend.heartbeat(heartbeat(source))
    assert result["ok"] is False and result["error"]["code"] == error


def test_client_cannot_supply_authorization_context(monkeypatch: Any) -> None:
    source = Fixture()
    result = source.backend.heartbeat(
        {**heartbeat(source), "authorization_context": {"session": {}}}
    )
    assert result["ok"] is False and result["error"]["code"] == "unknown_request_field"
