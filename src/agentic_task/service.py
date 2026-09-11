"""Authenticated, project-bound ASGI boundary for coordination protocol v1.

The application deliberately uses only the Python standard library.  TLS and
private-network reachability terminate outside this boundary; bearer identity,
project scope, role scope, protocol negotiation, and correlation identifiers
are enforced here before the injected coordination backend is called.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
import json
import re
import time
from types import MappingProxyType
from typing import Any

from agentic_task.auth import CredentialClaims, CredentialError, CredentialVerifier
from agentic_task.backend import CoordinationBackend, PROTOCOL_VERSION
from agentic_task.remote import OPERATION_PATHS, READ_ONLY_OPERATIONS


ASGIScope = Mapping[str, Any]
ASGIMessage = dict[str, Any]
ASGIReceive = Callable[[], Awaitable[ASGIMessage]]
ASGISend = Callable[[ASGIMessage], Awaitable[None]]

DEFAULT_MAX_BODY_BYTES = 1_048_576
DEFAULT_MAX_POLICY_EVIDENCE_AGE_SECONDS = 300
POLICY_BINDING_FIELDS = frozenset(
    {
        "organization_id",
        "project_id",
        "canonical_remote",
        "git_host_repository_id",
        "service_identity",
        "target_branch",
        "policy_version",
        "policy_commit",
        "policy_hash",
    }
)
POLICY_EVIDENCE_FIELDS = frozenset(
    {
        *POLICY_BINDING_FIELDS,
        "active",
        "protected_branch_verified",
        "registration_matches",
        "verified_at",
        "expires_at",
    }
)
RESERVED_REQUEST_FIELDS = frozenset(
    {
        "organization_id",
        "project_id",
        "human_principal_id",
        "agent_principal_id",
        "delegation_root_id",
        "session_id",
        "credential_id",
        "credential_submission_id",
        "credential_assignment_id",
        "_authenticated_actor",
        "_service_policy_evidence",
    }
)

PolicyEvidenceResolver = Callable[[], Mapping[str, Any]]
Clock = Callable[[], float]

_SHA_RE = re.compile(r"[0-9a-f]{40}")
_HASH_RE = re.compile(r"[0-9a-f]{64}")

CANONICAL_ROLES = frozenset(
    {
        "proposer",
        "correctness",
        "security",
        "adjudicator",
        "integration",
        "monitor",
        "rollback",
    }
)

# Role checks at this boundary are necessary but not sufficient: the backend
# still validates the live assignment, immutable SHA, fencing token, and role
# separation for each concrete record.
ROLE_SCOPES: Mapping[str, frozenset[str]] = MappingProxyType(
    {
        "start_session": CANONICAL_ROLES,
        "heartbeat": CANONICAL_ROLES,
        "record_host_evidence": CANONICAL_ROLES,
        "acceptance_snapshot": CANONICAL_ROLES,
        "stop_session": CANONICAL_ROLES,
        "claim": frozenset({"proposer", "rollback"}),
        "authorize_write": frozenset({"proposer", "rollback"}),
        "register_active_binding": frozenset({"proposer"}),
        "revoke_active_binding": frozenset({"proposer"}),
        "renew": frozenset({"proposer", "rollback"}),
        "release": frozenset({"proposer", "rollback"}),
        "takeover": frozenset({"proposer", "rollback"}),
        "send_message": CANONICAL_ROLES,
        "read_messages": CANONICAL_ROLES,
        "create_handoff": frozenset({"proposer", "rollback"}),
        "request_delivery": CANONICAL_ROLES,
        "submit_delivery": CANONICAL_ROLES,
        "observe_delivery": CANONICAL_ROLES,
        "acknowledge_delivery": CANONICAL_ROLES,
        "retry_delivery": CANONICAL_ROLES,
        "read_deliveries": CANONICAL_ROLES,
        "submit_change": frozenset({"proposer", "rollback"}),
        "record_review": frozenset({"correctness", "security"}),
        "adjudicate": frozenset({"proposer", "adjudicator", "rollback"}),
        "authorize_merge": frozenset({"integration"}),
        "record_merge": frozenset({"integration"}),
        "authorize_revert": frozenset({"monitor"}),
        "audit_query": CANONICAL_ROLES,
        "assignment_next": frozenset(
            {"correctness", "security", "adjudicator", "integration", "monitor", "rollback"}
        ),
        "assignment_accept": frozenset(
            {"correctness", "security", "adjudicator", "integration", "monitor", "rollback"}
        ),
        "approval_status": CANONICAL_ROLES,
    }
)

if set(ROLE_SCOPES) != set(OPERATION_PATHS):  # pragma: no cover - import-time invariant
    raise RuntimeError("every canonical operation must have an explicit service role scope")


class _ServiceError(Exception):
    def __init__(
        self,
        status: int,
        code: str,
        message: str,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> None:
        super().__init__(message)
        self.status = status
        self.code = code
        self.message = message
        self.details = dict(details or {})


class _Headers:
    """Case-insensitive ASGI headers with duplicate-sensitive access."""

    def __init__(self, raw_headers: object) -> None:
        if not isinstance(raw_headers, list):
            raise _ServiceError(400, "invalid_headers", "request headers are malformed")
        values: dict[str, list[str]] = {}
        for pair in raw_headers:
            if (
                not isinstance(pair, (list, tuple))
                or len(pair) != 2
                or not isinstance(pair[0], bytes)
                or not isinstance(pair[1], bytes)
            ):
                raise _ServiceError(400, "invalid_headers", "request headers are malformed")
            name = pair[0].decode("latin-1").lower()
            value = pair[1].decode("latin-1")
            values.setdefault(name, []).append(value)
        self._values = values

    def one(self, name: str, *, required: bool = False) -> str | None:
        values = self._values.get(name.lower(), [])
        if len(values) > 1:
            raise _ServiceError(
                400,
                "duplicate_header",
                f"{name} must not be repeated",
                details={"header": name.lower()},
            )
        if not values:
            if required:
                raise _ServiceError(
                    400,
                    "missing_header",
                    f"{name} is required",
                    details={"header": name.lower()},
                )
            return None
        return values[0]


class CoordinationASGIApp:
    """Dependency-free ASGI application for one explicitly configured project."""

    def __init__(
        self,
        backend: CoordinationBackend,
        credential_verifier: CredentialVerifier,
        *,
        organization_id: str,
        project_id: str,
        policy_binding: Mapping[str, Any],
        policy_evidence_resolver: PolicyEvidenceResolver,
        clock: Clock = time.time,
        max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
        max_policy_evidence_age_seconds: int = DEFAULT_MAX_POLICY_EVIDENCE_AGE_SECONDS,
    ) -> None:
        if (
            not isinstance(organization_id, str)
            or not organization_id
            or organization_id != organization_id.strip()
        ):
            raise ValueError("organization_id must be a non-empty normalized string")
        if not isinstance(project_id, str) or not project_id or project_id != project_id.strip():
            raise ValueError("project_id must be a non-empty normalized string")
        if isinstance(max_body_bytes, bool) or not isinstance(max_body_bytes, int):
            raise ValueError("max_body_bytes must be a positive integer")
        if max_body_bytes <= 0:
            raise ValueError("max_body_bytes must be a positive integer")
        if (
            isinstance(max_policy_evidence_age_seconds, bool)
            or not isinstance(max_policy_evidence_age_seconds, int)
            or max_policy_evidence_age_seconds <= 0
            or max_policy_evidence_age_seconds > 3600
        ):
            raise ValueError("max_policy_evidence_age_seconds must be between 1 and 3600")
        if not callable(policy_evidence_resolver):
            raise ValueError("policy_evidence_resolver must be callable")
        if not callable(clock):
            raise ValueError("clock must be callable")
        if set(policy_binding) != POLICY_BINDING_FIELDS:
            raise ValueError("policy_binding must contain the canonical binding fields")
        expected_binding = dict(policy_binding)
        if expected_binding.get("organization_id") != organization_id:
            raise ValueError("policy_binding is bound to another organization")
        if expected_binding.get("project_id") != project_id:
            raise ValueError("policy_binding is bound to another project")
        for field in POLICY_BINDING_FIELDS:
            value = expected_binding.get(field)
            if not isinstance(value, str) or not value or value != value.strip():
                raise ValueError(f"policy_binding {field} must be a normalized string")
        if not _SHA_RE.fullmatch(expected_binding["policy_commit"]):
            raise ValueError("policy_binding policy_commit must be lowercase full SHA")
        if not _HASH_RE.fullmatch(expected_binding["policy_hash"]):
            raise ValueError("policy_binding policy_hash must be lowercase SHA-256 hex")
        self._backend = backend
        self._credential_verifier = credential_verifier
        self._organization_id = organization_id
        self._project_id = project_id
        self._policy_binding = MappingProxyType(expected_binding)
        self._policy_evidence_resolver = policy_evidence_resolver
        self._clock = clock
        self._max_body_bytes = max_body_bytes
        self._max_policy_evidence_age_seconds = max_policy_evidence_age_seconds
        self._path_operations = {path: operation for operation, path in OPERATION_PATHS.items()}

    async def __call__(self, scope: ASGIScope, receive: ASGIReceive, send: ASGISend) -> None:
        if scope.get("type") == "lifespan":
            await self._lifespan(receive, send)
            return
        if scope.get("type") != "http":
            raise RuntimeError("CoordinationASGIApp supports only HTTP and lifespan scopes")

        request_id: str | None = None
        try:
            headers = _Headers(scope.get("headers", []))
            request_id = self._request_id(headers)
            self._check_protocol(headers)

            method = scope.get("method")
            path = scope.get("path")
            if not isinstance(method, str) or not isinstance(path, str):
                raise _ServiceError(400, "invalid_request", "method and path are required")

            if path == "/v1/capabilities":
                if method != "GET":
                    raise _ServiceError(
                        405,
                        "method_not_allowed",
                        "capabilities requires GET",
                        details={"allowed": ["GET"]},
                    )
                claims = self._authenticate(headers)
                self._authorize_roles(claims, CANONICAL_ROLES)
                policy_evidence = self._resolve_policy_evidence()
                data = self._capabilities(policy_evidence)
                await self._send_json(send, 200, self._success(data, request_id))
                return

            operation = self._path_operations.get(path)
            if operation is None:
                raise _ServiceError(404, "route_not_found", "coordination route not found")
            if method != "POST":
                raise _ServiceError(
                    405,
                    "method_not_allowed",
                    "coordination operations require POST",
                    details={"allowed": ["POST"]},
                )

            content_type = headers.one("content-type", required=True)
            assert content_type is not None
            if content_type.split(";", 1)[0].strip().lower() != "application/json":
                raise _ServiceError(
                    415,
                    "unsupported_media_type",
                    "request content type must be application/json",
                )

            body = await self._read_json_object(receive)
            self._check_body_protocol(body)
            self._check_request_id(body, request_id)
            self._check_idempotency(operation, headers, body)

            claims = self._authenticate(headers)
            self._authorize_roles(claims, ROLE_SCOPES[operation])
            policy_evidence = self._resolve_policy_evidence()
            self._require_active_policy(policy_evidence)
            self._require_assignment_scope(operation, body, claims)
            trusted_request = self._bind_credential_claims(body, claims, policy_evidence)
            if operation == "read_deliveries":
                # Lease metadata belongs only to polls. Adding it to mutations
                # changes their fingerprint and breaks pre-upgrade retries.
                trusted_request["_authenticated_actor"]["credential_expires_at"] = claims.expires_at
            if operation == "start_session":
                self._check_requested_roles(trusted_request, claims)

            try:
                invoke = getattr(self._backend, "invoke_authenticated", None)
                result = (
                    invoke(operation, trusted_request, claims)
                    if callable(invoke)
                    else getattr(self._backend, operation)(trusted_request)
                )
            except CredentialError as exc:
                raise _ServiceError(
                    401, "authentication_failed", "bearer credential is invalid or expired",
                ) from exc
            status, envelope = self._backend_envelope(result, request_id)
            await self._send_json(send, status, envelope)
        except _ServiceError as exc:
            await self._send_json(
                send,
                exc.status,
                self._failure(exc.code, exc.message, request_id, details=exc.details),
            )
        except Exception:
            # Deliberately do not log the exception or request: either may
            # contain a bearer token or submitted secret.  Operational logging
            # belongs in a redacting outer middleware.
            await self._send_json(
                send,
                500,
                self._failure(
                    "internal_service_error",
                    "coordination service could not process the request",
                    request_id,
                ),
            )

    async def _lifespan(self, receive: ASGIReceive, send: ASGISend) -> None:
        while True:
            message = await receive()
            if message.get("type") == "lifespan.startup":
                await send({"type": "lifespan.startup.complete"})
            elif message.get("type") == "lifespan.shutdown":
                await send({"type": "lifespan.shutdown.complete"})
                return

    @staticmethod
    def _valid_identifier(value: object) -> bool:
        return (
            isinstance(value, str)
            and bool(value)
            and value == value.strip()
            and len(value) <= 256
            and all(0x21 <= ord(character) <= 0x7E for character in value)
        )

    def _request_id(self, headers: _Headers) -> str:
        value = headers.one("x-request-id", required=True)
        if not self._valid_identifier(value):
            raise _ServiceError(400, "invalid_request_id", "X-Request-ID is invalid")
        assert isinstance(value, str)
        return value

    @staticmethod
    def _check_protocol(headers: _Headers) -> None:
        offered = headers.one("x-agentic-protocol-version", required=True)
        if offered != PROTOCOL_VERSION:
            raise _ServiceError(
                426,
                "incompatible_protocol_version",
                "request protocol version is not supported",
                details={
                    "client_protocol_version": offered,
                    "server_protocol_versions": [PROTOCOL_VERSION],
                },
            )

    @staticmethod
    def _check_body_protocol(body: Mapping[str, Any]) -> None:
        if body.get("protocol_version") != PROTOCOL_VERSION:
            raise _ServiceError(
                426,
                "incompatible_protocol_version",
                "body protocol_version must exactly match the service version",
                details={"server_protocol_versions": [PROTOCOL_VERSION]},
            )

    def _check_request_id(self, body: Mapping[str, Any], request_id: str) -> None:
        body_request_id = body.get("request_id")
        if not self._valid_identifier(body_request_id):
            raise _ServiceError(400, "invalid_request_id", "body request_id is invalid")
        if body_request_id != request_id:
            raise _ServiceError(
                400,
                "request_id_mismatch",
                "X-Request-ID and body request_id must match",
            )

    def _check_idempotency(
        self,
        operation: str,
        headers: _Headers,
        body: Mapping[str, Any],
    ) -> None:
        header_key = headers.one("idempotency-key")
        body_key = body.get("idempotency_key")
        if operation in READ_ONLY_OPERATIONS:
            if header_key is not None or body_key is not None:
                raise _ServiceError(
                    400,
                    "idempotency_not_allowed",
                    "read-only operations do not accept idempotency keys",
                )
            return
        if not self._valid_identifier(header_key) or not self._valid_identifier(body_key):
            raise _ServiceError(
                400,
                "invalid_idempotency_key",
                "mutation requires a valid idempotency key in header and body",
            )
        if header_key != body_key:
            raise _ServiceError(
                400,
                "idempotency_key_mismatch",
                "Idempotency-Key and body idempotency_key must match",
            )

    def _authenticate(self, headers: _Headers) -> CredentialClaims:
        authorization = headers.one("authorization")
        if authorization is None:
            raise _ServiceError(
                401,
                "authentication_failed",
                "a valid bearer credential is required",
            )
        scheme, separator, token = authorization.partition(" ")
        if (
            not separator
            or scheme.lower() != "bearer"
            or not token
            or token != token.strip()
            or any(character in token for character in "\r\n")
        ):
            raise _ServiceError(
                401,
                "authentication_failed",
                "a valid bearer credential is required",
            )
        try:
            return self._credential_verifier.verify(
                token,
                organization_id=self._organization_id,
                project_id=self._project_id,
            )
        except CredentialError as exc:
            raise _ServiceError(
                401,
                "authentication_failed",
                "bearer credential is invalid or expired",
            ) from exc

    @staticmethod
    def _authorize_roles(claims: CredentialClaims, allowed: frozenset[str]) -> None:
        if not set(claims.roles) & allowed:
            raise _ServiceError(
                403,
                "role_denied",
                "credential lacks a role permitted for this operation",
                details={"permitted_roles": sorted(allowed)},
            )

    def _resolve_policy_evidence(self) -> Mapping[str, Any]:
        try:
            evidence = self._policy_evidence_resolver()
        except Exception as exc:
            raise _ServiceError(
                503,
                "policy_evidence_unavailable",
                "authoritative policy evidence is unavailable",
            ) from exc
        if not isinstance(evidence, Mapping) or set(evidence) != POLICY_EVIDENCE_FIELDS:
            raise _ServiceError(
                503,
                "policy_evidence_unavailable",
                "authoritative policy evidence is invalid",
            )
        snapshot = dict(evidence)
        for field in POLICY_BINDING_FIELDS:
            value = snapshot.get(field)
            if (
                not isinstance(value, str)
                or not value
                or value != value.strip()
                or value != self._policy_binding[field]
            ):
                raise _ServiceError(
                    503,
                    "policy_binding_mismatch",
                    "authoritative policy evidence no longer matches service binding",
                )
        for field in ("active", "protected_branch_verified", "registration_matches"):
            if not isinstance(snapshot.get(field), bool):
                raise _ServiceError(
                    503,
                    "policy_evidence_unavailable",
                    "authoritative policy evidence is invalid",
                )
        verified_at = snapshot.get("verified_at")
        expires_at = snapshot.get("expires_at")
        if (
            isinstance(verified_at, bool)
            or not isinstance(verified_at, int)
            or isinstance(expires_at, bool)
            or not isinstance(expires_at, int)
        ):
            raise _ServiceError(
                503,
                "policy_evidence_unavailable",
                "authoritative policy evidence has an invalid freshness window",
            )
        now = int(self._clock())
        if (
            verified_at > now
            or expires_at <= now
            or expires_at <= verified_at
            or now - verified_at > self._max_policy_evidence_age_seconds
            or expires_at - verified_at > self._max_policy_evidence_age_seconds
        ):
            raise _ServiceError(
                503,
                "policy_evidence_stale",
                "authoritative policy evidence is stale or expired",
            )
        return MappingProxyType(snapshot)

    @staticmethod
    def _require_active_policy(policy_evidence: Mapping[str, Any]) -> None:
        if not all(
            policy_evidence.get(field) is True
            for field in ("active", "protected_branch_verified", "registration_matches")
        ):
            raise _ServiceError(
                409,
                "governance_inactive",
                "protected policy and service registration are not active",
            )

    @staticmethod
    def _require_assignment_scope(
        operation: str,
        body: Mapping[str, Any],
        claims: CredentialClaims,
    ) -> None:
        requires_scope = operation in {
            "record_review",
            "authorize_merge",
            "record_merge",
            "authorize_revert",
        }
        if operation == "adjudicate":
            requires_scope = body.get("action") == "record" or "assignment_id" in body
        if operation == "submit_change":
            requires_scope = any(
                field in body for field in ("revert_of_submission_id", "merge_id", "assignment_id")
            )
        if requires_scope and (claims.submission_id is None or claims.assignment_id is None):
            raise _ServiceError(
                403,
                "assignment_scope_required",
                "operation requires a short-lived assignment-scoped credential",
            )
        if claims.submission_id is not None:
            supplied_submission = body.get("submission_id")
            if supplied_submission is not None and supplied_submission != claims.submission_id:
                raise _ServiceError(
                    403,
                    "assignment_scope_mismatch",
                    "submission_id does not match the credential assignment scope",
                    details={"field": "submission_id"},
                )
            supplied_assignment = body.get("assignment_id")
            if supplied_assignment is not None and supplied_assignment != claims.assignment_id:
                raise _ServiceError(
                    403,
                    "assignment_scope_mismatch",
                    "assignment_id does not match the credential assignment scope",
                    details={"field": "assignment_id"},
                )

    def _bind_credential_claims(
        self,
        body: Mapping[str, Any],
        claims: CredentialClaims,
        policy_evidence: Mapping[str, Any],
    ) -> dict[str, Any]:
        trusted = dict(body)
        bindings = {
            "organization_id": claims.organization_id,
            "project_id": self._project_id,
            "human_principal_id": claims.human_principal_id,
            "agent_principal_id": claims.agent_principal_id,
            "delegation_root_id": claims.delegation_root_id,
            "session_id": claims.session_id,
            "credential_id": claims.credential_id,
        }
        # Canonical backend requests may carry identity fields for local/direct
        # implementations.  At the HTTP trust boundary they are hints only:
        # accept an exact match for transport compatibility, reject a mismatch,
        # then replace every value with the authenticated bearer claim below.
        for field, expected in bindings.items():
            if field not in trusted:
                continue
            if trusted[field] != expected:
                raise _ServiceError(
                    403,
                    "identity_binding_mismatch",
                    f"{field} does not match the authenticated credential",
                    details={"field": field},
                )
            trusted.pop(field)
        reserved = sorted(
            field
            for field in trusted
            if field in RESERVED_REQUEST_FIELDS
            or field.startswith("_authenticated_")
            or field.startswith("_service_")
        )
        if reserved:
            field = reserved[0]
            raise _ServiceError(
                400,
                "invalid_request",
                f"{field} is reserved for the service",
                details={"field": field},
            )
        trusted.update(bindings)
        actor = {
            "organization_id": claims.organization_id,
            "project_id": claims.project_id,
            "agent_principal_id": claims.agent_principal_id,
            "delegation_root_id": claims.delegation_root_id,
            "session_id": claims.session_id,
            "credential_id": claims.credential_id,
            "human_principal_id": claims.human_principal_id,
            "roles": list(claims.roles),
        }
        if claims.submission_id is not None:
            actor["submission_id"] = claims.submission_id
            actor["assignment_id"] = claims.assignment_id
            trusted["credential_submission_id"] = claims.submission_id
            trusted["credential_assignment_id"] = claims.assignment_id
        trusted["_authenticated_actor"] = actor
        trusted["_service_policy_evidence"] = dict(policy_evidence)
        return trusted

    @staticmethod
    def _check_requested_roles(body: Mapping[str, Any], claims: CredentialClaims) -> None:
        requested = body.get("roles")
        if (
            not isinstance(requested, list)
            or not requested
            or not all(isinstance(role, str) and role in CANONICAL_ROLES for role in requested)
        ):
            raise _ServiceError(
                400,
                "invalid_request",
                "start_session roles must be a non-empty list of canonical roles",
                details={"field": "roles"},
            )
        if not set(requested) <= set(claims.roles):
            raise _ServiceError(
                403,
                "role_denied",
                "session requested a role outside the bearer credential scope",
            )

    def _capabilities(self, policy_evidence: Mapping[str, Any]) -> dict[str, Any]:
        result = self._backend.capabilities()
        if not isinstance(result, Mapping):
            raise _ServiceError(
                500,
                "invalid_backend_response",
                "coordination backend returned an invalid capability response",
            )
        capabilities = dict(result)
        offered_operations = capabilities.get("operations")
        if not isinstance(offered_operations, list) or not all(
            isinstance(operation, str) for operation in offered_operations
        ):
            raise _ServiceError(
                500,
                "invalid_backend_response",
                "coordination backend did not advertise valid operations",
            )
        capabilities["protocol_version"] = PROTOCOL_VERSION
        capabilities["supported_protocol_versions"] = [PROTOCOL_VERSION]
        capabilities["operations"] = sorted(set(offered_operations) & set(OPERATION_PATHS))
        capabilities["registration"] = {
            key: policy_evidence[key]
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
        }
        return capabilities

    def _backend_envelope(
        self,
        result: object,
        request_id: str,
    ) -> tuple[int, dict[str, Any]]:
        if not isinstance(result, Mapping):
            raise _ServiceError(
                500,
                "invalid_backend_response",
                "coordination backend returned a non-object response",
            )
        response = dict(result)
        backend_ok = response.get("ok")
        if backend_ok is False:
            error = response.get("error")
            if not isinstance(error, Mapping):
                raise _ServiceError(
                    500,
                    "invalid_backend_response",
                    "coordination backend returned an invalid error response",
                )
            code = error.get("code")
            message = error.get("message")
            details = error.get("details", {})
            if (
                not isinstance(code, str)
                or not code
                or not isinstance(message, str)
                or not isinstance(details, Mapping)
            ):
                raise _ServiceError(
                    500,
                    "invalid_backend_response",
                    "coordination backend returned an invalid error response",
                )
            return (
                _backend_error_status(code),
                self._failure(code, message, request_id, details=dict(details)),
            )
        if "ok" in response and backend_ok is not True:
            raise _ServiceError(
                500,
                "invalid_backend_response",
                "coordination backend returned an invalid success response",
            )

        # The transport correlation/version fields are authoritative here, not
        # in an injected backend result.  Preserve the backend's inner `ok`
        # value so remote and local CoordinationBackend results have parity.
        response.pop("request_id", None)
        response.pop("protocol_version", None)
        return 200, self._success(response, request_id)

    async def _read_json_object(self, receive: ASGIReceive) -> dict[str, Any]:
        chunks: list[bytes] = []
        total = 0
        while True:
            message = await receive()
            message_type = message.get("type")
            if message_type == "http.disconnect":
                raise _ServiceError(400, "request_disconnected", "request body was interrupted")
            if message_type != "http.request":
                raise _ServiceError(400, "invalid_request", "request body event is invalid")
            chunk = message.get("body", b"")
            if not isinstance(chunk, bytes):
                raise _ServiceError(400, "invalid_request", "request body event is invalid")
            total += len(chunk)
            if total > self._max_body_bytes:
                raise _ServiceError(413, "payload_too_large", "request body exceeds the limit")
            chunks.append(chunk)
            if not message.get("more_body", False):
                break
        try:
            decoded = json.loads(b"".join(chunks).decode("utf-8"))
        except (UnicodeDecodeError, json.JSONDecodeError) as exc:
            raise _ServiceError(400, "invalid_json", "request body must be valid JSON") from exc
        if not isinstance(decoded, dict):
            raise _ServiceError(400, "invalid_request", "request body must be a JSON object")
        return decoded

    @staticmethod
    def _success(data: Mapping[str, Any], request_id: str) -> dict[str, Any]:
        return {
            "ok": True,
            "data": dict(data),
            "request_id": request_id,
            "protocol_version": PROTOCOL_VERSION,
        }

    @staticmethod
    def _failure(
        code: str,
        message: str,
        request_id: str | None,
        *,
        details: Mapping[str, Any] | None = None,
    ) -> dict[str, Any]:
        result: dict[str, Any] = {
            "ok": False,
            "error": {
                "code": code,
                "message": message,
                "details": dict(details or {}),
            },
            "protocol_version": PROTOCOL_VERSION,
        }
        if request_id is not None:
            result["request_id"] = request_id
        return result

    @staticmethod
    async def _send_json(send: ASGISend, status: int, payload: Mapping[str, Any]) -> None:
        body = json.dumps(
            payload,
            allow_nan=False,
            separators=(",", ":"),
            sort_keys=True,
        ).encode("utf-8")
        await send(
            {
                "type": "http.response.start",
                "status": status,
                "headers": [
                    (b"content-type", b"application/json"),
                    (b"content-length", str(len(body)).encode("ascii")),
                    (b"cache-control", b"no-store"),
                    (b"x-content-type-options", b"nosniff"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": body, "more_body": False})


def _backend_error_status(code: str) -> int:
    if code in {
        "authentication_failed",
        "credential_revoked",
        "session_expired",
        "session_inactive",
        "session_not_found",
        "session_credential_mismatch",
    }:
        return 401
    if code in {
        "claim_owner_mismatch",
        "path_not_claimed",
        "repository_access_denied",
        "role_denied",
        "role_separation",
    }:
        return 403
    if code.endswith("_not_found"):
        return 404
    if code in {"service_unavailable", "backend_unavailable"}:
        return 503
    if code in {"unsupported_operation", "not_implemented"}:
        return 501
    if code.startswith("invalid_") or code in {
        "missing_request_id",
        "sensitive_record_field",
    }:
        return 400
    return 409


def create_app(
    backend: CoordinationBackend,
    credential_verifier: CredentialVerifier,
    *,
    organization_id: str,
    project_id: str,
    policy_binding: Mapping[str, Any],
    policy_evidence_resolver: PolicyEvidenceResolver,
    clock: Clock = time.time,
    max_body_bytes: int = DEFAULT_MAX_BODY_BYTES,
    max_policy_evidence_age_seconds: int = DEFAULT_MAX_POLICY_EVIDENCE_AGE_SECONDS,
) -> CoordinationASGIApp:
    """Construct the project-bound ASGI service without global configuration."""

    return CoordinationASGIApp(
        backend,
        credential_verifier,
        organization_id=organization_id,
        project_id=project_id,
        policy_binding=policy_binding,
        policy_evidence_resolver=policy_evidence_resolver,
        clock=clock,
        max_body_bytes=max_body_bytes,
        max_policy_evidence_age_seconds=max_policy_evidence_age_seconds,
    )


# Descriptive alias for callers that prefer a service-oriented name.
CoordinationServiceApp = CoordinationASGIApp


__all__ = [
    "CANONICAL_ROLES",
    "CoordinationASGIApp",
    "CoordinationServiceApp",
    "DEFAULT_MAX_BODY_BYTES",
    "DEFAULT_MAX_POLICY_EVIDENCE_AGE_SECONDS",
    "POLICY_BINDING_FIELDS",
    "POLICY_EVIDENCE_FIELDS",
    "PolicyEvidenceResolver",
    "RESERVED_REQUEST_FIELDS",
    "ROLE_SCOPES",
    "create_app",
]
