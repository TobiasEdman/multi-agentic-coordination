from __future__ import annotations

import asyncio
from collections.abc import Callable, Mapping
from dataclasses import dataclass
import json
from typing import Any
from urllib.parse import urlsplit

import pytest

from agentic_task.auth import CredentialIssuer, CredentialVerifier
from agentic_task.backend import PROTOCOL_VERSION
from agentic_task.remote import (
    BearerCredential,
    HTTPRequest,
    HTTPResponse,
    OPERATION_PATHS,
    READ_ONLY_OPERATIONS,
    RemoteAPIError,
    RemoteCoordinationBackend,
)
from agentic_task.service import CANONICAL_ROLES, ROLE_SCOPES, CoordinationASGIApp


KEY = b"service-test-signing-key-with-at-least-32-bytes"
NOW = 1_800_000_000.0
ORGANIZATION_ID = "pilot-org"
PROJECT_ID = "example-consumer-pilot"
POLICY_BINDING = {
    "organization_id": ORGANIZATION_ID,
    "project_id": PROJECT_ID,
    "canonical_remote": "https://github.com/TobiasEdman/example-consumer",
    "git_host_repository_id": "1000000001",
    "service_identity": "github-app:example-consumer-governance",
    "target_branch": "main",
    "policy_version": "2026-08-21.1",
    "policy_commit": "a" * 40,
    "policy_hash": "b" * 64,
}
POLICY_EVIDENCE = {
    **POLICY_BINDING,
    "active": True,
    "protected_branch_verified": True,
    "registration_matches": True,
    "verified_at": int(NOW),
    "expires_at": int(NOW) + 300,
}


class RecordingBackend:
    def __init__(self) -> None:
        self.calls: list[tuple[str, dict[str, Any]]] = []
        self.results: dict[str, Mapping[str, Any] | Exception] = {}

    def capabilities(self) -> Mapping[str, Any]:
        self.calls.append(("capabilities", {}))
        result = self.results.get("capabilities")
        if isinstance(result, Exception):
            raise result
        return result or {
            "backend": "recording",
            "features": {"server_clock": True},
            "operations": sorted(OPERATION_PATHS),
        }

    def __getattr__(self, name: str) -> Any:
        if name not in OPERATION_PATHS:
            raise AttributeError(name)

        def operation(request: Mapping[str, Any]) -> Mapping[str, Any]:
            copied = dict(request)
            self.calls.append((name, copied))
            result = self.results.get(name)
            if isinstance(result, Exception):
                raise result
            return result or {"ok": True, "operation": name, "received": copied}

        return operation


def issue_token(
    role: str,
    *,
    organization_id: str = ORGANIZATION_ID,
    project_id: str = PROJECT_ID,
    session_id: str = "session-1",
    expires_in: int = 300,
    submission_id: str | None = None,
    assignment_id: str | None = None,
) -> str:
    return CredentialIssuer(KEY, clock=lambda: NOW).issue(
        organization_id=organization_id,
        project_id=project_id,
        human_principal_id="human-tobias",
        agent_principal_id="agent-codex-1",
        delegation_root_id="root-codex-1",
        session_id=session_id,
        roles=[role],
        credential_id="credential-1",
        ttl_seconds=expires_in,
        submission_id=submission_id,
        assignment_id=assignment_id,
    )


def make_app(
    backend: RecordingBackend | None = None,
    *,
    policy_evidence_resolver: Callable[[], Mapping[str, Any]] | None = None,
    max_body_bytes: int = 1_048_576,
) -> tuple[CoordinationASGIApp, RecordingBackend]:
    selected = backend or RecordingBackend()
    return (
        CoordinationASGIApp(
            selected,  # type: ignore[arg-type]
            CredentialVerifier(KEY, clock=lambda: NOW),
            organization_id=ORGANIZATION_ID,
            project_id=PROJECT_ID,
            policy_binding=POLICY_BINDING,
            policy_evidence_resolver=(policy_evidence_resolver or (lambda: POLICY_EVIDENCE)),
            clock=lambda: NOW,
            max_body_bytes=max_body_bytes,
        ),
        selected,
    )


@dataclass(frozen=True)
class ASGIResponse:
    status: int
    headers: dict[str, str]
    body: dict[str, Any]
    raw_body: bytes


async def _asgi_request_async(
    app: CoordinationASGIApp,
    method: str,
    path: str,
    *,
    headers: list[tuple[bytes, bytes]],
    body: bytes = b"",
    chunks: int = 1,
) -> ASGIResponse:
    if chunks <= 1 or not body:
        incoming = [{"type": "http.request", "body": body, "more_body": False}]
    else:
        split_at = max(1, len(body) // chunks)
        pieces = [body[index : index + split_at] for index in range(0, len(body), split_at)]
        incoming = [
            {"type": "http.request", "body": piece, "more_body": index < len(pieces) - 1}
            for index, piece in enumerate(pieces)
        ]
    outgoing: list[dict[str, Any]] = []

    async def receive() -> dict[str, Any]:
        return incoming.pop(0)

    async def send(message: dict[str, Any]) -> None:
        outgoing.append(message)

    await app(
        {
            "type": "http",
            "asgi": {"version": "3.0"},
            "method": method,
            "path": path,
            "query_string": b"",
            "headers": headers,
        },
        receive,
        send,
    )
    start, response_body = outgoing
    raw_body = response_body["body"]
    return ASGIResponse(
        status=start["status"],
        headers={name.decode(): value.decode() for name, value in start["headers"]},
        body=json.loads(raw_body),
        raw_body=raw_body,
    )


def asgi_request(
    app: CoordinationASGIApp,
    method: str,
    path: str,
    *,
    token: str | None,
    body: Mapping[str, Any] | list[Any] | bytes | None = None,
    request_id: str = "request-1",
    protocol_version: str = PROTOCOL_VERSION,
    idempotency_key: str | None = None,
    extra_headers: list[tuple[bytes, bytes]] | None = None,
    content_type: str = "application/json",
    chunks: int = 1,
) -> ASGIResponse:
    headers = [
        (b"x-request-id", request_id.encode()),
        (b"x-agentic-protocol-version", protocol_version.encode()),
    ]
    if token is not None:
        headers.append((b"authorization", f"Bearer {token}".encode()))
    if method == "POST":
        headers.append((b"content-type", content_type.encode()))
    if idempotency_key is not None:
        headers.append((b"idempotency-key", idempotency_key.encode()))
    headers.extend(extra_headers or [])
    if isinstance(body, bytes):
        raw_body = body
    elif body is None:
        raw_body = b""
    else:
        raw_body = json.dumps(body, separators=(",", ":")).encode()
    return asyncio.run(
        _asgi_request_async(
            app,
            method,
            path,
            headers=headers,
            body=raw_body,
            chunks=chunks,
        )
    )


def operation_request(
    app: CoordinationASGIApp,
    operation: str,
    role: str,
    *,
    overrides: Mapping[str, Any] | None = None,
) -> ASGIResponse:
    request_id = f"request-{operation}"
    body: dict[str, Any] = {
        "protocol_version": PROTOCOL_VERSION,
        "request_id": request_id,
    }
    idempotency_key = None
    if operation not in READ_ONLY_OPERATIONS:
        idempotency_key = f"idempotency-{operation}"
        body["idempotency_key"] = idempotency_key
    if operation == "start_session":
        body["roles"] = [role]
    scoped = operation in {
        "record_review",
        "authorize_merge",
        "record_merge",
        "authorize_revert",
    }
    if scoped:
        body["submission_id"] = "submission-1"
        body["assignment_id"] = "assignment-1"
    body.update(overrides or {})
    return asgi_request(
        app,
        "POST",
        OPERATION_PATHS[operation],
        token=issue_token(
            role,
            submission_id="submission-1" if scoped else None,
            assignment_id="assignment-1" if scoped else None,
        ),
        body=body,
        request_id=request_id,
        idempotency_key=idempotency_key,
        chunks=3,
    )


def test_role_scopes_use_only_canonical_service_roles() -> None:
    assert CANONICAL_ROLES == {
        "proposer",
        "correctness",
        "security",
        "adjudicator",
        "integration",
        "monitor",
        "rollback",
    }
    assert set(ROLE_SCOPES) == set(OPERATION_PATHS)
    assert set().union(*ROLE_SCOPES.values()) == CANONICAL_ROLES
    assert ROLE_SCOPES["takeover"] == {"proposer", "rollback"}
    assert ROLE_SCOPES["audit_query"] == CANONICAL_ROLES


def test_capabilities_are_authenticated_and_remote_compatible() -> None:
    app, backend = make_app()
    response = asgi_request(
        app,
        "GET",
        "/v1/capabilities",
        token=issue_token("correctness"),
        request_id="capabilities-1",
    )

    assert response.status == 200
    assert response.body == {
        "ok": True,
        "data": {
            "backend": "recording",
            "features": {"server_clock": True},
            "operations": sorted(OPERATION_PATHS),
            "protocol_version": PROTOCOL_VERSION,
            "registration": {
                key: POLICY_EVIDENCE[key]
                for key in (
                    "organization_id",
                    "project_id",
                    "canonical_remote",
                    "git_host_repository_id",
                    "service_identity",
                    "target_branch",
                    "policy_version",
                    "policy_commit",
                    "policy_hash",
                    "active",
                )
            },
            "supported_protocol_versions": [PROTOCOL_VERSION],
        },
        "request_id": "capabilities-1",
        "protocol_version": PROTOCOL_VERSION,
    }
    assert response.headers["cache-control"] == "no-store"
    assert response.headers["content-type"] == "application/json"
    assert backend.calls == [("capabilities", {})]


def test_inactive_policy_allows_diagnostics_but_no_authority_operation() -> None:
    backend = RecordingBackend()
    evidence = {**POLICY_EVIDENCE, "active": False}
    app = CoordinationASGIApp(
        backend,  # type: ignore[arg-type]
        CredentialVerifier(KEY, clock=lambda: NOW),
        organization_id=ORGANIZATION_ID,
        project_id=PROJECT_ID,
        policy_binding=POLICY_BINDING,
        policy_evidence_resolver=lambda: evidence,
        clock=lambda: NOW,
    )
    capabilities = asgi_request(
        app,
        "GET",
        "/v1/capabilities",
        token=issue_token("proposer"),
        request_id="inactive-capabilities",
    )
    claim = operation_request(app, "claim", "proposer")
    assert capabilities.status == 200
    assert capabilities.body["data"]["registration"]["active"] is False
    assert claim.status == 409
    assert claim.body["error"]["code"] == "governance_inactive"
    assert backend.calls == [("capabilities", {})]


def test_runtime_policy_disable_applies_on_the_next_request() -> None:
    evidence = dict(POLICY_EVIDENCE)
    resolutions: list[dict[str, Any]] = []

    def resolve() -> Mapping[str, Any]:
        resolutions.append(dict(evidence))
        return evidence

    app, backend = make_app(policy_evidence_resolver=resolve)
    allowed = operation_request(app, "claim", "proposer")
    evidence["active"] = False
    disabled = operation_request(app, "claim", "proposer")

    assert allowed.status == 200
    assert disabled.status == 409
    assert disabled.body["error"]["code"] == "governance_inactive"
    assert len(resolutions) == 2
    assert [call[0] for call in backend.calls] == ["claim"]


@pytest.mark.parametrize(
    ("field", "replacement"),
    [
        ("organization_id", "other-org"),
        ("project_id", "other-project"),
        ("canonical_remote", "https://github.com/other/repository"),
        ("git_host_repository_id", "999"),
        ("service_identity", "github-app:other"),
        ("target_branch", "release"),
        ("policy_version", "2026-08-21.2"),
        ("policy_commit", "c" * 40),
        ("policy_hash", "d" * 64),
    ],
)
def test_policy_replacement_is_rejected_against_immutable_service_binding(
    field: str, replacement: str
) -> None:
    evidence = {**POLICY_EVIDENCE, field: replacement}
    app, backend = make_app(policy_evidence_resolver=lambda: evidence)

    response = operation_request(app, "claim", "proposer")

    assert response.status == 503
    assert response.body["error"]["code"] == "policy_binding_mismatch"
    assert backend.calls == []


@pytest.mark.parametrize(
    "evidence",
    [
        {**POLICY_EVIDENCE, "verified_at": int(NOW) - 301, "expires_at": int(NOW) + 1},
        {**POLICY_EVIDENCE, "expires_at": int(NOW)},
    ],
)
def test_stale_or_expired_policy_evidence_fails_closed(
    evidence: Mapping[str, Any],
) -> None:
    app, backend = make_app(policy_evidence_resolver=lambda: evidence)

    response = operation_request(app, "claim", "proposer")

    assert response.status == 503
    assert response.body["error"]["code"] == "policy_evidence_stale"
    assert backend.calls == []


@pytest.mark.parametrize("failure", [None, RuntimeError("database password")])
def test_missing_or_failing_policy_resolver_fails_closed_without_detail(
    failure: Exception | None,
) -> None:
    def resolve() -> Mapping[str, Any]:
        if failure is not None:
            raise failure
        return None  # type: ignore[return-value]

    app, backend = make_app(policy_evidence_resolver=resolve)
    response = operation_request(app, "claim", "proposer")

    assert response.status == 503
    assert response.body["error"]["code"] == "policy_evidence_unavailable"
    assert "database password" not in response.raw_body.decode()
    assert backend.calls == []


def test_capability_discovery_fails_closed_when_resolver_is_unavailable() -> None:
    calls = 0

    def resolve() -> Mapping[str, Any]:
        nonlocal calls
        calls += 1
        raise RuntimeError("database unavailable")

    app, backend = make_app(policy_evidence_resolver=resolve)
    response = asgi_request(
        app,
        "GET",
        "/v1/capabilities",
        token=issue_token("proposer"),
        request_id="capabilities-unavailable",
    )

    assert response.status == 503
    assert response.body["error"]["code"] == "policy_evidence_unavailable"
    assert calls == 1
    assert backend.calls == []


def test_policy_evidence_is_resolved_exactly_once_per_relevant_request() -> None:
    calls = 0

    def resolve() -> Mapping[str, Any]:
        nonlocal calls
        calls += 1
        return POLICY_EVIDENCE

    app, backend = make_app(policy_evidence_resolver=resolve)
    capabilities = asgi_request(
        app,
        "GET",
        "/v1/capabilities",
        token=issue_token("proposer"),
        request_id="resolve-capabilities",
    )
    claim = operation_request(app, "claim", "proposer")

    assert capabilities.status == claim.status == 200
    assert calls == 2
    assert [call[0] for call in backend.calls] == ["capabilities", "claim"]


@pytest.mark.parametrize(
    ("operation", "role"),
    [
        ("start_session", "proposer"),
        ("heartbeat", "correctness"),
        ("record_host_evidence", "correctness"),
        ("acceptance_snapshot", "correctness"),
        ("stop_session", "security"),
        ("claim", "proposer"),
        ("authorize_write", "rollback"),
        ("renew", "proposer"),
        ("release", "rollback"),
        ("takeover", "rollback"),
        ("send_message", "adjudicator"),
        ("read_messages", "integration"),
        ("create_handoff", "proposer"),
        ("submit_change", "rollback"),
        ("record_review", "security"),
        ("adjudicate", "adjudicator"),
        ("authorize_merge", "integration"),
        ("record_merge", "integration"),
        ("authorize_revert", "monitor"),
        ("audit_query", "rollback"),
        ("assignment_next", "correctness"),
        ("assignment_accept", "integration"),
        ("approval_status", "proposer"),
    ],
)
def test_every_canonical_operation_routes_with_its_role(operation: str, role: str) -> None:
    app, backend = make_app()
    response = operation_request(app, operation, role)

    assert response.status == 200
    assert response.body["ok"] is True
    assert response.body["data"]["ok"] is True
    assert response.body["data"]["operation"] == operation
    assert backend.calls[-1][0] == operation
    trusted = backend.calls[-1][1]
    assert trusted["organization_id"] == "pilot-org"
    assert trusted["project_id"] == PROJECT_ID
    assert trusted["session_id"] == "session-1"
    assert trusted["credential_id"] == "credential-1"
    assert trusted["agent_principal_id"] == "agent-codex-1"
    assert trusted["human_principal_id"] == "human-tobias"
    assert trusted["delegation_root_id"] == "root-codex-1"
    expected_actor = {
        "organization_id": ORGANIZATION_ID,
        "project_id": PROJECT_ID,
        "agent_principal_id": "agent-codex-1",
        "delegation_root_id": "root-codex-1",
        "session_id": "session-1",
        "credential_id": "credential-1",
        "human_principal_id": "human-tobias",
        "roles": [role],
    }
    if operation in {
        "record_review",
        "authorize_merge",
        "record_merge",
        "authorize_revert",
    }:
        expected_actor.update({"submission_id": "submission-1", "assignment_id": "assignment-1"})
        assert trusted["credential_submission_id"] == "submission-1"
        assert trusted["credential_assignment_id"] == "assignment-1"
    assert trusted["_authenticated_actor"] == expected_actor
    assert trusted["_service_policy_evidence"] == POLICY_EVIDENCE


def test_only_receiver_poll_carries_authenticated_bearer_expiry() -> None:
    app, backend = make_app()
    assert operation_request(app, "read_deliveries", "correctness").status == 200
    assert backend.calls[-1][1]["_authenticated_actor"]["credential_expires_at"] == int(NOW) + 300


def test_persisted_pre_upgrade_mutation_replays_through_current_service() -> None:
    from agentic_task.coordination import InMemoryCoordinationBackend
    from tests.test_governance_backend import Fixture

    source = Fixture()
    body = {"protocol_version": PROTOCOL_VERSION, "request_id": "pre-upgrade-heartbeat",
            "idempotency_key": "pre-upgrade-heartbeat"}
    # Explicit old transport shape: no credential_expires_at in the actor.
    legacy_request = {**body, **source.actor("proposer"), "_service_policy_evidence": POLICY_EVIDENCE}
    legacy_request["_authenticated_actor"].update(
        organization_id=ORGANIZATION_ID, project_id=PROJECT_ID,
    )
    original = source.backend.heartbeat(legacy_request)
    assert original["ok"]
    persisted = json.loads(json.dumps(source.backend.export_state()["coordination"]))
    restored = InMemoryCoordinationBackend.from_state(persisted, clock=source.clock)
    app, _ = make_app(restored)
    identity = source.identities["proposer"]
    token = CredentialIssuer(KEY, clock=lambda: NOW).issue(
        organization_id=ORGANIZATION_ID, project_id=PROJECT_ID,
        human_principal_id="human-proposer", agent_principal_id=identity.principal_id,
        delegation_root_id=identity.delegation_root_id, session_id=identity.session_id,
        roles=["proposer"], credential_id=identity.credential_id, ttl_seconds=300,
    )
    response = asgi_request(
        app, "POST", OPERATION_PATHS["heartbeat"], token=token, body=body,
        request_id=body["request_id"], idempotency_key=body["idempotency_key"],
    )
    assert response.status == 200, response.body
    assert response.body["data"] == {key: value for key, value in original.items() if key != "request_id"}
    assert restored.export_state() == persisted


@pytest.mark.parametrize(
    ("operation", "role"),
    [
        ("claim", "correctness"),
        ("takeover", "monitor"),
        ("record_review", "proposer"),
        ("adjudicate", "security"),
        ("authorize_merge", "correctness"),
        ("authorize_revert", "rollback"),
        ("assignment_next", "proposer"),
        ("assignment_accept", "proposer"),
    ],
)
def test_role_denial_happens_before_backend(operation: str, role: str) -> None:
    app, backend = make_app()
    response = operation_request(app, operation, role)

    assert response.status == 403
    assert response.body["error"]["code"] == "role_denied"
    assert backend.calls == []


@pytest.mark.parametrize(
    ("field", "spoofed"),
    [
        ("organization_id", "another-org"),
        ("project_id", "another-project"),
        ("human_principal_id", "human-colleague_b"),
        ("agent_principal_id", "agent-claude-9"),
        ("delegation_root_id", "another-root"),
        ("session_id", "another-session"),
        ("credential_id", "another-credential"),
    ],
)
def test_body_cannot_override_bearer_identity(field: str, spoofed: str) -> None:
    app, backend = make_app()
    response = operation_request(app, "claim", "proposer", overrides={field: spoofed})

    assert response.status == 403
    assert response.body["error"] == {
        "code": "identity_binding_mismatch",
        "message": f"{field} does not match the authenticated credential",
        "details": {"field": field},
    }
    assert backend.calls == []


@pytest.mark.parametrize(
    ("field", "value"),
    [
        ("organization_id", ORGANIZATION_ID),
        ("project_id", PROJECT_ID),
        ("human_principal_id", "human-tobias"),
        ("agent_principal_id", "agent-codex-1"),
        ("delegation_root_id", "root-codex-1"),
        ("session_id", "session-1"),
        ("credential_id", "credential-1"),
    ],
)
def test_body_may_repeat_exact_authenticated_identity_hint(field: str, value: str) -> None:
    app, backend = make_app()
    response = operation_request(
        app,
        "claim",
        "proposer",
        overrides={field: value},
    )

    assert response.status == 200
    assert backend.calls[-1][1][field] == value


def test_client_cannot_supply_reserved_authenticated_actor() -> None:
    app, backend = make_app()
    response = operation_request(
        app,
        "claim",
        "proposer",
        overrides={"_authenticated_actor": {"roles": ["integration"]}},
    )

    assert response.status == 400
    assert response.body["error"] == {
        "code": "invalid_request",
        "message": "_authenticated_actor is reserved for the service",
        "details": {"field": "_authenticated_actor"},
    }
    assert backend.calls == []


def test_gated_worker_action_requires_assignment_scoped_credential() -> None:
    app, backend = make_app()
    request_id = "unscoped-review"
    response = asgi_request(
        app,
        "POST",
        OPERATION_PATHS["record_review"],
        token=issue_token("correctness"),
        body={
            "protocol_version": PROTOCOL_VERSION,
            "request_id": request_id,
            "idempotency_key": request_id,
            "submission_id": "submission-1",
            "assignment_id": "assignment-1",
        },
        request_id=request_id,
        idempotency_key=request_id,
    )

    assert response.status == 403
    assert response.body["error"]["code"] == "assignment_scope_required"
    assert backend.calls == []


def test_assignment_scoped_credential_cannot_cross_submission() -> None:
    app, backend = make_app()
    request_id = "cross-assignment"
    response = asgi_request(
        app,
        "POST",
        OPERATION_PATHS["record_review"],
        token=issue_token(
            "correctness",
            submission_id="submission-1",
            assignment_id="assignment-1",
        ),
        body={
            "protocol_version": PROTOCOL_VERSION,
            "request_id": request_id,
            "idempotency_key": request_id,
            "submission_id": "submission-2",
            "assignment_id": "assignment-1",
        },
        request_id=request_id,
        idempotency_key=request_id,
    )

    assert response.status == 403
    assert response.body["error"]["code"] == "assignment_scope_mismatch"
    assert backend.calls == []


def test_client_cannot_supply_reserved_policy_evidence() -> None:
    app, backend = make_app()
    response = operation_request(
        app,
        "claim",
        "proposer",
        overrides={"_service_policy_evidence": {"active": True}},
    )
    assert response.status == 400
    assert response.body["error"]["code"] == "invalid_request"
    assert backend.calls == []


@pytest.mark.parametrize(
    "field",
    ["credential_submission_id", "credential_assignment_id"],
)
def test_client_cannot_supply_reserved_assignment_credential_fields(field: str) -> None:
    app, backend = make_app()
    response = operation_request(app, "claim", "proposer", overrides={field: "forged"})

    assert response.status == 400
    assert response.body["error"] == {
        "code": "invalid_request",
        "message": f"{field} is reserved for the service",
        "details": {"field": field},
    }
    assert backend.calls == []


@pytest.mark.parametrize(
    "field",
    ["_authenticated_actor_v2", "_service_policy_evidence_v2"],
)
def test_client_cannot_supply_future_reserved_internal_fields(field: str) -> None:
    app, backend = make_app()
    response = operation_request(app, "claim", "proposer", overrides={field: {}})

    assert response.status == 400
    assert response.body["error"]["code"] == "invalid_request"
    assert response.body["error"]["details"] == {"field": field}
    assert backend.calls == []


def test_foreign_project_and_expired_credentials_are_rejected_without_detail_leakage() -> None:
    app, backend = make_app()
    body = {
        "protocol_version": PROTOCOL_VERSION,
        "request_id": "foreign-1",
        "idempotency_key": "foreign-idempotency",
    }
    foreign = asgi_request(
        app,
        "POST",
        OPERATION_PATHS["claim"],
        token=issue_token("proposer", project_id="foreign-project"),
        body=body,
        request_id="foreign-1",
        idempotency_key="foreign-idempotency",
    )
    foreign_organization = asgi_request(
        app,
        "POST",
        OPERATION_PATHS["claim"],
        token=issue_token("proposer", organization_id="foreign-org"),
        body={**body, "request_id": "foreign-org-1"},
        request_id="foreign-org-1",
        idempotency_key="foreign-idempotency",
    )
    expired_token = issue_token("proposer", expires_in=1)
    expired_app = CoordinationASGIApp(
        backend,  # type: ignore[arg-type]
        CredentialVerifier(KEY, clock=lambda: NOW + 1),
        organization_id=ORGANIZATION_ID,
        project_id=PROJECT_ID,
        policy_binding=POLICY_BINDING,
        policy_evidence_resolver=lambda: POLICY_EVIDENCE,
        clock=lambda: NOW + 1,
    )
    expired = asgi_request(
        expired_app,
        "POST",
        OPERATION_PATHS["claim"],
        token=expired_token,
        body={
            "protocol_version": PROTOCOL_VERSION,
            "request_id": "expired-1",
            "idempotency_key": "expired-idempotency",
        },
        request_id="expired-1",
        idempotency_key="expired-idempotency",
    )

    assert foreign.status == foreign_organization.status == expired.status == 401
    assert foreign.body["error"] == foreign_organization.body["error"] == expired.body["error"]
    assert foreign.body["error"]["code"] == "authentication_failed"
    assert "foreign-project" not in foreign.raw_body.decode()
    assert backend.calls == []


def test_start_session_cannot_expand_credential_roles() -> None:
    app, backend = make_app()
    response = operation_request(
        app,
        "start_session",
        "proposer",
        overrides={"roles": ["proposer", "integration"]},
    )

    assert response.status == 403
    assert response.body["error"]["code"] == "role_denied"
    assert backend.calls == []


@pytest.mark.parametrize(
    ("operation", "body_update", "header_key", "expected_status", "expected_code"),
    [
        ("claim", {"protocol_version": "2.0"}, None, 426, "incompatible_protocol_version"),
        ("claim", {"request_id": "different"}, None, 400, "request_id_mismatch"),
        ("claim", {"idempotency_key": "different"}, None, 400, "idempotency_key_mismatch"),
        ("claim", {"idempotency_key": None}, None, 400, "invalid_idempotency_key"),
        (
            "audit_query",
            {"idempotency_key": "unexpected"},
            "unexpected",
            400,
            "idempotency_not_allowed",
        ),
    ],
)
def test_protocol_and_correlation_fields_must_match_exactly(
    operation: str,
    body_update: Mapping[str, Any],
    header_key: str | None,
    expected_status: int,
    expected_code: str,
) -> None:
    app, backend = make_app()
    request_id = "correlation-1"
    body: dict[str, Any] = {
        "protocol_version": PROTOCOL_VERSION,
        "request_id": request_id,
    }
    if operation not in READ_ONLY_OPERATIONS:
        body["idempotency_key"] = "idempotency-1"
        header_key = header_key or "idempotency-1"
    body.update(body_update)
    response = asgi_request(
        app,
        "POST",
        OPERATION_PATHS[operation],
        token=issue_token("proposer"),
        body=body,
        request_id=request_id,
        idempotency_key=header_key,
    )

    assert response.status == expected_status
    assert response.body["error"]["code"] == expected_code
    assert backend.calls == []


def test_header_protocol_mismatch_and_duplicate_authorization_fail_closed() -> None:
    app, backend = make_app()
    incompatible = asgi_request(
        app,
        "GET",
        "/v1/capabilities",
        token=issue_token("proposer"),
        protocol_version="2.0",
    )
    duplicate = asgi_request(
        app,
        "GET",
        "/v1/capabilities",
        token=issue_token("proposer"),
        extra_headers=[(b"authorization", b"Bearer attacker-controlled")],
    )

    assert incompatible.status == 426
    assert incompatible.body["error"]["code"] == "incompatible_protocol_version"
    assert duplicate.status == 400
    assert duplicate.body["error"]["code"] == "duplicate_header"
    assert backend.calls == []


def test_missing_bearer_credential_is_unauthorized() -> None:
    app, backend = make_app()
    response = asgi_request(
        app,
        "GET",
        "/v1/capabilities",
        token=None,
    )

    assert response.status == 401
    assert response.body["error"]["code"] == "authentication_failed"
    assert backend.calls == []


@pytest.mark.parametrize(
    ("method", "path", "body", "content_type", "status", "code"),
    [
        ("POST", "/v1/capabilities", {}, "application/json", 405, "method_not_allowed"),
        ("GET", OPERATION_PATHS["claim"], None, "application/json", 405, "method_not_allowed"),
        ("GET", "/v1/not-an-operation", None, "application/json", 404, "route_not_found"),
        ("POST", OPERATION_PATHS["claim"], b"{}", "text/plain", 415, "unsupported_media_type"),
        ("POST", OPERATION_PATHS["claim"], b"{", "application/json", 400, "invalid_json"),
        ("POST", OPERATION_PATHS["claim"], [], "application/json", 400, "invalid_request"),
    ],
)
def test_http_shape_is_rejected_before_backend(
    method: str,
    path: str,
    body: Mapping[str, Any] | list[Any] | bytes | None,
    content_type: str,
    status: int,
    code: str,
) -> None:
    app, backend = make_app()
    response = asgi_request(
        app,
        method,
        path,
        token=issue_token("proposer"),
        body=body,
        content_type=content_type,
    )

    assert response.status == status
    assert response.body["error"]["code"] == code
    assert backend.calls == []


def test_request_body_limit_applies_across_chunks() -> None:
    app, backend = make_app(max_body_bytes=20)
    response = asgi_request(
        app,
        "POST",
        OPERATION_PATHS["claim"],
        token=issue_token("proposer"),
        body=b'\x7b"request_id":"far-too-long"\x7d',
        idempotency_key="idempotency-1",
        chunks=4,
    )

    assert response.status == 413
    assert response.body["error"]["code"] == "payload_too_large"
    assert backend.calls == []


@pytest.mark.parametrize(
    ("code", "expected_status"),
    [
        ("invalid_request", 400),
        ("role_denied", 403),
        ("submission_not_found", 404),
        ("path_claim_conflict", 409),
        ("unsupported_operation", 501),
        ("service_unavailable", 503),
    ],
)
def test_backend_errors_get_stable_http_status_and_remote_envelope(
    code: str, expected_status: int
) -> None:
    backend = RecordingBackend()
    backend.results["claim"] = {
        "ok": False,
        "error": {"code": code, "message": "operation denied", "details": {"safe": True}},
    }
    app, _ = make_app(backend)
    response = operation_request(app, "claim", "proposer")

    assert response.status == expected_status
    assert response.body == {
        "ok": False,
        "error": {"code": code, "message": "operation denied", "details": {"safe": True}},
        "request_id": "request-claim",
        "protocol_version": PROTOCOL_VERSION,
    }


def test_unexpected_backend_failure_does_not_expose_or_log_secret(
    caplog: pytest.LogCaptureFixture,
) -> None:
    secret = "super-secret-service-token"
    backend = RecordingBackend()
    backend.results["claim"] = RuntimeError(secret)
    app, _ = make_app(backend)
    response = operation_request(app, "claim", "proposer", overrides={"secret": secret})

    assert response.status == 500
    assert response.body["error"]["code"] == "internal_service_error"
    assert secret not in response.raw_body.decode()
    assert secret not in caplog.text


class ASGITransport:
    """Synchronous HTTPTransport adapter around the custom ASGI harness."""

    def __init__(self, app: CoordinationASGIApp) -> None:
        self.app = app

    def send(self, request: HTTPRequest) -> HTTPResponse:
        response = asyncio.run(
            _asgi_request_async(
                self.app,
                request.method,
                urlsplit(request.url).path,
                headers=[
                    (name.lower().encode(), value.encode())
                    for name, value in request.headers.items()
                ],
                body=request.body or b"",
            )
        )
        return HTTPResponse(response.status, response.headers, response.raw_body)


def test_remote_backend_round_trips_through_asgi_without_network() -> None:
    app, backend = make_app()
    token = issue_token("proposer")
    remote = RemoteCoordinationBackend(
        "https://coordination.example",
        lambda: BearerCredential(token, NOW + 300),
        transport=ASGITransport(app),
        clock=lambda: NOW,
        request_id_factory=iter(("capabilities-roundtrip", "claim-roundtrip")).__next__,
    )

    result = remote.claim({"task_id": "task-1"})

    assert result["ok"] is True
    assert result["operation"] == "claim"
    assert result["received"]["project_id"] == PROJECT_ID
    assert result["received"]["request_id"] == "claim-roundtrip"
    assert [call[0] for call in backend.calls] == ["capabilities", "claim"]


def test_remote_backend_receives_structured_domain_error_from_asgi() -> None:
    backend = RecordingBackend()
    backend.results["claim"] = {
        "ok": False,
        "error": {
            "code": "path_claim_conflict",
            "message": "path is already owned",
            "details": {"claim_id": "claim-2"},
        },
    }
    app, _ = make_app(backend)
    token = issue_token("proposer")
    remote = RemoteCoordinationBackend(
        "https://coordination.example",
        lambda: BearerCredential(token, NOW + 300),
        transport=ASGITransport(app),
        clock=lambda: NOW,
        request_id_factory=iter(("capabilities-error", "claim-error")).__next__,
    )

    with pytest.raises(RemoteAPIError) as raised:
        remote.claim({"task_id": "task-1"})

    assert raised.value.code == "path_claim_conflict"
    assert raised.value.status == 409
    assert raised.value.request_id == "claim-error"
    assert raised.value.details == {"claim_id": "claim-2"}
