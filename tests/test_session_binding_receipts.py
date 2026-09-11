"""Bound session renewal resists omitted assertions and per-response downgrades."""

from __future__ import annotations

from dataclasses import replace
import json
from typing import Any

import pytest

from agentic_task.pilot_watcher import (
    WatcherConfigurationError,
    WatcherSessionError,
    _SessionLease,
    _RenewingDeliveryClient,
    build_watcher,
)
from agentic_task.remote import RemoteAPIError
from tests.test_pilot_watcher import FakeBackend, environment
from tests.test_watcher_sessions import remote_runtime as remote_runtime


def strict_request(env: Any) -> Any:
    lease = _SessionLease(None, env)
    return {**lease.binding, "require_session_binding": True}


def test_capabilities_distinguish_legacy_from_binding_receipts(remote_runtime: Any) -> None:
    _, _, remote, _, _, _ = remote_runtime
    features = remote.capabilities()["features"]
    assert features["session_binding_receipts"] is True
    assert features["legacy_session_heartbeat"] is True
    assert features.get("bound_session_heartbeat") is not True
    legacy = remote.heartbeat({})
    assert legacy["ok"] and "session_binding" not in legacy


@pytest.mark.parametrize("missing", ["all", "clone_id", "worktree_id", "runtime", "model", "roles"])
def test_strict_heartbeat_requires_every_assertion(remote_runtime: Any, missing: str) -> None:
    _, backend, remote, env, identity, _ = remote_runtime
    before = backend.export_state()["coordination"]["sessions"][identity.session_id]
    request = strict_request(env)
    if missing == "all":
        request = {"require_session_binding": True}
    else:
        del request[missing]
    with pytest.raises(RemoteAPIError) as error:
        remote.heartbeat(request)
    assert error.value.code == "session_binding_required"
    assert backend.export_state()["coordination"]["sessions"][identity.session_id] == before


@pytest.mark.parametrize(
    "field,value",
    [
        ("clone_id", "other-clone"),
        ("worktree_id", "other-worktree"),
        ("runtime", "codex"),
        ("model", "other-model"),
        ("roles", ["monitor"]),
    ],
)
def test_wrong_assertion_has_specific_binding_error(
    remote_runtime: Any, field: str, value: Any
) -> None:
    _, _, remote, env, _, _ = remote_runtime
    with pytest.raises(RemoteAPIError) as error:
        remote.heartbeat({**strict_request(env), field: value})
    assert error.value.code == "session_binding_mismatch"


@pytest.mark.parametrize("wrong_config", [False, True])
def test_body_normalizer_cannot_make_watcher_adopt_unbound_session(
    remote_runtime: Any, wrong_config: bool
) -> None:
    _, backend, remote, env, _, _ = remote_runtime
    transport = remote._transport

    class NormalizeBody:
        def send(self, request: Any) -> Any:
            if request.url.endswith("/heartbeat"):
                body = json.loads(request.body)
                for field in (
                    "clone_id",
                    "worktree_id",
                    "runtime",
                    "model",
                    "roles",
                    "require_session_binding",
                ):
                    body.pop(field, None)
                request = replace(request, body=json.dumps(body).encode())
            return transport.send(request)

    remote._transport = NormalizeBody()
    if wrong_config:
        env = {**env, "AGENTIC_WATCHER_RUNTIME": "codex", "AGENTIC_WATCHER_MODEL": "wrong-model"}
    with pytest.raises(WatcherSessionError):
        build_watcher(env, backend=remote)
    assert backend.capabilities()["features"]["live_watcher_sessions"] == []


@pytest.mark.parametrize(
    "field,value",
    [
        ("session_id", "different-session"),
        ("credential_id", "different-credential"),
        ("agent_principal_id", "different-agent"),
        ("human_principal_id", "different-human"),
        ("device_id", "different-device"),
        ("delegation_root_id", "different-root"),
        ("project_id", "different-project"),
        ("runtime", "codex"),
        ("request_id", "previous-request"),
        ("schema_version", "unknown"),
        ("roles", ["monitor"]),
    ],
)
def test_each_renewal_checks_receipt_after_capabilities_cached(
    remote_runtime: Any, monkeypatch: Any, field: str, value: Any
) -> None:
    _, _, remote, env, _, _ = remote_runtime
    lease = _SessionLease(remote, env)
    lease.bootstrap()
    heartbeat = remote.heartbeat

    def altered(request: Any) -> Any:
        result = dict(heartbeat(request))
        result["session_binding"] = {**result.get("session_binding", {}), field: value}
        return result

    monkeypatch.setattr(remote, "heartbeat", altered)
    with pytest.raises(WatcherSessionError):
        lease.renew()


def test_receipt_removal_after_successful_bootstrap_is_refused(
    remote_runtime: Any, monkeypatch: Any
) -> None:
    _, _, remote, env, _, _ = remote_runtime
    lease = _SessionLease(remote, env)
    lease.bootstrap()
    heartbeat = remote.heartbeat

    def stripped(request: Any) -> Any:
        result = dict(heartbeat(request))
        result.pop("session_binding", None)
        return result

    monkeypatch.setattr(remote, "heartbeat", stripped)
    with pytest.raises(WatcherSessionError):
        lease.renew()


def test_old_ambiguous_capability_is_not_sufficient(tmp_path: Any) -> None:
    class OldServer(FakeBackend):
        def capabilities(self) -> Any:
            return {"features": {"bound_session_heartbeat": True}}

    backend = OldServer()
    with pytest.raises(WatcherConfigurationError):
        build_watcher(environment(tmp_path), backend=backend)
    assert backend.sessions == []


@pytest.mark.parametrize("operation", ["read_deliveries", "acknowledge_delivery"])
def test_credential_switch_after_renewal_cannot_change_delivery_actor(
    remote_runtime: Any, monkeypatch: Any, operation: str
) -> None:
    _, backend, remote, env, identity, provision = remote_runtime
    lease = _SessionLease(remote, env)
    lease.bootstrap()
    session = dict(backend.export_state()["coordination"]["sessions"][identity.session_id])
    assert backend.start_session(
        {**session, "request_id": "replacement-start", "session_id": "replacement"}
    )["ok"]
    heartbeat = remote.heartbeat

    def switch(request: Any) -> Any:
        result = heartbeat(request)
        provision("replacement")
        return result

    monkeypatch.setattr(remote, "heartbeat", switch)
    # Switch immediately after a fresh forced renewal. Poll/ACK must still
    # reject the changed credential even though another renewal is not due.
    lease.renew()
    client = _RenewingDeliveryClient(lease)
    with pytest.raises(RemoteAPIError) as error:
        getattr(client, operation)(
            {
                "project_id": lease.binding["project_id"],
                **(
                    {"delivery_id": "message", "delivery_signature": "signature"}
                    if operation == "acknowledge_delivery"
                    else {}
                ),
            }
        )
    assert error.value.code == "identity_binding_mismatch"
    assert backend.capabilities()["features"]["live_watcher_sessions"] == []


@pytest.mark.parametrize("value", [None, "true", 1, []])
def test_binding_mode_rejects_non_boolean(remote_runtime: Any, value: Any) -> None:
    _, _, remote, env, _, _ = remote_runtime
    with pytest.raises(RemoteAPIError) as error:
        remote.heartbeat({**strict_request(env), "require_session_binding": value})
    assert error.value.code == "invalid_request"


@pytest.mark.parametrize(
    "field,value",
    [
        ("status", "stopped"),
        ("runtime", "codex"),
        ("started_at", "invalid"),
        ("device_id", ""),
        ("roles", []),
    ],
)
def test_bootstrap_checks_complete_start_response(
    remote_runtime: Any, monkeypatch: Any, field: str, value: Any
) -> None:
    _, backend, remote, env, _, provision = remote_runtime
    provision("fresh-session")
    start = remote.start_session

    def altered(request: Any) -> Any:
        result = dict(start(request))
        result["session"] = {**result["session"], field: value}
        return result

    monkeypatch.setattr(remote, "start_session", altered)
    with pytest.raises(WatcherSessionError):
        build_watcher(env, backend=remote)
    assert backend.capabilities()["features"]["live_watcher_sessions"] == []


@pytest.mark.parametrize("field", ["expires_at", "server_time", "session_id"])
def test_receipt_must_match_returned_lease(
    remote_runtime: Any, monkeypatch: Any, field: str
) -> None:
    _, _, remote, env, _, _ = remote_runtime
    lease = _SessionLease(remote, env)
    lease.bootstrap()
    heartbeat = remote.heartbeat

    def altered(request: Any) -> Any:
        result = dict(heartbeat(request))
        result[field] = "different-returned-value"
        return result

    monkeypatch.setattr(remote, "heartbeat", altered)
    with pytest.raises(WatcherSessionError):
        lease.renew()


@pytest.mark.parametrize(
    "field,value", [("status", "stopped"), ("started_at", "2020-01-01T00:00:00Z")]
)
def test_receipt_preserves_active_session_generation(
    remote_runtime: Any, monkeypatch: Any, field: str, value: Any
) -> None:
    _, _, remote, env, _, _ = remote_runtime
    lease = _SessionLease(remote, env)
    lease.bootstrap()
    heartbeat = remote.heartbeat

    def altered(request: Any) -> Any:
        result = dict(heartbeat(request))
        result["session_binding"] = {**result["session_binding"], field: value}
        return result

    monkeypatch.setattr(remote, "heartbeat", altered)
    with pytest.raises(WatcherSessionError):
        lease.renew()


@pytest.mark.parametrize(
    "field", ["agent_principal_id", "human_principal_id", "device_id", "delegation_root_id"]
)
def test_rebootstrap_cannot_switch_principal(
    remote_runtime: Any, monkeypatch: Any, field: str
) -> None:
    _, _, remote, env, _, provision = remote_runtime
    lease = _SessionLease(remote, env)
    lease.bootstrap()
    provision("replacement")
    start = remote.start_session

    def altered(request: Any) -> Any:
        result = dict(start(request))
        result["session"] = {**result["session"], field: "another-identity"}
        return result

    monkeypatch.setattr(remote, "start_session", altered)
    with pytest.raises(WatcherSessionError):
        lease.bootstrap()
