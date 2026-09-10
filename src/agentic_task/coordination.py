"""Deterministic transactional coordination domain for the Phase 2 service.

The production service persists the same records in PostgreSQL.  This module
is deliberately transport- and storage-neutral: it is a thread-safe reference
implementation used by service adapters and contract tests.  It never grants
authority from client time or cached write authorization.
"""

from __future__ import annotations

import copy
import fnmatch
import json
import threading
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timedelta, timezone
from pathlib import PurePosixPath
from typing import Any, Protocol

from agentic_task.backend import PROTOCOL_VERSION
from agentic_task.record_policy import AUTHORITY_DECISION_KEYS, SECRET_IDENTITY_KEYS
from agentic_task.governance_policy import normalize_remote


JsonObject = dict[str, Any]
Clock = Callable[[], datetime]


class CoordinationHistory(Protocol):
    """Read previously committed core records within the current transaction."""

    def replay(self, request_id: str) -> Mapping[str, Any] | None: ...

    def audit_events(
        self, project_id: str, after: str | None, event_types: list[str] | None, limit: int,
    ) -> list[JsonObject]: ...


def _same_heartbeat_request(previous: str, current: str) -> bool:
    """Ignore only refreshed service policy observation times during replay.

    Keep raw fingerprints in durable history, including legacy entries. The
    HTTP boundary revalidates current policy and credentials on every call;
    policy identity, actor identity and all client fields still compare exactly.
    """
    def stable(value: str) -> str:
        request = json.loads(value)
        if not isinstance(request, dict):
            raise ValueError("heartbeat fingerprint must be a JSON object")
        evidence = request.get("_service_policy_evidence")
        if isinstance(evidence, dict):
            evidence.pop("verified_at", None)
            evidence.pop("expires_at", None)
        return json.dumps(request, sort_keys=True, separators=(",", ":"))

    try:
        return stable(previous) == stable(current)
    except (TypeError, ValueError):
        return False


_MUTATING_OPERATIONS = (
    "start_session",
    "heartbeat",
    "stop_session",
    "claim",
    "renew",
    "release",
    "takeover",
    "send_message",
    "create_handoff",
)
_PHASE_3_OPERATIONS = (
    "submit_change",
    "record_review",
    "adjudicate",
    "authorize_merge",
    "record_merge",
    "authorize_revert",
    "assignment_next",
    "assignment_accept",
    "approval_status",
)
_CANONICAL_ROLES = {
    "proposer",
    "correctness",
    "security",
    "adjudicator",
    "integration",
    "monitor",
    "rollback",
}
_FORBIDDEN_RECORD_KEYS = SECRET_IDENTITY_KEYS


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _timestamp(value: datetime) -> str:
    return value.astimezone(timezone.utc).isoformat(timespec="microseconds").replace("+00:00", "Z")


def _parse_timestamp(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00")).astimezone(timezone.utc)


def _error(code: str, message: str, **details: Any) -> JsonObject:
    return {
        "ok": False,
        "error": {"code": code, "message": message, "details": details},
    }


def _success(**values: Any) -> JsonObject:
    return {"ok": True, **values}


def _required_string(request: Mapping[str, Any], name: str) -> tuple[str | None, JsonObject | None]:
    value = request.get(name)
    if not isinstance(value, str) or not value.strip():
        return None, _error("invalid_request", f"{name} must be a non-empty string", field=name)
    return value.strip(), None


def _positive_seconds(
    request: Mapping[str, Any], name: str, maximum: int
) -> tuple[int | None, JsonObject | None]:
    value = request.get(name)
    if isinstance(value, bool) or not isinstance(value, int) or not 0 < value <= maximum:
        return None, _error(
            "invalid_request",
            f"{name} must be an integer between 1 and {maximum}",
            field=name,
        )
    return value, None


def _contains_forbidden_record_key(value: Any) -> str | None:
    return _contains_key_from(value, _FORBIDDEN_RECORD_KEYS)


def _contains_key_from(value: Any, forbidden: frozenset[str] | set[str]) -> str | None:
    if isinstance(value, Mapping):
        for key, nested in value.items():
            normalized = str(key).strip().lower()
            if normalized in forbidden:
                return normalized
            found = _contains_key_from(nested, forbidden)
            if found:
                return found
    elif isinstance(value, Sequence) and not isinstance(value, (str, bytes, bytearray)):
        for nested in value:
            found = _contains_key_from(nested, forbidden)
            if found:
                return found
    return None


def _normalize_path(path: str) -> str:
    value = path.strip().replace("\\", "/")
    if not value or value.startswith("/"):
        raise ValueError("paths must be non-empty repository-relative paths")
    parts = PurePosixPath(value).parts
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError("paths must be normalized and may not contain '.' or '..'")
    return "/".join(parts)


def _paths(
    request: Mapping[str, Any], name: str = "paths"
) -> tuple[list[str] | None, JsonObject | None]:
    raw = request.get(name)
    if not isinstance(raw, list) or not raw or not all(isinstance(item, str) for item in raw):
        return None, _error(
            "invalid_request", f"{name} must be a non-empty list of paths", field=name
        )
    try:
        normalized = sorted({_normalize_path(item) for item in raw})
    except ValueError as exc:
        return None, _error("invalid_path", str(exc), field=name)
    return normalized, None


def _has_glob(path: str) -> bool:
    return any(character in path for character in "*?[")


def _fixed_prefix(path: str) -> tuple[str, ...]:
    prefix: list[str] = []
    for part in path.split("/"):
        if _has_glob(part):
            break
        prefix.append(part)
    return tuple(prefix)


def _is_prefix(left: tuple[str, ...], right: tuple[str, ...]) -> bool:
    return len(left) <= len(right) and left == right[: len(left)]


def paths_overlap(left: str, right: str) -> bool:
    """Return whether two claims may overlap, treating uncertainty as conflict.

    Exact paths conflict when equal or when one denotes a parent prefix.  A
    glob and an exact path conflict when either can be within the other's fixed
    prefix.  Two globs are independent only when their literal prefixes are
    provably disjoint.
    """

    left = _normalize_path(left)
    right = _normalize_path(right)
    left_glob = _has_glob(left)
    right_glob = _has_glob(right)
    left_parts = tuple(left.split("/"))
    right_parts = tuple(right.split("/"))

    if not left_glob and not right_glob:
        return _is_prefix(left_parts, right_parts) or _is_prefix(right_parts, left_parts)

    if left_glob and not right_glob and fnmatch.fnmatchcase(right, left):
        return True
    if right_glob and not left_glob and fnmatch.fnmatchcase(left, right):
        return True

    left_prefix = _fixed_prefix(left)
    right_prefix = _fixed_prefix(right)
    # An empty literal prefix (for example ``**/*.py``) can touch anything.
    if not left_prefix or not right_prefix:
        return True
    return _is_prefix(left_prefix, right_prefix) or _is_prefix(right_prefix, left_prefix)


def _overlap_pairs(left: Sequence[str], right: Sequence[str]) -> list[JsonObject]:
    return [
        {"requested_path": requested, "claimed_path": claimed}
        for requested in left
        for claimed in right
        if paths_overlap(requested, claimed)
    ]


class InMemoryCoordinationBackend:
    """Thread-safe reference implementation of the coordination protocol.

    ``register_repository``, ``register_clone`` and ``register_identity`` are
    administrative bootstrap helpers outside the runtime protocol.  They make
    repository and credential binding explicit without adding implicit
    enrollment behavior to runtime operations.
    """

    STATE_VERSION = "1"

    def __init__(
        self,
        *,
        clock: Clock | None = None,
        session_ttl_seconds: int = 300,
        max_lease_seconds: int = 3600,
    ) -> None:
        if session_ttl_seconds <= 0 or max_lease_seconds <= 0:
            raise ValueError("session and lease limits must be positive")
        self._clock = clock or _utc_now
        self._session_ttl_seconds = session_ttl_seconds
        self._max_lease_seconds = max_lease_seconds
        self._available = True
        self._lock = threading.RLock()
        self._repositories: dict[str, JsonObject] = {}
        self._clones: dict[str, JsonObject] = {}
        self._identities: dict[str, JsonObject] = {}
        self._credential_index: dict[str, str] = {}
        self._revoked_credentials: set[str] = set()
        self._sessions: dict[str, JsonObject] = {}
        self._claims: dict[str, JsonObject] = {}
        self._claim_history: list[JsonObject] = []
        self._messages: list[JsonObject] = []
        self._handoffs: list[JsonObject] = []
        self._audit_events: list[JsonObject] = []
        self._idempotency: dict[str, JsonObject] = {}
        # Internal transaction-scoped history reader. New records remain in
        # the local buffers so persistence can commit them with the mutation.
        self._history: CoordinationHistory | None = None
        self._fence_counters: dict[str, int] = {}
        self._counters = {"audit": 0, "claim": 0, "handoff": 0, "message": 0}

    # -- administrative bootstrap -----------------------------------------

    def register_repository(self, request: Mapping[str, Any]) -> JsonObject:
        def operation(now: datetime) -> JsonObject:
            project_id, failure = _required_string(request, "project_id")
            if failure:
                return failure
            canonical_remote, failure = _required_string(request, "canonical_remote")
            if failure:
                return failure
            assert project_id is not None and canonical_remote is not None
            normalized_remote = normalize_remote(canonical_remote)
            existing = self._repositories.get(project_id)
            if existing:
                if existing["canonical_remote"] != normalized_remote:
                    return _error(
                        "repository_binding_conflict",
                        "project_id is already bound to another canonical repository",
                        project_id=project_id,
                    )
                return _success(repository=copy.deepcopy(existing), server_time=_timestamp(now))
            record = {
                "project_id": project_id,
                "canonical_remote": normalized_remote,
                "git_host_repository_id": request.get("git_host_repository_id"),
                "enabled": request.get("enabled", True) is True,
                "registered_at": _timestamp(now),
            }
            self._repositories[project_id] = record
            self._audit("repository.registered", now, project_id, None, {"project_id": project_id})
            return _success(repository=copy.deepcopy(record), server_time=_timestamp(now))

        return self._mutate("register_repository", request, operation)

    def register_clone(self, request: Mapping[str, Any]) -> JsonObject:
        def operation(now: datetime) -> JsonObject:
            values: dict[str, str] = {}
            for field in ("project_id", "clone_id", "worktree_id", "device_id", "canonical_remote"):
                values[field], failure = _required_string(request, field)
                if failure:
                    return failure
            repository, failure = self._repository(values["project_id"])
            if failure:
                return failure
            assert repository is not None
            if normalize_remote(values["canonical_remote"]) != repository["canonical_remote"]:
                return _error(
                    "repository_binding_mismatch",
                    "clone remote does not match the registered canonical repository",
                    project_id=values["project_id"],
                )
            key = self._clone_key(values["project_id"], values["clone_id"], values["worktree_id"])
            record = {
                **values,
                "canonical_remote": repository["canonical_remote"],
                "registered_at": _timestamp(now),
            }
            existing = self._clones.get(key)
            if existing and any(existing[name] != record[name] for name in values):
                return _error("clone_binding_conflict", "clone/worktree binding already exists")
            if not existing:
                self._clones[key] = record
                self._audit(
                    "clone.registered",
                    now,
                    values["project_id"],
                    None,
                    {"clone_id": values["clone_id"], "worktree_id": values["worktree_id"]},
                )
            return _success(clone=copy.deepcopy(self._clones[key]), server_time=_timestamp(now))

        return self._mutate("register_clone", request, operation)

    def register_identity(self, request: Mapping[str, Any]) -> JsonObject:
        def operation(now: datetime) -> JsonObject:
            values: dict[str, str] = {}
            for field in (
                "agent_principal_id",
                "human_principal_id",
                "delegation_root_id",
                "device_id",
                "credential_id",
            ):
                values[field], failure = _required_string(request, field)
                if failure:
                    return failure
            roles = request.get("roles")
            projects = request.get("project_ids")
            if (
                not isinstance(roles, list)
                or not roles
                or not all(isinstance(role, str) and role.strip() for role in roles)
            ):
                return _error(
                    "invalid_request", "roles must be a non-empty string list", field="roles"
                )
            if not set(roles) <= _CANONICAL_ROLES:
                return _error(
                    "invalid_request",
                    "roles contain an unknown authority label",
                    allowed_roles=sorted(_CANONICAL_ROLES),
                )
            if (
                not isinstance(projects, list)
                or not projects
                or not all(isinstance(project, str) and project.strip() for project in projects)
            ):
                return _error(
                    "invalid_request",
                    "project_ids must be a non-empty string list",
                    field="project_ids",
                )
            for project_id in projects:
                if project_id not in self._repositories:
                    return _error(
                        "repository_not_registered",
                        "project is not registered",
                        project_id=project_id,
                    )
            credential_owner = self._credential_index.get(values["credential_id"])
            if credential_owner and credential_owner != values["agent_principal_id"]:
                return _error(
                    "credential_binding_conflict",
                    "credential is already bound to another agent principal",
                    credential_id=values["credential_id"],
                )
            record = {
                **values,
                "roles": sorted(set(roles)),
                "project_ids": sorted(set(projects)),
                "registered_at": _timestamp(now),
            }
            existing = self._identities.get(values["agent_principal_id"])
            if existing:
                comparable = {
                    key: value for key, value in existing.items() if key != "registered_at"
                }
                proposed = {key: value for key, value in record.items() if key != "registered_at"}
                if comparable != proposed:
                    return _error(
                        "identity_binding_conflict",
                        "agent principal is already registered with different immutable bindings",
                        agent_principal_id=values["agent_principal_id"],
                    )
            else:
                self._identities[values["agent_principal_id"]] = record
                self._credential_index[values["credential_id"]] = values["agent_principal_id"]
                self._audit(
                    "identity.registered",
                    now,
                    projects[0],
                    None,
                    {
                        "agent_principal_id": values["agent_principal_id"],
                        "human_principal_id": values["human_principal_id"],
                    },
                )
            return _success(
                identity=copy.deepcopy(self._identities[values["agent_principal_id"]]),
                server_time=_timestamp(now),
            )

        return self._mutate("register_identity", request, operation)

    def revoke_credential(self, request: Mapping[str, Any]) -> JsonObject:
        def operation(now: datetime) -> JsonObject:
            credential_id, failure = _required_string(request, "credential_id")
            if failure:
                return failure
            assert credential_id is not None
            if credential_id not in self._credential_index:
                return _error("credential_not_found", "credential is not registered")
            self._revoked_credentials.add(credential_id)
            agent_id = self._credential_index[credential_id]
            identity = self._identities[agent_id]
            self._audit(
                "credential.revoked",
                now,
                identity["project_ids"][0],
                None,
                {"agent_principal_id": agent_id, "credential_id": credential_id},
            )
            return _success(credential_id=credential_id, revoked=True, server_time=_timestamp(now))

        return self._mutate("revoke_credential", request, operation)

    # -- protocol ----------------------------------------------------------

    def capabilities(self) -> Mapping[str, Any]:
        return {
            "protocol_version": PROTOCOL_VERSION,
            "backend": "in_memory",
            "available": self._available,
            "operations": sorted(
                {
                    *_MUTATING_OPERATIONS,
                    *_PHASE_3_OPERATIONS,
                    "authorize_write",
                    "read_messages",
                    "audit_query",
                    "capabilities",
                }
            ),
            "features": {
                "append_only_audit": True,
                "durable_state_export": True,
                "message_acknowledgements": True,
                "request_idempotency": True,
                "server_clock": True,
                "transactional_claims": True,
            },
        }

    def start_session(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        def operation(now: datetime) -> JsonObject:
            values: dict[str, str] = {}
            for field in (
                "session_id",
                "project_id",
                "agent_principal_id",
                "credential_id",
                "clone_id",
                "worktree_id",
            ):
                values[field], failure = _required_string(request, field)
                if failure:
                    return failure
            repository, failure = self._repository(values["project_id"])
            if failure:
                return failure
            assert repository is not None
            identity = self._identities.get(values["agent_principal_id"])
            if not identity or identity["credential_id"] != values["credential_id"]:
                return _error(
                    "authentication_failed", "credential is not bound to the agent principal"
                )
            if values["credential_id"] in self._revoked_credentials:
                return _error("credential_revoked", "credential has been revoked")
            if values["project_id"] not in identity["project_ids"]:
                return _error(
                    "repository_access_denied", "identity is not authorized for this project"
                )
            clone = self._clones.get(
                self._clone_key(values["project_id"], values["clone_id"], values["worktree_id"])
            )
            if not clone or clone["device_id"] != identity["device_id"]:
                return _error(
                    "clone_binding_mismatch",
                    "session clone/worktree is not registered to the identity device",
                )
            requested_roles = request.get("roles")
            if (
                not isinstance(requested_roles, list)
                or not requested_roles
                or not all(isinstance(role, str) for role in requested_roles)
            ):
                return _error(
                    "invalid_request", "roles must be a non-empty string list", field="roles"
                )
            if not set(requested_roles) <= set(identity["roles"]):
                return _error(
                    "role_denied", "session requested a role not assigned to its identity"
                )
            if values["session_id"] in self._sessions:
                return _error("session_id_conflict", "session_id is already registered")
            expiry = now + timedelta(seconds=self._session_ttl_seconds)
            session = {
                **values,
                "human_principal_id": identity["human_principal_id"],
                "delegation_root_id": identity["delegation_root_id"],
                "device_id": identity["device_id"],
                "roles": sorted(set(requested_roles)),
                "runtime": request.get("runtime"),
                "model": request.get("model"),
                "status": "active",
                "started_at": _timestamp(now),
                "last_heartbeat_at": _timestamp(now),
                "expires_at": _timestamp(expiry),
            }
            self._sessions[values["session_id"]] = session
            self._audit("session.started", now, values["project_id"], session, {})
            return _success(session=copy.deepcopy(session), server_time=_timestamp(now))

        return self._mutate("start_session", request, operation)

    def heartbeat(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        def operation(now: datetime) -> JsonObject:
            session, failure = self._authenticate(request, now)
            if failure:
                return failure
            assert session is not None
            expiry = now + timedelta(seconds=self._session_ttl_seconds)
            session["last_heartbeat_at"] = _timestamp(now)
            session["expires_at"] = _timestamp(expiry)
            self._audit("session.heartbeat", now, session["project_id"], session, {})
            return _success(
                session_id=session["session_id"],
                expires_at=session["expires_at"],
                server_time=_timestamp(now),
            )

        return self._mutate("heartbeat", request, operation)

    def stop_session(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        def operation(now: datetime) -> JsonObject:
            session, failure = self._authenticate(request, now)
            if failure:
                return failure
            assert session is not None
            session["status"] = "stopped"
            session["stopped_at"] = _timestamp(now)
            self._audit("session.stopped", now, session["project_id"], session, {})
            return _success(
                session_id=session["session_id"], status="stopped", server_time=_timestamp(now)
            )

        return self._mutate("stop_session", request, operation)

    def claim(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        def operation(now: datetime) -> JsonObject:
            project_id, failure = _required_string(request, "project_id")
            if failure:
                return failure
            task_id, failure = _required_string(request, "task_id")
            if failure:
                return failure
            claim_paths, failure = _paths(request)
            if failure:
                return failure
            lease_seconds, failure = _positive_seconds(
                request, "lease_seconds", self._max_lease_seconds
            )
            if failure:
                return failure
            assert project_id is not None and task_id is not None and claim_paths is not None
            assert lease_seconds is not None
            session, failure = self._authenticate(
                request,
                now,
                project_id=project_id,
                any_role={"proposer", "rollback"},
            )
            if failure:
                return failure
            assert session is not None
            key = self._claim_key(project_id, task_id)
            existing = self._claims.get(key)
            if existing and existing["status"] == "active":
                code = "claim_conflict" if self._claim_live(existing, now) else "takeover_required"
                return _error(
                    code,
                    "task already has a current claim",
                    claim=self._public_claim(existing),
                )
            collisions = self._claim_collisions(project_id, claim_paths, now)
            if collisions:
                return _error(
                    "path_claim_conflict",
                    "requested paths may overlap an active claim",
                    collisions=collisions,
                )
            if existing:
                self._claim_history.append(copy.deepcopy(existing))
            token = self._next_fencing_token(project_id)
            self._counters["claim"] += 1
            claim = {
                "claim_id": f"claim-{self._counters['claim']:08d}",
                "project_id": project_id,
                "task_id": task_id,
                "session_id": session["session_id"],
                "agent_principal_id": session["agent_principal_id"],
                "paths": claim_paths,
                "fencing_token": token,
                "status": "active",
                "claimed_at": _timestamp(now),
                "lease_expires_at": _timestamp(now + timedelta(seconds=lease_seconds)),
            }
            self._claims[key] = claim
            self._audit(
                "claim.created",
                now,
                project_id,
                session,
                {"claim_id": claim["claim_id"], "task_id": task_id, "fencing_token": token},
            )
            return _success(claim=copy.deepcopy(claim), server_time=_timestamp(now))

        return self._mutate("claim", request, operation)

    def authorize_write(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        """Evaluate current authority every time; authorization is never cached."""

        with self._lock:
            if not self._available:
                return self._unavailable()
            now = self._now()
            project_id, failure = _required_string(request, "project_id")
            if failure:
                return self._with_time(failure, now)
            task_id, failure = _required_string(request, "task_id")
            if failure:
                return self._with_time(failure, now)
            write_paths, failure = _paths(request)
            if failure:
                return self._with_time(failure, now)
            assert project_id is not None and task_id is not None and write_paths is not None
            if any(_has_glob(path) for path in write_paths):
                return self._with_time(
                    _error("invalid_path", "write authorization requires concrete paths"), now
                )
            session, failure = self._authenticate(request, now, project_id=project_id)
            if failure:
                return self._with_time(failure, now)
            claim, failure = self._current_claim(
                request, project_id, task_id, now, require_live=True
            )
            if failure:
                return self._with_time(failure, now)
            assert session is not None and claim is not None
            if claim["session_id"] != session["session_id"]:
                return self._with_time(
                    _error("claim_owner_mismatch", "session does not own the current claim"), now
                )
            uncovered = [
                path
                for path in write_paths
                if not any(self._path_covers(claimed, path) for claimed in claim["paths"])
            ]
            if uncovered:
                return self._with_time(
                    _error(
                        "path_not_claimed",
                        "write would widen the current claim",
                        paths=uncovered,
                    ),
                    now,
                )
            return _success(
                authorized=True,
                claim_id=claim["claim_id"],
                fencing_token=claim["fencing_token"],
                lease_expires_at=claim["lease_expires_at"],
                request_id=request.get("request_id"),
                server_time=_timestamp(now),
            )

    def renew(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        def operation(now: datetime) -> JsonObject:
            project_id, failure = _required_string(request, "project_id")
            if failure:
                return failure
            task_id, failure = _required_string(request, "task_id")
            if failure:
                return failure
            seconds, failure = _positive_seconds(request, "lease_seconds", self._max_lease_seconds)
            if failure:
                return failure
            assert project_id is not None and task_id is not None and seconds is not None
            session, failure = self._authenticate(request, now, project_id=project_id)
            if failure:
                return failure
            claim, failure = self._current_claim(
                request, project_id, task_id, now, require_live=True
            )
            if failure:
                return failure
            assert session is not None and claim is not None
            if claim["session_id"] != session["session_id"]:
                return _error("claim_owner_mismatch", "session does not own the current claim")
            claim["lease_expires_at"] = _timestamp(now + timedelta(seconds=seconds))
            self._audit(
                "claim.renewed",
                now,
                project_id,
                session,
                {"claim_id": claim["claim_id"], "fencing_token": claim["fencing_token"]},
            )
            return _success(claim=copy.deepcopy(claim), server_time=_timestamp(now))

        return self._mutate("renew", request, operation)

    def release(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        def operation(now: datetime) -> JsonObject:
            project_id, failure = _required_string(request, "project_id")
            if failure:
                return failure
            task_id, failure = _required_string(request, "task_id")
            if failure:
                return failure
            assert project_id is not None and task_id is not None
            session, failure = self._authenticate(request, now, project_id=project_id)
            if failure:
                return failure
            claim, failure = self._current_claim(
                request, project_id, task_id, now, require_live=False
            )
            if failure:
                return failure
            assert session is not None and claim is not None
            if claim["session_id"] != session["session_id"]:
                return _error("claim_owner_mismatch", "session does not own the current claim")
            claim["status"] = "released"
            claim["released_at"] = _timestamp(now)
            self._audit(
                "claim.released",
                now,
                project_id,
                session,
                {"claim_id": claim["claim_id"], "fencing_token": claim["fencing_token"]},
            )
            return _success(claim=self._public_claim(claim), server_time=_timestamp(now))

        return self._mutate("release", request, operation)

    def takeover(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        def operation(now: datetime) -> JsonObject:
            project_id, failure = _required_string(request, "project_id")
            if failure:
                return failure
            task_id, failure = _required_string(request, "task_id")
            if failure:
                return failure
            reason, failure = _required_string(request, "reason")
            if failure:
                return failure
            seconds, failure = _positive_seconds(request, "lease_seconds", self._max_lease_seconds)
            if failure:
                return failure
            assert (
                project_id is not None
                and task_id is not None
                and reason is not None
                and seconds is not None
            )
            session, failure = self._authenticate(
                request, now, project_id=project_id, any_role={"proposer", "rollback"}
            )
            if failure:
                return failure
            current, failure = self._current_claim(
                request, project_id, task_id, now, require_live=False
            )
            if failure:
                return failure
            assert session is not None and current is not None
            if current["status"] != "active":
                return _error("claim_not_active", "only an active expired claim can be taken over")
            if self._claim_live(current, now):
                return _error(
                    "lease_not_expired",
                    "claim lease has not expired",
                    lease_expires_at=current["lease_expires_at"],
                )
            requested_paths = request.get("paths")
            if requested_paths is not None:
                normalized, failure = _paths(request)
                if failure:
                    return failure
                if normalized != current["paths"]:
                    return _error(
                        "claim_widening_denied", "takeover must preserve the existing claim paths"
                    )
            collisions = self._claim_collisions(
                project_id, current["paths"], now, exclude_task=task_id
            )
            if collisions:
                return _error(
                    "path_claim_conflict",
                    "expired claim paths now overlap another active claim",
                    collisions=collisions,
                )
            self._claim_history.append(copy.deepcopy(current))
            token = self._next_fencing_token(project_id)
            self._counters["claim"] += 1
            replacement = {
                **current,
                "claim_id": f"claim-{self._counters['claim']:08d}",
                "session_id": session["session_id"],
                "agent_principal_id": session["agent_principal_id"],
                "fencing_token": token,
                "claimed_at": _timestamp(now),
                "lease_expires_at": _timestamp(now + timedelta(seconds=seconds)),
                "predecessor_claim_id": current["claim_id"],
                "takeover_reason": reason,
                "status": "active",
            }
            self._claims[self._claim_key(project_id, task_id)] = replacement
            self._audit(
                "claim.taken_over",
                now,
                project_id,
                session,
                {
                    "claim_id": replacement["claim_id"],
                    "predecessor_claim_id": current["claim_id"],
                    "fencing_token": token,
                    "reason": reason,
                },
            )
            return _success(claim=copy.deepcopy(replacement), server_time=_timestamp(now))

        return self._mutate("takeover", request, operation)

    def send_message(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        def operation(now: datetime) -> JsonObject:
            project_id, failure = _required_string(request, "project_id")
            if failure:
                return failure
            kind, failure = _required_string(request, "kind")
            if failure:
                return failure
            assert project_id is not None and kind is not None
            session, failure = self._authenticate(request, now, project_id=project_id)
            if failure:
                return failure
            assert session is not None
            recipient_session = request.get("recipient_session_id")
            recipient_agent = request.get("recipient_agent_principal_id")
            if bool(recipient_session) == bool(recipient_agent):
                return _error(
                    "invalid_request",
                    "exactly one recipient_session_id or recipient_agent_principal_id is required",
                )
            if recipient_session:
                recipient = self._sessions.get(recipient_session)
                if not recipient or recipient["project_id"] != project_id:
                    return _error("recipient_not_found", "recipient session is not in this project")
                recipient_agent = recipient["agent_principal_id"]
            elif recipient_agent not in self._identities:
                return _error("recipient_not_found", "recipient agent principal is not registered")
            payload = request.get("payload", {})
            if not isinstance(payload, Mapping):
                return _error("invalid_request", "payload must be an object", field="payload")
            forbidden = _contains_forbidden_record_key(payload)
            if forbidden:
                return _error(
                    "sensitive_record_field",
                    "message payload contains a prohibited field",
                    field=forbidden,
                )
            decision = _contains_key_from(payload, AUTHORITY_DECISION_KEYS)
            if decision:
                # Live messages wake and coordinate; they never carry
                # approval, verdicts, or merge authority.
                return _error(
                    "message_cannot_carry_authority",
                    "message payload contains an approval or decision field",
                    field=decision,
                )
            try:
                json.dumps(payload)
            except (TypeError, ValueError):
                return _error(
                    "invalid_request", "payload must be JSON serializable", field="payload"
                )
            self._counters["message"] += 1
            message = {
                "message_id": f"msg-{self._counters['message']:08d}",
                "project_id": project_id,
                "sender_session_id": session["session_id"],
                "sender_agent_principal_id": session["agent_principal_id"],
                "recipient_session_id": recipient_session,
                "recipient_agent_principal_id": recipient_agent,
                "kind": kind,
                "payload": copy.deepcopy(dict(payload)),
                "sent_at": _timestamp(now),
                "acknowledged_at": None,
                "acknowledged_by_session_id": None,
            }
            self._messages.append(message)
            self._audit(
                "message.sent",
                now,
                project_id,
                session,
                {"message_id": message["message_id"], "kind": kind},
            )
            return _success(message=copy.deepcopy(message), server_time=_timestamp(now))

        return self._mutate("send_message", request, operation)

    def read_messages(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        acknowledge = request.get("acknowledge") is True or "ack_message_ids" in request

        def operation(now: datetime) -> JsonObject:
            return self._read_messages(request, now, acknowledge=True)

        if acknowledge:
            return self._mutate("read_messages_ack", request, operation)
        with self._lock:
            if not self._available:
                return self._unavailable()
            return self._read_messages(request, self._now(), acknowledge=False)

    def create_handoff(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        def operation(now: datetime) -> JsonObject:
            project_id, failure = _required_string(request, "project_id")
            if failure:
                return failure
            task_id, failure = _required_string(request, "task_id")
            if failure:
                return failure
            commit_sha, failure = _required_string(request, "commit_sha")
            if failure:
                return failure
            summary, failure = _required_string(request, "summary")
            if failure:
                return failure
            assert project_id is not None and task_id is not None
            assert commit_sha is not None and summary is not None
            changed_paths, failure = _paths(request, "changed_paths")
            if failure:
                return failure
            assert changed_paths is not None
            if any(_has_glob(path) for path in changed_paths):
                return _error("invalid_path", "handoff changed_paths must be concrete paths")
            session, failure = self._authenticate(request, now, project_id=project_id)
            if failure:
                return failure
            claim, failure = self._current_claim(
                request, project_id, task_id, now, require_live=True
            )
            if failure:
                return failure
            assert session is not None and claim is not None
            if claim["session_id"] != session["session_id"]:
                return _error("claim_owner_mismatch", "session does not own the current claim")
            uncovered = [
                path
                for path in changed_paths
                if not any(self._path_covers(claimed, path) for claimed in claim["paths"])
            ]
            if uncovered:
                return _error(
                    "path_not_claimed", "handoff contains paths outside the claim", paths=uncovered
                )
            verification = request.get("verification", {})
            if not isinstance(verification, Mapping):
                return _error("invalid_request", "verification must be an object")
            forbidden = _contains_forbidden_record_key({"verification": verification})
            if forbidden:
                return _error(
                    "sensitive_record_field",
                    "handoff contains a prohibited field",
                    field=forbidden,
                )
            self._counters["handoff"] += 1
            handoff = {
                "handoff_id": f"handoff-{self._counters['handoff']:08d}",
                "project_id": project_id,
                "task_id": task_id,
                "claim_id": claim["claim_id"],
                "fencing_token": claim["fencing_token"],
                "session_id": session["session_id"],
                "agent_principal_id": session["agent_principal_id"],
                "commit_sha": commit_sha,
                "summary": summary,
                "changed_paths": changed_paths,
                "verification": copy.deepcopy(dict(verification)),
                "created_at": _timestamp(now),
            }
            self._handoffs.append(handoff)
            claim["status"] = "handed_off"
            claim["handed_off_at"] = _timestamp(now)
            claim["handoff_id"] = handoff["handoff_id"]
            self._audit(
                "handoff.created",
                now,
                project_id,
                session,
                {
                    "handoff_id": handoff["handoff_id"],
                    "claim_id": claim["claim_id"],
                    "commit_sha": commit_sha,
                },
            )
            return _success(handoff=copy.deepcopy(handoff), server_time=_timestamp(now))

        return self._mutate("create_handoff", request, operation)

    def submit_change(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._unsupported("submit_change")

    def record_review(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._unsupported("record_review")

    def adjudicate(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._unsupported("adjudicate")

    def authorize_merge(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._unsupported("authorize_merge")

    def record_merge(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._unsupported("record_merge")

    def authorize_revert(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._unsupported("authorize_revert")

    def assignment_next(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._unsupported("assignment_next")

    def assignment_accept(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._unsupported("assignment_accept")

    def approval_status(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._unsupported("approval_status")

    def register_active_binding(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._unsupported("register_active_binding")

    def revoke_active_binding(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._unsupported("revoke_active_binding")

    def request_delivery(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._unsupported("request_delivery")

    def submit_delivery(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._unsupported("submit_delivery")

    def observe_delivery(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._unsupported("observe_delivery")

    def acknowledge_delivery(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._unsupported("acknowledge_delivery")

    def retry_delivery(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._unsupported("retry_delivery")

    def read_deliveries(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        return self._unsupported("read_deliveries")

    def audit_query(self, request: Mapping[str, Any]) -> Mapping[str, Any]:
        with self._lock:
            if not self._available:
                return self._unavailable()
            now = self._now()
            project_id, failure = _required_string(request, "project_id")
            if failure:
                return self._with_time(failure, now)
            assert project_id is not None
            session, failure = self._authenticate(request, now, project_id=project_id)
            if failure:
                return self._with_time(failure, now)
            assert session is not None
            after = request.get("after_audit_id")
            event_types = request.get("event_types")
            if event_types is not None and (
                not isinstance(event_types, list)
                or not all(isinstance(item, str) for item in event_types)
            ):
                return self._with_time(
                    _error("invalid_request", "event_types must be a string list"), now
                )
            limit = request.get("limit", 100)
            if isinstance(limit, bool) or not isinstance(limit, int) or not 1 <= limit <= 1000:
                return self._with_time(
                    _error("invalid_request", "limit must be between 1 and 1000"), now
                )
            archived = (
                self._history.audit_events(project_id, after, event_types, limit)
                if self._history is not None else []
            )
            events = [*archived, *[
                event for event in self._audit_events if event["project_id"] == project_id
            ]]
            if after:
                events = [event for event in events if event["audit_id"] > after]
            if event_types is not None:
                events = [event for event in events if event["event_type"] in set(event_types)]
            return _success(events=copy.deepcopy(events[:limit]), server_time=_timestamp(now))

    # -- availability and restart ----------------------------------------

    def set_available(self, available: bool) -> None:
        """Fault-injection switch; unavailable authority always fails closed."""

        with self._lock:
            self._available = bool(available)

    def attach_history(self, history: CoordinationHistory) -> None:
        """Attach an internal ledger for this transaction, never a wire input.

        Export contains only newly produced audit/replay records while attached.
        The persistence adapter owns their atomic flush and the durable history.
        """
        with self._lock:
            self._history = history

    def authorization_context(self, principal_id: str, session_id: str) -> JsonObject:
        """Read one detached identity/session pair; this does not grant authority.

        Keep the pair and revocation observation under one lock without copying
        unrelated history. Only internal governance validation uses this lookup;
        it is not a remotely callable operation or client-supplied context.
        """
        with self._lock:
            session = self._sessions.get(session_id)
            credential_id = session.get("credential_id") if isinstance(session, Mapping) else None
            return copy.deepcopy({
                "identity": self._identities.get(principal_id),
                "session": session,
                "session_credential_revoked": (
                    isinstance(credential_id, str) and credential_id in self._revoked_credentials
                ),
            })

    def export_state(self) -> JsonObject:
        """Export JSON-serializable durable state for restart/fault tests."""

        with self._lock:
            state = {
                "state_version": self.STATE_VERSION,
                "protocol_version": PROTOCOL_VERSION,
                "session_ttl_seconds": self._session_ttl_seconds,
                "max_lease_seconds": self._max_lease_seconds,
                "repositories": self._repositories,
                "clones": self._clones,
                "identities": self._identities,
                "credential_index": self._credential_index,
                "revoked_credentials": sorted(self._revoked_credentials),
                "sessions": self._sessions,
                "claims": self._claims,
                "claim_history": self._claim_history,
                "messages": self._messages,
                "handoffs": self._handoffs,
                "audit_events": self._audit_events,
                "idempotency": self._idempotency,
                "fence_counters": self._fence_counters,
                "counters": self._counters,
            }
            # Round-trip asserts that no accidental non-JSON state escaped.
            return json.loads(json.dumps(state, sort_keys=True))

    @classmethod
    def from_state(
        cls, state: Mapping[str, Any], *, clock: Clock | None = None
    ) -> "InMemoryCoordinationBackend":
        """Restore an exported snapshot without extending any lease or session."""

        if state.get("state_version") != cls.STATE_VERSION:
            raise ValueError("unsupported coordination state version")
        if state.get("protocol_version") != PROTOCOL_VERSION:
            raise ValueError("coordination protocol version mismatch")
        backend = cls(
            clock=clock,
            session_ttl_seconds=int(state["session_ttl_seconds"]),
            max_lease_seconds=int(state["max_lease_seconds"]),
        )
        with backend._lock:
            for attribute, key in (
                ("_repositories", "repositories"),
                ("_clones", "clones"),
                ("_identities", "identities"),
                ("_credential_index", "credential_index"),
                ("_sessions", "sessions"),
                ("_claims", "claims"),
                ("_claim_history", "claim_history"),
                ("_messages", "messages"),
                ("_handoffs", "handoffs"),
                ("_audit_events", "audit_events"),
                ("_idempotency", "idempotency"),
                ("_fence_counters", "fence_counters"),
                ("_counters", "counters"),
            ):
                setattr(backend, attribute, copy.deepcopy(state[key]))
            backend._revoked_credentials = set(state["revoked_credentials"])
        return backend

    # -- internal transaction helpers ------------------------------------

    def _now(self) -> datetime:
        value = self._clock()
        if not isinstance(value, datetime) or value.tzinfo is None:
            raise ValueError("coordination clock must return a timezone-aware datetime")
        return value.astimezone(timezone.utc)

    def _mutate(
        self,
        name: str,
        request: Mapping[str, Any],
        operation: Callable[[datetime], JsonObject],
    ) -> JsonObject:
        with self._lock:
            if not self._available:
                return self._unavailable()
            now = self._now()
            request_id, failure = _required_string(request, "request_id")
            if failure:
                return self._with_time(failure, now)
            assert request_id is not None
            try:
                fingerprint = json.dumps(dict(request), sort_keys=True, separators=(",", ":"))
            except (TypeError, ValueError):
                return self._with_time(
                    _error("invalid_request", "request must be JSON serializable"), now
                )
            previous = self._idempotency.get(request_id)
            if previous is None and self._history is not None:
                previous = self._history.replay(request_id)
            if previous:
                same_payload = previous["fingerprint"] == fingerprint
                if not same_payload and name == "heartbeat" and previous["operation"] == name:
                    same_payload = _same_heartbeat_request(previous["fingerprint"], fingerprint)
                if previous["operation"] != name or not same_payload:
                    return self._with_time(
                        _error(
                            "idempotency_conflict",
                            "request_id was already used for another operation or payload",
                            request_id=request_id,
                        ),
                        now,
                    )
                return copy.deepcopy(previous["response"])
            response = self._with_time(operation(now), now)
            response.setdefault("request_id", request_id)
            self._idempotency[request_id] = {
                "operation": name,
                "fingerprint": fingerprint,
                "response": copy.deepcopy(response),
            }
            return response

    def _authenticate(
        self,
        request: Mapping[str, Any],
        now: datetime,
        *,
        project_id: str | None = None,
        any_role: set[str] | None = None,
    ) -> tuple[JsonObject | None, JsonObject | None]:
        session_id, failure = _required_string(request, "session_id")
        if failure:
            return None, failure
        credential_id, failure = _required_string(request, "credential_id")
        if failure:
            return None, failure
        assert session_id is not None and credential_id is not None
        session = self._sessions.get(session_id)
        if not session:
            return None, _error("session_not_found", "session is not registered")
        if session["credential_id"] != credential_id:
            return None, _error(
                "session_credential_mismatch",
                "session identifier cannot authorize a different credential",
            )
        if credential_id in self._revoked_credentials:
            return None, _error("credential_revoked", "credential has been revoked")
        if session["status"] != "active":
            return None, _error("session_inactive", "session is not active")
        if now >= _parse_timestamp(session["expires_at"]):
            return None, _error("session_expired", "session heartbeat lease has expired")
        if project_id is not None and session["project_id"] != project_id:
            return None, _error("repository_access_denied", "session belongs to another project")
        if any_role and not set(session["roles"]) & any_role:
            return None, _error(
                "role_denied",
                "session lacks a required role",
                required_any=sorted(any_role),
            )
        return session, None

    def _repository(self, project_id: str) -> tuple[JsonObject | None, JsonObject | None]:
        repository = self._repositories.get(project_id)
        if not repository:
            return None, _error("repository_not_registered", "project is not registered")
        if not repository["enabled"]:
            return None, _error("repository_disabled", "project coordination is disabled")
        return repository, None

    def _current_claim(
        self,
        request: Mapping[str, Any],
        project_id: str,
        task_id: str,
        now: datetime,
        *,
        require_live: bool,
    ) -> tuple[JsonObject | None, JsonObject | None]:
        token = request.get("fencing_token")
        if isinstance(token, bool) or not isinstance(token, int) or token <= 0:
            return None, _error("invalid_request", "fencing_token must be a positive integer")
        claim = self._claims.get(self._claim_key(project_id, task_id))
        if not claim:
            return None, _error("claim_not_found", "task has no current claim")
        if token != claim["fencing_token"]:
            return None, _error(
                "stale_fencing_token",
                "fencing token is not current",
                presented=token,
                current=claim["fencing_token"],
            )
        if claim["status"] != "active":
            return None, _error(
                "claim_not_active", "claim is no longer active", status=claim["status"]
            )
        if require_live and not self._claim_live(claim, now):
            return None, _error(
                "lease_expired",
                "claim lease has expired",
                lease_expires_at=claim["lease_expires_at"],
            )
        return claim, None

    def _claim_collisions(
        self,
        project_id: str,
        paths: Sequence[str],
        now: datetime,
        *,
        exclude_task: str | None = None,
    ) -> list[JsonObject]:
        collisions: list[JsonObject] = []
        for claim in sorted(self._claims.values(), key=lambda item: item["claim_id"]):
            if claim["project_id"] != project_id or claim["task_id"] == exclude_task:
                continue
            if claim["status"] != "active" or not self._claim_live(claim, now):
                continue
            pairs = _overlap_pairs(paths, claim["paths"])
            if pairs:
                collisions.append(
                    {
                        "claim_id": claim["claim_id"],
                        "task_id": claim["task_id"],
                        "session_id": claim["session_id"],
                        "lease_expires_at": claim["lease_expires_at"],
                        "overlaps": pairs,
                    }
                )
        return collisions

    def _read_messages(
        self, request: Mapping[str, Any], now: datetime, *, acknowledge: bool
    ) -> JsonObject:
        project_id, failure = _required_string(request, "project_id")
        if failure:
            return self._with_time(failure, now)
        assert project_id is not None
        session, failure = self._authenticate(request, now, project_id=project_id)
        if failure:
            return self._with_time(failure, now)
        assert session is not None
        messages = [
            message
            for message in self._messages
            if message["project_id"] == project_id
            and (
                message["recipient_session_id"] == session["session_id"]
                or (
                    message["recipient_session_id"] is None
                    and message["recipient_agent_principal_id"] == session["agent_principal_id"]
                )
            )
        ]
        after = request.get("after_message_id")
        if after:
            messages = [message for message in messages if message["message_id"] > after]
        if request.get("include_acknowledged") is not True:
            messages = [message for message in messages if message["acknowledged_at"] is None]
        if acknowledge:
            explicit = request.get("ack_message_ids")
            if explicit is not None:
                if not isinstance(explicit, list) or not all(
                    isinstance(item, str) for item in explicit
                ):
                    return self._with_time(
                        _error("invalid_request", "ack_message_ids must be a string list"), now
                    )
                owned_ids = {message["message_id"] for message in messages}
                unknown = sorted(set(explicit) - owned_ids)
                if unknown:
                    return self._with_time(
                        _error(
                            "message_ack_denied",
                            "one or more messages are not pending for this session",
                            message_ids=unknown,
                        ),
                        now,
                    )
                selected = [
                    message for message in messages if message["message_id"] in set(explicit)
                ]
            else:
                selected = messages
            for message in selected:
                message["acknowledged_at"] = _timestamp(now)
                message["acknowledged_by_session_id"] = session["session_id"]
                self._audit(
                    "message.acknowledged",
                    now,
                    project_id,
                    session,
                    {"message_id": message["message_id"]},
                )
        return _success(messages=copy.deepcopy(messages), server_time=_timestamp(now))

    def _audit(
        self,
        event_type: str,
        now: datetime,
        project_id: str,
        session: Mapping[str, Any] | None,
        details: Mapping[str, Any],
    ) -> None:
        self._counters["audit"] += 1
        self._audit_events.append(
            {
                "audit_id": f"audit-{self._counters['audit']:08d}",
                "event_type": event_type,
                "project_id": project_id,
                "at": _timestamp(now),
                "human_principal_id": session.get("human_principal_id") if session else None,
                "agent_principal_id": session.get("agent_principal_id") if session else None,
                "session_id": session.get("session_id") if session else None,
                "details": copy.deepcopy(dict(details)),
            }
        )

    def _unsupported(self, operation: str) -> JsonObject:
        with self._lock:
            now = self._now()
            return self._with_time(
                _error(
                    "phase_not_implemented",
                    f"{operation} belongs to a later governance implementation phase",
                    operation=operation,
                ),
                now,
            )

    def _unavailable(self) -> JsonObject:
        return _error(
            "service_unavailable",
            "coordination authority is unavailable; write authority is denied",
        )

    @staticmethod
    def _with_time(response: JsonObject, now: datetime) -> JsonObject:
        response.setdefault("server_time", _timestamp(now))
        return response

    @staticmethod
    def _claim_live(claim: Mapping[str, Any], now: datetime) -> bool:
        return claim["status"] == "active" and now < _parse_timestamp(claim["lease_expires_at"])

    @staticmethod
    def _public_claim(claim: Mapping[str, Any]) -> JsonObject:
        return copy.deepcopy(dict(claim))

    @staticmethod
    def _path_covers(claimed: str, concrete: str) -> bool:
        if _has_glob(claimed):
            return fnmatch.fnmatchcase(concrete, claimed)
        return claimed == concrete

    @staticmethod
    def _claim_key(project_id: str, task_id: str) -> str:
        return f"{project_id}\0{task_id}"

    @staticmethod
    def _clone_key(project_id: str, clone_id: str, worktree_id: str) -> str:
        return f"{project_id}\0{clone_id}\0{worktree_id}"

    def _next_fencing_token(self, project_id: str) -> int:
        token = self._fence_counters.get(project_id, 0) + 1
        self._fence_counters[project_id] = token
        return token
