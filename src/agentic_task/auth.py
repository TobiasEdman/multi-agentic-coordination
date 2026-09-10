"""Short-lived, repository- and role-scoped service credentials.

The pilot uses compact HMAC-SHA256 bearer tokens so no agent needs a broad
Git-host or database credential.  The signing key is injected by the service
from a secret manager; it is never read from a repository file.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
import uuid
from dataclasses import dataclass
from typing import Callable, Iterable, Mapping


class CredentialError(ValueError):
    """Credential is malformed, invalid, expired, revoked or out of scope."""


@dataclass(frozen=True)
class CredentialClaims:
    organization_id: str
    project_id: str
    human_principal_id: str
    agent_principal_id: str
    delegation_root_id: str
    session_id: str
    credential_id: str
    roles: tuple[str, ...]
    issued_at: int
    expires_at: int
    submission_id: str | None = None
    assignment_id: str | None = None


Clock = Callable[[], float]
RevocationCheck = Callable[[str], bool]


def _normalized_identifier(value: object, field: str) -> str:
    if (
        not isinstance(value, str)
        or not value
        or value != value.strip()
        or len(value) > 256
        or any(ord(character) < 0x21 or ord(character) > 0x7E for character in value)
    ):
        raise ValueError(f"{field} must be a non-empty normalized identifier")
    return value


def _encode(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _decode(value: str) -> bytes:
    return base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))


class CredentialIssuer:
    def __init__(self, signing_key: bytes, *, clock: Clock = time.time) -> None:
        if len(signing_key) < 32:
            raise ValueError("signing key must contain at least 32 bytes")
        self._key = signing_key
        self._clock = clock

    def issue(
        self,
        *,
        organization_id: str,
        project_id: str,
        human_principal_id: str,
        agent_principal_id: str,
        delegation_root_id: str,
        session_id: str,
        roles: Iterable[str],
        ttl_seconds: int = 300,
        credential_id: str | None = None,
        submission_id: str | None = None,
        assignment_id: str | None = None,
    ) -> str:
        if (
            isinstance(ttl_seconds, bool)
            or not isinstance(ttl_seconds, int)
            or ttl_seconds <= 0
            or ttl_seconds > 3600
        ):
            raise ValueError("credential TTL must be between 1 and 3600 seconds")
        if (submission_id is None) != (assignment_id is None):
            raise ValueError("submission_id and assignment_id must be scoped together")
        if submission_id is not None and (not submission_id or not assignment_id):
            raise ValueError("assignment scope identifiers must not be empty")
        identity = {
            "organization_id": organization_id,
            "project_id": project_id,
            "human_principal_id": human_principal_id,
            "agent_principal_id": agent_principal_id,
            "delegation_root_id": delegation_root_id,
            "session_id": session_id,
            "credential_id": credential_id or str(uuid.uuid4()),
        }
        for field, value in identity.items():
            _normalized_identifier(value, field)
        if submission_id is not None:
            _normalized_identifier(submission_id, "submission_id")
            _normalized_identifier(assignment_id, "assignment_id")
        if isinstance(roles, str):
            raise ValueError("roles must be a non-empty iterable of identifiers")
        normalized_roles = sorted(set(roles))
        if not normalized_roles:
            raise ValueError("roles must be a non-empty iterable of identifiers")
        for role in normalized_roles:
            _normalized_identifier(role, "role")
        now = int(self._clock())
        payload = {
            "v": 1,
            **identity,
            "roles": normalized_roles,
            "iat": now,
            "exp": now + ttl_seconds,
        }
        if submission_id is not None:
            payload["submission_id"] = submission_id
            payload["assignment_id"] = assignment_id
        body = _encode(json.dumps(payload, sort_keys=True, separators=(",", ":")).encode())
        signature = _encode(hmac.new(self._key, body.encode(), hashlib.sha256).digest())
        return f"agv1.{body}.{signature}"


# Credentials are minted from the database clock (clock_timestamp()) but
# verified against the service host's clock; a small positive skew must
# not reject a freshly issued credential. Expiry stays strict.
ISSUED_AT_LEEWAY_SECONDS = 30


class CredentialVerifier:
    def __init__(
        self,
        signing_key: bytes,
        *,
        clock: Clock = time.time,
        is_revoked: RevocationCheck = lambda _: False,
        is_current: Callable[[CredentialClaims], bool] | None = None,
    ) -> None:
        if len(signing_key) < 32:
            raise ValueError("signing key must contain at least 32 bytes")
        self._key = signing_key
        self._clock = clock
        self._is_revoked = is_revoked
        self._is_current = is_current

    def verify(
        self,
        token: str,
        *,
        organization_id: str,
        project_id: str,
        required_role: str | None = None,
        session_id: str | None = None,
    ) -> CredentialClaims:
        try:
            prefix, body, supplied = token.split(".")
            if prefix != "agv1":
                raise CredentialError("unsupported credential version")
            expected = hmac.new(self._key, body.encode(), hashlib.sha256).digest()
            if not hmac.compare_digest(expected, _decode(supplied)):
                raise CredentialError("invalid credential signature")
            decoded = json.loads(_decode(body))
            if not isinstance(decoded, dict):
                raise CredentialError("malformed credential")
            payload: Mapping[str, object] = decoded
        except CredentialError:
            raise
        except Exception as exc:
            raise CredentialError("malformed credential") from exc

        required = {
            "organization_id",
            "project_id",
            "human_principal_id",
            "agent_principal_id",
            "delegation_root_id",
            "session_id",
            "credential_id",
            "roles",
            "iat",
            "exp",
        }
        optional = {"submission_id", "assignment_id"}
        if (
            payload.keys() < required
            or set(payload) - required - optional - {"v"}
            or payload.get("v") != 1
        ):
            raise CredentialError("incomplete credential")
        for field in required - {"roles", "iat", "exp"}:
            try:
                _normalized_identifier(payload[field], field)
            except ValueError as exc:
                raise CredentialError("invalid credential identity") from exc
        if (
            isinstance(payload["iat"], bool)
            or not isinstance(payload["iat"], int)
            or isinstance(payload["exp"], bool)
            or not isinstance(payload["exp"], int)
        ):
            raise CredentialError("invalid credential lifetime")
        now = int(self._clock())
        issued_at = payload["iat"]
        expires_at = payload["exp"]
        assert isinstance(issued_at, int) and isinstance(expires_at, int)
        if (
            issued_at > now + ISSUED_AT_LEEWAY_SECONDS
            or expires_at <= issued_at
            or expires_at - issued_at > 3600
        ):
            raise CredentialError("invalid credential lifetime")
        if expires_at <= now:
            raise CredentialError("credential expired")
        credential_id = str(payload["credential_id"])
        if self._is_revoked(credential_id):
            raise CredentialError("credential revoked")
        if payload["organization_id"] != organization_id:
            raise CredentialError("credential is scoped to another organization")
        if payload["project_id"] != project_id:
            raise CredentialError("credential is scoped to another project")
        if session_id is not None and payload["session_id"] != session_id:
            raise CredentialError("credential is bound to another session")
        raw_roles = payload["roles"]
        if (
            not isinstance(raw_roles, list)
            or not raw_roles
            or not all(isinstance(role, str) for role in raw_roles)
            or raw_roles != sorted(set(raw_roles))
        ):
            raise CredentialError("invalid credential roles")
        roles = tuple(raw_roles)
        try:
            for role in roles:
                _normalized_identifier(role, "role")
        except ValueError as exc:
            raise CredentialError("invalid credential roles") from exc
        if required_role is not None and required_role not in roles:
            raise CredentialError(f"credential lacks role: {required_role}")

        submission_id = payload.get("submission_id")
        assignment_id = payload.get("assignment_id")
        if (submission_id is None) != (assignment_id is None):
            raise CredentialError("incomplete assignment scope")
        if submission_id is not None and (
            not isinstance(submission_id, str)
            or not submission_id
            or not isinstance(assignment_id, str)
            or not assignment_id
        ):
            raise CredentialError("invalid assignment scope")
        if submission_id is not None:
            try:
                _normalized_identifier(submission_id, "submission_id")
                _normalized_identifier(assignment_id, "assignment_id")
            except ValueError as exc:
                raise CredentialError("invalid assignment scope") from exc

        claims = CredentialClaims(
            organization_id=str(payload["organization_id"]),
            project_id=str(payload["project_id"]),
            human_principal_id=str(payload["human_principal_id"]),
            agent_principal_id=str(payload["agent_principal_id"]),
            delegation_root_id=str(payload["delegation_root_id"]),
            session_id=str(payload["session_id"]),
            credential_id=credential_id,
            roles=roles,
            issued_at=issued_at,
            expires_at=expires_at,
            submission_id=submission_id,
            assignment_id=assignment_id,
        )
        if self._is_current is not None:
            try:
                current = self._is_current(claims)
            except Exception as exc:
                raise CredentialError("credential authority unavailable") from exc
            if current is not True:
                raise CredentialError("credential is no longer current")
        return claims
